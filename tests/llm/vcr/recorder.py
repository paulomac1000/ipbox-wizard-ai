"""Fail-closed record/playback implementation with immutable recording provenance."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ..client import LLMResponse, TransportAttempt
from ..request_spec import LLMRequestSpec
from .cassette import (
    Cassette,
    CassetteManifest,
    CassetteMeta,
    manifest_entry_errors,
    parsed_response_equal_ignoring_meta_timestamp,
)
from .config import VCRConfig
from .fingerprint import compute_fingerprint
from .provenance import (
    PAYLOAD_SOURCE_CAPTURED,
    PAYLOAD_SOURCE_RECONSTRUCTED,
    VALIDATOR_IDENTITY,
    Compatibility,
    ProvenanceStatus,
    RecordingEvidence,
    RecordingProvenance,
    ValidationRecord,
    exact_request_admission_errors,
    response_identity,
    transport_identity,
)
from .publication import record_lock, record_scope_dir_for


class CassetteError(RuntimeError):
    pass


class CassetteMissingError(CassetteError):
    pass


class CassetteStaleError(CassetteError):
    pass


class RecordingRejectedError(CassetteError):
    pass


class ConcurrentRecordingError(CassetteError):
    """Another cooperating recorder committed this scenario first."""


class StaleStagingError(CassetteError):
    """The staging lifecycle this recording started in was retired."""


@dataclass(frozen=True, slots=True)
class _Captured:
    """The response plus the exact payload handed to the transport layer."""

    response: LLMResponse
    payload: dict[str, Any]
    captured: bool


def _normalize(result: LLMResponse | TransportAttempt, request: LLMRequestSpec) -> _Captured:
    if isinstance(result, TransportAttempt):
        return _Captured(response=result.response, payload=dict(result.payload), captured=True)
    if isinstance(result, LLMResponse):
        # A bare response is only produced by tests; the payload is reconstructed,
        # never claimed as captured at the transport boundary.
        return _Captured(response=result, payload=request.api_payload(), captured=False)
    raise RecordingRejectedError(
        f"api_call must return LLMResponse or TransportAttempt, got {type(result).__name__}"
    )


class VCRRecorder:
    def __init__(self, config: VCRConfig):
        self.config = config
        # R3-05/R3-06: playback is read-only — legacy staging handling
        # belongs to recording/authorized maintenance paths only.
        if config.is_record:
            from .publication import require_no_legacy_record_scope

            require_no_legacy_record_scope(config.cassettes_root)
        try:
            self.manifest = CassetteManifest.load(config.manifest_path, config.model)
        except (TypeError, ValueError) as exc:
            raise CassetteStaleError(f"Invalid cassette manifest: {exc}") from exc
        # The staged candidate manifest (#14): record mode writes here, never
        # to the accepted root. Load it only in record mode: playback must not
        # fail because retained staging holds an incompatible manifest.
        self.staged_manifest = CassetteManifest(model=config.model)
        if config.is_record:
            try:
                self.staged_manifest = CassetteManifest.load(
                    config.staged_manifest_path, config.model
                )
            except (TypeError, ValueError) as exc:
                raise CassetteStaleError(f"Invalid staged cassette manifest: {exc}") from exc

    def get_or_record(
        self,
        *,
        scenario: dict[str, Any],
        scenario_path: Path,
        request: LLMRequestSpec,
        api_call: Callable[[LLMRequestSpec], LLMResponse | TransportAttempt] | None,
        validate_response: Callable[[str], dict[str, Any]],
    ) -> tuple[LLMResponse, dict[str, Any]]:
        scenario_id = str(scenario["meta"]["id"])
        path = self.config.cassette_path(scenario_id)

        if self.config.is_playback:
            return self._playback(path, scenario_id, scenario_path, request, validate_response)
        if api_call is None:
            raise ValueError("record/none mode requires an API callback")
        if self.config.is_none:
            response = api_call(request)
            captured = _normalize(response, request)
            self._require_complete(captured.response)
            self._require_content(captured.response)
            self._require_requested_model(captured.response, request.model)
            parsed = validate_response(captured.response.content)
            return captured.response, parsed
        return self._record(
            path=path,
            scenario=scenario,
            scenario_path=scenario_path,
            request=request,
            api_call=api_call,
            validate_response=validate_response,
        )

    def _playback(
        self,
        path: Path,
        scenario_id: str,
        scenario_path: Path,
        request: LLMRequestSpec,
        validate_response: Callable[[str], dict[str, Any]],
        *,
        manifest: CassetteManifest | None = None,
    ) -> tuple[LLMResponse, dict[str, Any]]:
        manifest = manifest if manifest is not None else self.manifest
        if not path.exists():
            raise CassetteMissingError(
                f"Missing cassette for {scenario_id} and model {self.config.model}"
            )
        cassette = Cassette.load(path)
        if cassette.meta.scenario_id != scenario_id:
            raise CassetteStaleError(
                "Cassette scenario_id does not match the scenario being replayed"
            )
        if cassette.meta.requested_model != self.config.model:
            raise CassetteStaleError("Cassette requested_model does not match LLM_MODEL")
        if cassette.meta.returned_model != self.config.model:
            raise CassetteStaleError("Cassette returned_model does not match LLM_MODEL")

        current_spec_hash = request.request_hash()
        current_transport_hash = transport_identity(request.api_payload())
        admission_errors = exact_request_admission_errors(
            cassette.recording,
            cassette.validation,
            current_spec_hash=current_spec_hash,
            current_transport_hash=current_transport_hash,
        )
        if admission_errors:
            raise CassetteStaleError("; ".join(admission_errors))
        fingerprint = compute_fingerprint(scenario_path, current_spec_hash)
        if cassette.validation.fingerprint != fingerprint:
            raise CassetteStaleError("Cassette validation fingerprint is stale")

        entry = manifest.entries.get(scenario_id)
        if entry is None:
            raise CassetteStaleError("Cassette is missing from the model manifest")
        parsed = validate_response(cassette.response)
        calculation_meta = parsed.get("calculation_meta")
        engine_hash = (
            calculation_meta.get("engine_source_hash")
            if isinstance(calculation_meta, dict)
            else None
        )
        if not isinstance(engine_hash, str):
            raise CassetteStaleError("Parsed response has no engine_source_hash")
        if engine_hash != cassette.validation.engine_source_hash:
            raise CassetteStaleError("Cassette validation engine hash is stale")
        entry_errors = manifest_entry_errors(
            entry,
            cassette,
            expected_file=path.name,
            expected_fingerprint=fingerprint,
            expected_engine_hash=engine_hash,
        )
        if entry_errors:
            raise CassetteStaleError("; ".join(entry_errors))
        if not parsed_response_equal_ignoring_meta_timestamp(parsed, cassette.parsed_response):
            raise CassetteStaleError("Stored parsed_response differs from reparsed response")
        response = LLMResponse(
            content=cassette.response,
            request_id=cassette.meta.request_id,
            requested_model=cassette.meta.requested_model,
            returned_model=cassette.meta.returned_model,
            finish_reason=cassette.meta.finish_reason,
            native_finish_reason=cassette.meta.native_finish_reason,
            system_fingerprint=cassette.meta.system_fingerprint,
            prompt_tokens=cassette.meta.prompt_tokens,
            completion_tokens=cassette.meta.completion_tokens,
            total_tokens=cassette.meta.total_tokens,
            cost=cassette.meta.cost,
        )
        try:
            self._require_complete(response)
            self._require_content(response)
        except RecordingRejectedError as exc:
            raise CassetteStaleError(str(exc)) from exc
        return response, parsed

    def _staging_epoch_path(self) -> Path:
        return record_scope_dir_for(self.config.cassettes_root) / (
            f"{self.config.model_slug}.epoch"
        )

    def _staging_epoch(self) -> str:
        """Fencing token: the staging generation this recording started in."""
        try:
            return self._staging_epoch_path().read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _staging_epoch_matches(self, captured: str) -> bool:
        try:
            return self._staging_epoch_path().read_text(encoding="utf-8").strip() == captured
        except OSError:
            # Missing epoch file is legitimate only when no staging lifecycle
            # was ever initialized for this model; a retired one always
            # leaves (or is replaced by) a different epoch value.
            return captured == ""

    def _replace_intent_path(self) -> Path:
        return record_scope_dir_for(self.config.cassettes_root) / (
            f"{self.config.model_slug}.replace-intent.json"
        )

    def _replace_intent_payload(self) -> dict[str, Any]:
        """Normalize the durable replacement-intent file (R5-F01).

        v3 schema binds every authorization token to ONE scenario:
        ``authorizations: {scenario: {"token": ...}}`` with matching
        per-scenario pending/installed/completed maps. A legacy file
        (model-wide ``op``/``scenarios`` fields) is reported as
        ``legacy=True`` — admission must fail closed on it.
        """
        intent_exists = self._replace_intent_path().exists()
        try:
            payload = json.loads(self._replace_intent_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if intent_exists:
                return {
                    "schema": "unreadable",
                    "authorizations": {},
                    "pending": {},
                    "installed": {},
                    "completed": {},
                    "legacy": True,
                }
            return {
                "schema": "absent",
                "authorizations": {},
                "pending": {},
                "installed": {},
                "completed": {},
                "legacy": False,
            }
        if not isinstance(payload, dict):
            return {
                "schema": "unreadable",
                "authorizations": {},
                "pending": {},
                "installed": {},
                "completed": {},
                "legacy": True,
            }
        if "authorizations" not in payload:
            # Legacy model-wide intent (pre-v3): ambiguous ownership; the
            # operator must migrate or remove it (R5-F01 fail-closed).
            return {
                "schema": "legacy",
                "authorizations": {},
                "pending": {},
                "installed": {},
                "completed": {},
                "legacy": True,
            }
        authorizations = payload.get("authorizations")
        pending = payload.get("pending", {})
        installed = payload.get("installed", {})
        completed = payload.get("completed", {})
        authorizations = (
            {
                str(key): value
                for key, value in authorizations.items()
                if isinstance(value, dict) and value.get("token")
            }
            if isinstance(authorizations, dict)
            else {}
        )
        pending = {str(k): v for k, v in pending.items()} if isinstance(pending, dict) else {}
        installed = {str(k): v for k, v in installed.items()} if isinstance(installed, dict) else {}
        completed = {str(k): v for k, v in completed.items()} if isinstance(completed, dict) else {}
        return {
            "schema": "replace-intent/v3",
            "authorizations": authorizations,
            "pending": pending,
            "installed": installed,
            "completed": completed,
            "legacy": False,
        }

    def _auth_token_for(self, scenario_id: str) -> str | None:
        binding = self._replace_intent_payload()["authorizations"].get(scenario_id)
        return binding.get("token") if isinstance(binding, dict) else None

    def _mark_replacement_pending_locked(self, scenario_id: str, auth_token: str) -> bool:
        """Persist the scenario-bound admission marker (R4-F02/R5-F01).

        Returns True only when the CURRENT authorization observed under the
        lock still matches ``auth_token`` for this scenario — the caller must
        refuse to transport on False. Never treated as installation proof.
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        authorizations = payload.get("authorizations")
        if not isinstance(authorizations, dict):
            return False
        binding = authorizations.get(scenario_id)
        if not isinstance(binding, dict) or binding.get("token") != auth_token:
            return False  # replaced concurrently; this authorization is stale
        pending = payload.get("pending")
        if not isinstance(pending, dict):
            pending = {}
        pending[scenario_id] = {"auth": auth_token, "transported": False}
        payload["pending"] = pending
        temporary = intent_path.parent / (
            f".{intent_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, intent_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return True

    def _mark_replacement_installed_locked(
        self,
        scenario_id: str,
        auth_token: str,
        *,
        cassette_sha256: str,
        response_identity_hash: str,
    ) -> bool:
        """Persist authorization-bound INSTALLATION evidence (R4-F01/R5-F02).

        Written under the model lock BEFORE the cassette rename (the prepared
        take's exact bytes are known here); completion consumption is the
        final mutation. This is the only state a resume may rely on to replay
        an installed response without a fresh transport.
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        authorizations = payload.get("authorizations")
        if not isinstance(authorizations, dict):
            return False
        binding = authorizations.get(scenario_id)
        if not isinstance(binding, dict) or binding.get("token") != auth_token:
            return False
        installed = payload.get("installed")
        if not isinstance(installed, dict):
            installed = {}
        installed[scenario_id] = {
            "auth": auth_token,
            "cassette_sha256": cassette_sha256,
            "response_identity": response_identity_hash,
        }
        payload["installed"] = installed
        temporary = intent_path.parent / (
            f".{intent_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, intent_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return True

    def _consume_replace_intent_locked(
        self,
        scenario_id: str,
        *,
        auth_token: str,
        completion_sha: str | None = None,
    ) -> bool:
        """Mutate the intent under the caller-held model lock (R4-F03/R5-F01).

        The mutation happens ONLY when the file still authorizes this exact
        scenario with this exact token — an older operation never mutates a
        newer authorization's state. ``completion_sha`` set: the commit just
        landed (record the completion binding, keep the authorization until
        resume consumes it). None: the completion was consumed (playback
        resumed) — the scenario and all its markers are removed.
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict):
            return False
        authorizations = payload.get("authorizations")
        if not isinstance(authorizations, dict):
            return False
        binding = authorizations.get(scenario_id)
        if not isinstance(binding, dict) or binding.get("token") != auth_token:
            return False  # a newer/different authorization owns this scenario
        pending = payload.get("pending")
        if isinstance(pending, dict):
            pending.pop(scenario_id, None)
            payload["pending"] = pending
        installed = payload.get("installed")
        if isinstance(installed, dict):
            installed.pop(scenario_id, None)
            payload["installed"] = installed
        completed = payload.get("completed")
        if not isinstance(completed, dict):
            completed = {}
        if completion_sha is not None:
            completed[scenario_id] = {"auth": auth_token, "sha": completion_sha}
        else:
            completed.pop(scenario_id, None)
            authorizations.pop(scenario_id, None)
            payload["scenarios"] = (
                [s for s in payload.get("scenarios", []) if s != scenario_id]
                if isinstance(payload.get("scenarios"), list)
                else []
            )
        payload["completed"] = completed
        payload["authorizations"] = authorizations
        temporary = intent_path.parent / (
            f".{intent_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, intent_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return True

    def _recover_prepared_recording(
        self,
        *,
        scenario_id: str,
        auth_token: str | None,
        staged_path: Path,
        prepared_file: Path,
        prepared_meta_file: Path,
        captured_epoch: str,
        expected_request_hash: str,
        expected_transport_hash: str,
    ) -> dict[str, str]:
        """Qualify and install one interrupted prepared recording (R8-F02/F03, R9-F01).

        Evidence ordering invariant: the installation marker (and manifest)
        become durable BEFORE the cassette rename, and the prepared
        ownership sidecar is the LAST evidence retired — only after its
        successor state is durable and verified. An interruption of recovery
        itself therefore always leaves an applicable qualification path for a
        fresh recorder (zero transport). Observation happens unlocked; every
        prerequisite is REVALIDATED under the model lock before mutation.
        """
        if auth_token is None:
            raise StaleStagingError(
                f"prepared recording material for {scenario_id!r} has no live "
                "replacement authorization; retained for explicit resolution"
            )
        if not prepared_meta_file.exists():
            if prepared_file.exists():
                raise StaleStagingError(
                    f"prepared recording material for {scenario_id!r} has no "
                    "ownership binding; retained for explicit resolution"
                )
            raise StaleStagingError(
                f"prepared recording material for {scenario_id!r} disappeared; nothing to recover"
            )
        try:
            meta = json.loads(prepared_meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StaleStagingError(
                f"prepared recording metadata for {scenario_id!r} is unreadable; "
                "retained for explicit resolution"
            ) from exc
        if not isinstance(meta, dict) or meta.get("schema") != "prepared-recording/v1":
            raise StaleStagingError(
                f"prepared recording metadata for {scenario_id!r} is unqualified; "
                "retained for explicit resolution"
            )
        if not (
            meta.get("scenario_id") == scenario_id
            and meta.get("auth") == auth_token
            and meta.get("epoch") == captured_epoch
            and meta.get("spec_hash") == expected_request_hash
            and meta.get("transport_hash") == expected_transport_hash
        ):
            raise StaleStagingError(
                f"prepared recording material for {scenario_id!r} is not owned by "
                "the current authorization/lifecycle/request; retained for explicit resolution"
            )
        observed_sha = meta.get("cassette_sha256")
        if not isinstance(observed_sha, str) or not observed_sha:
            raise StaleStagingError(
                f"prepared recording metadata for {scenario_id!r} lacks identity; retained"
            )
        prepared_present = prepared_file.exists()
        if prepared_present:
            if hashlib.sha256(prepared_file.read_bytes()).hexdigest() != observed_sha:
                raise StaleStagingError(
                    f"prepared recording material for {scenario_id!r} does not "
                    "match its ownership binding; retained for explicit resolution"
                )
            source_file = prepared_file
        else:
            # Sidecar-only state (recovery interrupted after the rename, or
            # the material was already installed): qualifies ONLY when the
            # staged bytes and marker prove the exact recovered recording.
            if not staged_path.exists():
                raise StaleStagingError(
                    f"prepared recording material for {scenario_id!r} is missing "
                    "and no installed take matches its binding; retained"
                )
            source_file = staged_path
        try:
            observed_cassette = Cassette.load(source_file)
        except (CassetteError, ValueError, TypeError, KeyError, yaml.YAMLError, OSError) as exc:
            raise StaleStagingError(
                f"prepared recording material for {scenario_id!r} is malformed; retained"
            ) from exc
        observed_response = response_identity(observed_cassette.response)
        if (
            meta.get("response_identity") != observed_response
            or observed_cassette.recording.spec_hash != expected_request_hash
            or observed_cassette.recording.transport_payload_hash != expected_transport_hash
        ):
            raise StaleStagingError(
                f"prepared recording identity for {scenario_id!r} disagrees with its "
                "ownership binding; retained for explicit resolution"
            )
        if (
            not prepared_present
            and hashlib.sha256(staged_path.read_bytes()).hexdigest() != observed_sha
        ):
            raise StaleStagingError(
                f"prepared recording sidecar for {scenario_id!r} does not match the "
                "installed take; retained for explicit resolution"
            )
        with record_lock(self.config.cassettes_root, self.config.model_slug):
            if self._auth_token_for(scenario_id) != auth_token:
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: the scenario "
                    "authorization changed; newer state and retained material untouched"
                )
            if not self._staging_epoch_matches(captured_epoch):
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: the staging "
                    "lifecycle was retired; retained material never resurrects staging"
                )
            if not prepared_meta_file.exists():
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: ownership "
                    "evidence disappeared before installation"
                )
            try:
                fresh_meta = json.loads(prepared_meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: metadata unreadable"
                ) from exc
            if fresh_meta != meta:
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: ownership "
                    "evidence changed while recovery was in flight"
                )
            live_payload = self._replace_intent_payload()
            live_completed = live_payload["completed"].get(scenario_id)
            if isinstance(live_completed, dict) and live_completed.get("auth") == auth_token:
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: the recording "
                    "was already completed; newer state is preserved"
                )
            live_installed = live_payload["installed"].get(scenario_id)
            installed_matches = (
                isinstance(live_installed, dict)
                and live_installed.get("auth") == auth_token
                and live_installed.get("cassette_sha256") == observed_sha
                and live_installed.get("response_identity") == observed_response
            )
            fresh = CassetteManifest.load(self.config.staged_manifest_path, self.config.model)
            live_staged_sha = (
                hashlib.sha256(staged_path.read_bytes()).hexdigest()
                if staged_path.exists()
                else None
            )
            already_installed = installed_matches and live_staged_sha == observed_sha
            if installed_matches and not already_installed and not prepared_present:
                raise StaleStagingError(
                    f"prepared recovery for {scenario_id!r} is stale: installation "
                    "evidence disagrees with the staged bytes; newer state preserved"
                )
            if not already_installed:
                # R9-F01: durable evidence FIRST — marker before manifest and
                # rename; the sidecar is retired LAST.
                if not installed_matches and not self._mark_replacement_installed_locked(
                    scenario_id,
                    auth_token,
                    cassette_sha256=observed_sha,
                    response_identity_hash=observed_response,
                ):
                    raise ConcurrentRecordingError(
                        f"prepared recovery for {scenario_id!r} could not persist "
                        "its installation evidence; refusing to mutate staging"
                    )
                fresh.update(observed_cassette, staged_path.name)
                fresh.save(self.config.staged_manifest_path)
                if prepared_present:
                    prepared_bytes = prepared_file.read_bytes()
                    if hashlib.sha256(prepared_bytes).hexdigest() != observed_sha:
                        raise StaleStagingError(
                            f"prepared recovery for {scenario_id!r} is stale: prepared "
                            "material changed while recovery was in flight"
                        )
                    os.replace(prepared_file, staged_path)
                self.staged_manifest = fresh
            else:
                if scenario_id not in fresh.entries:
                    fresh.update(observed_cassette, staged_path.name)
                    fresh.save(self.config.staged_manifest_path)
                self.staged_manifest = fresh
            prepared_file.unlink(missing_ok=True)
            prepared_meta_file.unlink(missing_ok=True)
        return {
            "auth": auth_token,
            "cassette_sha256": observed_sha,
            "response_identity": observed_response,
        }

    def _record(
        self,
        *,
        path: Path,
        scenario: dict[str, Any],
        scenario_path: Path,
        request: LLMRequestSpec,
        api_call: Callable[[LLMRequestSpec], LLMResponse | TransportAttempt],
        validate_response: Callable[[str], dict[str, Any]],
    ) -> tuple[LLMResponse, dict[str, Any]]:
        scenario_id = str(scenario["meta"]["id"])
        staged_path = self.config.staged_cassette_path(scenario_id)
        captured_epoch = self._staging_epoch()
        request_hash = request.request_hash()
        expected_transport_hash = transport_identity(request.api_payload())
        intent_payload = self._replace_intent_payload()
        if intent_payload["legacy"]:
            raise ConcurrentRecordingError(
                "replacement intent file uses a legacy/ambiguous schema; "
                "migrate it to the per-scenario authorization format or "
                "remove it explicitly before recording"
            )
        auth_token = (intent_payload["authorizations"].get(scenario_id) or {}).get("token")
        replace_intent = auth_token is not None
        installed_binding = intent_payload["installed"].get(scenario_id)
        completed_binding = intent_payload["completed"].get(scenario_id)
        installed_usable = (
            isinstance(installed_binding, dict)
            and installed_binding.get("auth") == auth_token
            and staged_path.exists()
        )
        completed_auth_match = isinstance(completed_binding, dict) and (
            completed_binding.get("auth") == auth_token
        )
        completed_usable = completed_auth_match and staged_path.exists()
        if completed_auth_match and not staged_path.exists():
            # R6-F02: a completion whose recording bytes are gone stays
            # completed — the authorization cannot silently start a second
            # provider request. Typed recovery/refusal only.
            raise StaleStagingError(
                f"completed replacement for {scenario_id!r} has no staged "
                "recording bytes; recover the take or discard the "
                "completion explicitly before recording again"
            )
        prepared_file = staged_path.parent / f".prepared-{scenario_id}.yaml"
        prepared_meta_file = staged_path.parent / f".prepared-{scenario_id}.json"
        staged_bytes_probe = (
            hashlib.sha256(staged_path.read_bytes()).hexdigest() if staged_path.exists() else None
        )
        if prepared_file.exists() or prepared_meta_file.exists():
            recovered = self._recover_prepared_recording(
                scenario_id=scenario_id,
                auth_token=auth_token,
                staged_path=staged_path,
                prepared_file=prepared_file,
                prepared_meta_file=prepared_meta_file,
                captured_epoch=captured_epoch,
                expected_request_hash=request_hash,
                expected_transport_hash=expected_transport_hash,
            )
            installed_binding = recovered
            installed_usable = True
        _ = staged_bytes_probe
        if installed_usable or completed_usable:
            # R4-F01/R5-F02: durable authorization-bound evidence — installed
            # marker or completion binding — is the ONLY licence to replay a
            # take without a fresh transport.
            installed_sha = installed_binding.get("cassette_sha256") if installed_usable else None
            staged_bytes_sha = hashlib.sha256(staged_path.read_bytes()).hexdigest()
            if (
                installed_usable
                and installed_sha is not None
                and (staged_bytes_sha != installed_sha)
            ):
                # PREPARED-only evidence: the marker names a take whose bytes
                # never landed (interrupted before the rename) and the staged
                # file is a different recording (the seeded take). This does
                # not prove an installation: fall through to a fresh
                # authorized transport. The seeded bytes are preserved by the
                # commit's archival path; the stale marker is superseded by
                # the new commit's marker.
                pass
            else:
                evidence_response = (
                    installed_binding.get("response_identity")
                    if installed_usable
                    else completed_binding.get("sha")
                )
                resumed = self._playback(
                    staged_path,
                    scenario_id,
                    scenario_path,
                    request,
                    validate_response,
                    manifest=self.staged_manifest,
                )
                if response_identity(resumed[0].content) != evidence_response:
                    # The binding names a different take than the one on
                    # disk: ambiguous state, fail closed.
                    raise StaleStagingError(
                        f"staged cassette for {scenario_id!r} does not match "
                        "its operation completion evidence; discard the "
                        "intent explicitly before recording again"
                    )
                with record_lock(self.config.cassettes_root, self.config.model_slug):
                    # R4-F03: re-verify the authorization under the lock — a
                    # newer authorization keeps its state untouched; its owner
                    # decides (the replayed take is returned read-only).
                    if self._auth_token_for(scenario_id) == auth_token:
                        self._consume_replace_intent_locked(scenario_id, auth_token=auth_token)
                    return resumed
        # R5-F01: authorization identity is scenario-specific.
        admission_token = auth_token
        replace_intent_live = replace_intent
        if replace_intent_live:
            # R4-F02: admission must SUCCEED under the current authorization
            # before the transport attempt; a revoked or superseded intent
            # refuses here with zero transport calls.
            with record_lock(self.config.cassettes_root, self.config.model_slug):
                admitted = self._mark_replacement_pending_locked(scenario_id, admission_token)
            if not admitted:
                raise ConcurrentRecordingError(
                    f"replacement authorization for {scenario_id!r} was lost "
                    "before transport; refusing an unauthorized recording "
                    "attempt"
                )
        _ = replace_intent  # consumed in _record and _commit_staged
        if staged_path.exists() and not replace_intent:
            try:
                return self._playback(
                    staged_path,
                    scenario_id,
                    scenario_path,
                    request,
                    validate_response,
                    manifest=self.staged_manifest,
                )
            except CassetteError as exc:
                raise CassetteStaleError(
                    "Refusing to overwrite an existing staged cassette. Validate the "
                    "change, discard it explicitly with record_model.py "
                    "--discard-staged-scenario, and record again."
                ) from exc
        if scenario_id in self.staged_manifest.entries and not replace_intent:
            raise CassetteStaleError(
                "Staged manifest entry exists without its staged cassette. Discard the "
                "staged scenario explicitly before recording."
            )
        if path.exists() and not replace_intent:
            try:
                return self._playback(path, scenario_id, scenario_path, request, validate_response)
            except CassetteError as exc:
                raise CassetteStaleError(
                    "Refusing to overwrite an existing cassette. Validate the change, "
                    "delete the stale cassette explicitly, and record again."
                ) from exc
        if scenario_id in self.manifest.entries and not replace_intent:
            raise CassetteStaleError(
                "Manifest entry exists without its cassette. Repair or delete the stale "
                "entry explicitly before recording."
            )

        started = time.monotonic()
        from ..client import ProviderResponseError

        try:
            result = api_call(request)
        except ProviderResponseError as exc:
            # A billed provider refusal must still leave sanitized, immutable
            # rejected-attempt evidence. Raw refusal text never reaches disk:
            # the client rejects it to a bounded digest, and the stored
            # response body is a redaction marker, not the provider text.
            is_refusal = "refusal_sha256" in str(exc)
            redacted = LLMResponse(
                content=(
                    "[REDACTED:provider_refusal]" if is_refusal else "[REDACTED:provider_error]"
                ),
                request_id=None,
                requested_model=request.model,
                returned_model=None,
                finish_reason="error",
                native_finish_reason=None,
                system_fingerprint=None,
                prompt_tokens=None,
                completion_tokens=None,
                total_tokens=None,
                cost=None,
                provider_error=str(exc)[:200],
            )
            self._save_rejected(scenario, request_hash, redacted, str(exc))
            raise
        duration = time.monotonic() - started
        captured = _normalize(result, request)
        response = captured.response

        # The identity must come from the payload actually handed to transport.
        actual_transport_hash = transport_identity(captured.payload)
        if actual_transport_hash != expected_transport_hash:
            reason = (
                "transport payload identity does not match the request specification "
                f"({actual_transport_hash[:12]} != {expected_transport_hash[:12]})"
            )
            self._save_rejected(scenario, request_hash, response, reason)
            raise RecordingRejectedError(reason)

        try:
            self._require_complete(response)
            self._require_content(response)
        except RecordingRejectedError as exc:
            self._save_rejected(scenario, request_hash, response, str(exc))
            raise
        if response.returned_model != request.model:
            reason = (
                f"returned_model={response.returned_model!r} does not match "
                f"requested model {request.model!r}"
            )
            self._save_rejected(scenario, request_hash, response, reason)
            raise RecordingRejectedError(reason)
        try:
            parsed = validate_response(response.content)
        except Exception as exc:
            self._save_rejected(scenario, request_hash, response, str(exc))
            raise RecordingRejectedError(
                f"Response failed schema/semantic validation; cassette not saved: {exc}"
            ) from exc

        fingerprint = compute_fingerprint(scenario_path, request_hash)
        engine_hash = _response_engine_hash(parsed)
        try:
            meta = CassetteMeta(
                scenario_id=scenario_id,
                scenario_name=str(scenario["meta"]["name"]),
                provider=self.config.provider,
                requested_model=request.model,
                returned_model=response.returned_model,
                recorded_at=datetime.now(UTC).isoformat(),
                request_id=response.request_id,
                finish_reason=response.finish_reason,
                native_finish_reason=response.native_finish_reason,
                system_fingerprint=response.system_fingerprint,
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                total_tokens=response.total_tokens,
                cost=response.cost,
                recording_duration_seconds=round(duration, 3),
            )
            recording = RecordingProvenance(
                spec_hash=request_hash,
                transport_payload_hash=actual_transport_hash,
                payload_identity_source=(
                    PAYLOAD_SOURCE_CAPTURED if captured.captured else PAYLOAD_SOURCE_RECONSTRUCTED
                ),
                response_content_sha256=response_identity(response.content),
                provenance_status=ProvenanceStatus.VERIFIED,
                evidence=RecordingEvidence(
                    recording_revision="controlled-recorder/v2",
                    code_revision_evidence=None,
                    reconstruction=(
                        "captured-at-transport"
                        if captured.captured
                        else "payload-reconstructed-in-test-double"
                    ),
                ),
            )
            validation = ValidationRecord(
                spec_hash=request_hash,
                transport_payload_hash=actual_transport_hash,
                engine_source_hash=engine_hash,
                fingerprint=fingerprint,
                compatibility=Compatibility.EXACT_REQUEST,
                validated_at=datetime.now(UTC).isoformat(),
                validator=VALIDATOR_IDENTITY,
            )
            cassette = Cassette(
                meta=meta,
                recording=recording,
                validation=validation,
                response=response.content,
                parsed_response=parsed,
            )
        except (TypeError, ValueError) as exc:
            self._save_rejected(scenario, request_hash, response, str(exc))
            raise RecordingRejectedError(
                f"Response metadata failed fail-closed validation; cassette not saved: {exc}"
            ) from exc
        # Candidate cassettes are staged (#14): the accepted root is mutated
        # only by a validated promotion, never by an individual recording.
        # The staged file lands only inside _commit_staged (temp + manifest
        # entry + atomic rename, under the per-model lock) so the final
        # filename is never exposed before its manifest entry exists.
        try:
            self._commit_staged(
                cassette,
                staged_path,
                scenario_id,
                captured_epoch,
                consume_replace_intent=replace_intent_live,
                admission_token=admission_token if replace_intent_live else None,
            )
        except (ConcurrentRecordingError, StaleStagingError) as exc:
            # The billed response is not lost: it lands in the rejected
            # register as safe diagnostic material (the winning recording, if
            # any, stays immutable). The attempt ledger already counted this
            # attempt independently of the staging lifecycle.
            self._save_rejected(scenario, request_hash, response, str(exc))
            raise
        return response, parsed

    def _commit_staged(
        self,
        cassette: Cassette,
        staged_path: Path,
        scenario_id: str,
        captured_epoch: str,
        *,
        consume_replace_intent: bool = False,
        admission_token: str | None = None,
    ) -> None:
        """Persist one staged cassette as a recoverable (manifest, file) pair.

        The whole staged write happens under the per-model cooperating-writer
        lock: concurrent recorders serialize, the manifest is updated with a
        fresh reload (no admitted write is lost), and the cassette file lands
        via one atomic rename after the manifest records its entry. The only
        interruptible gap leaves a manifest entry without its cassette file —
        a typed, explicitly discardable state.
        """
        with record_lock(self.config.cassettes_root, self.config.model_slug):
            # F14-05 fence: the staging lifecycle this recording started in
            # must still be the current one (restart/discard/publish cleanup
            # retire it). A retired operation never writes to its successor.
            if not self._staging_epoch_matches(captured_epoch):
                raise StaleStagingError(
                    "staging lifecycle was retired while this recording was in "
                    "flight; the billed response is preserved in the rejected "
                    "register and never resurrects retired staging"
                )
            # R5-F03: a replacement authorization observed at admission must
            # still be live at commit time AND be the SAME scenario-bound
            # authorization — independent of staged cassette existence.
            live_payload = self._replace_intent_payload()
            live_binding = live_payload["authorizations"].get(scenario_id)
            live_token = live_binding.get("token") if isinstance(live_binding, dict) else None
            intent_still_active = bool(
                consume_replace_intent
                and admission_token is not None
                and live_token == admission_token
            )
            if consume_replace_intent and not intent_still_active:
                raise ConcurrentRecordingError(
                    f"replacement authorization for {scenario_id!r} is no "
                    "longer live at commit time; the delayed response is "
                    "refused and preserved in the rejected register"
                )
            # F14-01 fence: both the staged file and the manifest entry are
            # re-checked under the lock. The first committed recording wins;
            # a concurrent same-scenario response is never overwritten —
            # unless the operator's replacement intent is still live (R01).
            fresh = CassetteManifest.load(self.config.staged_manifest_path, self.config.model)
            existing_staged = staged_path.exists() or scenario_id in fresh.entries
            # R5-F03: first-committer-wins covers EVERY durable state proving
            # the first installation — completion binding AND installation
            # marker bound to this authorization. The installed-marker case
            # requires the ON-DISK bytes to match the recorded take: a
            # prepared-only marker (interrupted before the rename) with a
            # different staged file (the seeded take) does not prove an
            # installation, so the authorized retry proceeds and preserves
            # the seeded bytes through the archival path.
            existing_completion = live_payload["completed"].get(scenario_id)
            existing_installation = live_payload["installed"].get(scenario_id)
            staged_bytes_sha = (
                hashlib.sha256(staged_path.read_bytes()).hexdigest()
                if existing_staged and staged_path.exists()
                else None
            )
            first_installed = False
            if (
                isinstance(existing_completion, dict)
                and admission_token is not None
                and existing_completion.get("auth") == admission_token
            ):
                # R6-F02: a completed authorization remains completed even
                # when its staged cassette or manifest entry is absent —
                # independent of staged existence.
                first_installed = True
            if (
                isinstance(existing_installation, dict)
                and admission_token is not None
                and existing_installation.get("auth") == admission_token
                and staged_bytes_sha is not None
                and existing_installation.get("cassette_sha256") == staged_bytes_sha
            ):
                # installed truth: the on-disk bytes ARE the recorded take
                first_installed = True
            if first_installed:
                raise ConcurrentRecordingError(
                    f"replacement for {scenario_id!r} was already committed or "
                    "installed within this authorization; refusing to "
                    "overwrite it"
                )
            if existing_staged and not intent_still_active:
                raise ConcurrentRecordingError(
                    f"scenario {scenario_id!r} was already staged by a concurrent "
                    "recorder; refusing to replace an existing recording"
                )
            # Even an authorized replacement must preserve the bytes it
            # supersedes: a racing intent holder's committed response
            # lands in the rejected register before the overwrite.
            if existing_staged and staged_path.exists():
                # R4-F05: Cassette.load raises the full validation/YAML
                # contract on malformed staged bytes; archival must never
                # fail the commit or mask other error classes. Typed
                # catches only; raw bytes are preserved as diagnostics.
                try:
                    superseded = Cassette.load(staged_path)
                    superseded_content = superseded.response
                    superseded_request_id = superseded.meta.request_id
                    superseded_spec_hash = superseded.recording.spec_hash
                    # R5-F05: a successfully parsed superseded cassette keeps
                    # its FULL recording metadata (returned model, finish
                    # reason, token counts, cost) — cost accounting must not
                    # lose the paid take.
                    superseded_meta = superseded.meta
                except (
                    CassetteError,
                    ValueError,
                    TypeError,
                    KeyError,
                    yaml.YAMLError,
                    OSError,
                ):
                    superseded_content = staged_path.read_bytes().decode("utf-8", errors="replace")
                    superseded_request_id = None
                    superseded_spec_hash = "unparseable-staged-bytes"
                    superseded_meta = None
                if superseded_meta is not None:
                    archival_response = LLMResponse(
                        content=superseded_content,
                        request_id=superseded_request_id,
                        requested_model=superseded_meta.requested_model,
                        returned_model=superseded_meta.returned_model,
                        finish_reason=superseded_meta.finish_reason,
                        native_finish_reason=superseded_meta.native_finish_reason,
                        system_fingerprint=superseded_meta.system_fingerprint,
                        prompt_tokens=superseded_meta.prompt_tokens,
                        completion_tokens=superseded_meta.completion_tokens,
                        total_tokens=superseded_meta.total_tokens,
                        cost=superseded_meta.cost,
                    )
                else:
                    # Lossy diagnostic shape for genuinely malformed bytes
                    # only — never a claim of lossless raw-byte archival.
                    archival_response = LLMResponse(
                        content=superseded_content,
                        request_id=None,
                        requested_model=self.config.model,
                        returned_model=None,
                        finish_reason="error",
                        native_finish_reason=None,
                        system_fingerprint=None,
                        prompt_tokens=None,
                        completion_tokens=None,
                        total_tokens=None,
                        cost=None,
                    )
                self._save_rejected(
                    {
                        "meta": {"id": scenario_id, "name": scenario_id},
                        "input": {},
                    },
                    superseded_spec_hash,
                    archival_response,
                    "replacement intent commit superseded a concurrently "
                    "committed staged recording; prior bytes preserved",
                )
            staged_path.parent.mkdir(parents=True, exist_ok=True)
            fresh.update(cassette, staged_path.name)
            temporary = staged_path.parent / (
                f".{staged_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            # R5-F02: durable authorization-bound INSTALLATION evidence
            # persisted BEFORE the cassette rename (the prepared take's exact
            # bytes are known here). Any interruption after the rename has
            # evidence already on disk: resume recognises the installed take
            # by byte+response identity without a fresh transport, while a
            # seeded cassette (different bytes) never qualifies. Completion
            # consumption is the final mutation.
            prepared_path = staged_path.parent / f".prepared-{scenario_id}.yaml"
            prepared_meta_path = staged_path.parent / f".prepared-{scenario_id}.json"
            prepared_sha: str | None = None
            if intent_still_active:
                if prepared_path.exists() or prepared_meta_path.exists():
                    # R8-F03: retained/unqualified prepared material is never
                    # silently overwritten because a marker is absent.
                    raise StaleStagingError(
                        f"retained prepared recording material for {scenario_id!r} "
                        "exists; refusing to overwrite unqualified prepared bytes"
                    )
                # R7-F03/R8-F03: persist the PREPARED RECORDING MATERIAL with
                # its authorization- and lifecycle-bound ownership sidecar
                # before any evidence or staged mutation — an interruption
                # anywhere later leaves a locally recoverable billed response.
                prepared_bytes = cassette.to_yaml().encode("utf-8")
                prepared_sha = hashlib.sha256(prepared_bytes).hexdigest()
                prepared_tmp = staged_path.parent / (
                    f".{prepared_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                )
                prepared_tmp.write_bytes(prepared_bytes)
                os.replace(prepared_tmp, prepared_path)
                prepared_meta = {
                    "schema": "prepared-recording/v1",
                    "scenario_id": scenario_id,
                    "auth": admission_token,
                    "epoch": captured_epoch,
                    "spec_hash": cassette.recording.spec_hash,
                    "transport_hash": cassette.recording.transport_payload_hash,
                    "cassette_sha256": prepared_sha,
                    "response_identity": response_identity(cassette.response),
                }
                meta_tmp = staged_path.parent / (
                    f".{prepared_meta_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                )
                meta_tmp.write_text(
                    json.dumps(prepared_meta, sort_keys=True) + "\n", encoding="utf-8"
                )
                os.replace(meta_tmp, prepared_meta_path)
            if intent_still_active and not self._mark_replacement_installed_locked(
                scenario_id,
                admission_token,
                cassette_sha256=prepared_sha or "",
                response_identity_hash=response_identity(cassette.response),
            ):
                raise ConcurrentRecordingError(
                    f"replacement authorization for {scenario_id!r} could "
                    "not persist its installation evidence; refusing to "
                    "install without durable evidence"
                )
            try:
                temporary.write_text(cassette.to_yaml(), encoding="utf-8")
                fresh.save(self.config.staged_manifest_path)
                os.replace(temporary, staged_path)
                prepared_path.unlink(missing_ok=True)
                prepared_meta_path.unlink(missing_ok=True)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            if intent_still_active and not self._consume_replace_intent_locked(
                scenario_id,
                auth_token=admission_token,
                completion_sha=response_identity(cassette.response),
            ):
                # R6-F03: completion persistence failure is NOT reported as
                # success — the installed marker stays durable, so the next
                # resume replays this exact take without a fresh transport.
                raise ConcurrentRecordingError(
                    f"completion for {scenario_id!r} could not be "
                    "persisted (a newer authorization took over); the "
                    "installed take remains recoverable via its "
                    "installation evidence"
                )
        self.staged_manifest = fresh

    @staticmethod
    def _require_complete(response: LLMResponse) -> None:
        if response.finish_reason != "stop":
            raise RecordingRejectedError(
                f"Response finish_reason={response.finish_reason!r}; response rejected"
            )

    @staticmethod
    def _require_content(response: LLMResponse) -> None:
        if not response.content.strip():
            detail = (
                f"; provider_error={response.provider_error}" if response.provider_error else ""
            )
            raise RecordingRejectedError(f"Response content is empty{detail}; response rejected")

    @staticmethod
    def _require_requested_model(response: LLMResponse, requested_model: str) -> None:
        if response.returned_model != requested_model:
            raise RecordingRejectedError(
                f"returned_model={response.returned_model!r} does not match "
                f"requested model {requested_model!r}"
            )

    def _save_rejected(
        self,
        scenario: dict[str, Any],
        request_hash: str,
        response: LLMResponse,
        reason: str,
    ) -> None:
        model_dir = self.config.rejected_root / self.config.model_slug
        model_dir.mkdir(parents=True, exist_ok=True)
        scenario_id = str(scenario["meta"]["id"])
        safe_scenario_id = "".join(
            character if character.isalnum() or character in {"-", "_"} else "_"
            for character in scenario_id
        ).strip("_")
        if not safe_scenario_id:
            raise RecordingRejectedError("scenario id cannot produce a safe rejected-record name")
        recorded_at = datetime.now(UTC)
        attempt_id = uuid.uuid4().hex
        filename = (
            f"{safe_scenario_id}__{recorded_at.strftime('%Y%m%dT%H%M%S.%fZ')}__{attempt_id}.json"
        )
        path = model_dir / filename
        payload = {
            "attempt_id": attempt_id,
            "recorded_at": recorded_at.isoformat(),
            "scenario_id": scenario_id,
            "model": self.config.model,
            "request_hash": request_hash,
            "reason": reason,
            "response": response.content,
            "metadata": {
                "request_id": response.request_id,
                "returned_model": response.returned_model,
                "finish_reason": response.finish_reason,
                "native_finish_reason": response.native_finish_reason,
                "prompt_tokens": response.prompt_tokens,
                "completion_tokens": response.completion_tokens,
                "total_tokens": response.total_tokens,
                "cost": response.cost,
                "provider_error": response.provider_error,
            },
        }
        with path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")


def _response_engine_hash(parsed: dict[str, Any]) -> str:
    calculation_meta = parsed.get("calculation_meta")
    engine_hash = (
        calculation_meta.get("engine_source_hash") if isinstance(calculation_meta, dict) else None
    )
    if not isinstance(engine_hash, str):
        raise RecordingRejectedError("Parsed response has no engine_source_hash")
    return engine_hash


# Re-exported for consumers that imported the engine hash helper path historically.
__all__ = [
    "CassetteError",
    "CassetteMissingError",
    "CassetteStaleError",
    "RecordingRejectedError",
    "VCRRecorder",
]
