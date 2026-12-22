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

    def _replace_scenarios(self) -> set[str]:
        """Scenarios the operator explicitly marked for replacement (#14).

        The durable intent file is shared by the record_model CLI and direct
        recorder calls, so both apply the same replacement contract.
        """
        return set(self._replace_intent_payload()["scenarios"])

    def _replace_intent_payload(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._replace_intent_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {
                "op": None,
                "scenarios": [],
                "pending": {},
                "installed": {},
                "completed": {},
            }
        if not isinstance(payload, dict):
            return {
                "op": None,
                "scenarios": [],
                "pending": {},
                "installed": {},
                "completed": {},
            }
        scenarios = payload.get("scenarios")
        completed = payload.get("completed", {})
        if not isinstance(scenarios, list):
            scenarios = []
        if not isinstance(completed, dict):
            completed = {}
        operation = payload.get("op")
        pending = payload.get("pending", {})
        installed = payload.get("installed", {})
        if not isinstance(pending, dict):
            pending = {}
        if not isinstance(installed, dict):
            installed = {}
        return {
            "op": str(operation) if operation else None,
            "scenarios": [str(item) for item in scenarios],
            "pending": {str(key): value for key, value in pending.items()},
            "installed": {str(key): value for key, value in installed.items()},
            "completed": {str(key): value for key, value in completed.items()},
        }

    def _replace_intent_op(self) -> str | None:
        """Authorization token of the currently live replacement intent."""
        return self._replace_intent_payload()["op"]

    def _replace_intent_completed(self, scenario_id: str) -> dict | str | None:
        """Completion binding durably bound to THIS replacement operation.

        ``{"op": ..., "sha": ...}`` means a prior attempt of this operation
        already wrote its cassette bytes; the recorder must resume that
        completion instead of paying for a fresh provider call (R3-03/04).
        """
        return self._replace_intent_payload()["completed"].get(scenario_id)

    def _mark_replacement_pending_locked(self, scenario_id: str, op: str) -> bool:
        """Persist the operation-bound admission marker (R4-F02/F03).

        Returns True only when the CURRENT authorization observed under the
        lock is still ``op`` — the caller must refuse to transport on False.
        The marker fences concurrent intent changes; it is NEVER treated as
        proof of an installed response (that is the installed marker, R4-F01).
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict) or payload.get("op") != op:
            return False  # replaced concurrently; this authorization is stale
        if scenario_id not in payload.get("scenarios", []):
            return False  # authorization no longer covers this scenario
        pending = payload.get("pending")
        if not isinstance(pending, dict):
            pending = {}
        pending[scenario_id] = {"op": op, "transported": False}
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
        op: str,
        *,
        cassette_sha256: str,
        response_identity_hash: str,
    ) -> bool:
        """Persist operation-bound INSTALLATION evidence (R4-F01).

        Called under the model lock AFTER the cassette bytes are durably
        renamed into staging and BEFORE completion consumption. This is the
        only state a resume may rely on to replay an installed response
        without a fresh transport.
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict) or payload.get("op") != op:
            return False
        installed = payload.get("installed")
        if not isinstance(installed, dict):
            installed = {}
        installed[scenario_id] = {
            "op": op,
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
        completed_sha: str | None = None,
        completed_op: str | None = None,
    ) -> None:
        """Mutate the intent under the model lock. Atomic temp+rename.

        ``completed_sha`` set: the commit just landed — record the
        operation-completion binding so a later resume can recognise the
        finished recording (F14-R05). ``completed_sha`` None: the completion
        has been consumed (playback resumed) — remove the scenario and its
        completion binding entirely.
        """
        intent_path = self._replace_intent_path()
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        # R4-F03: never mutate a newer authorization's state on behalf of an
        # older operation — the observed op is re-verified under the lock.
        observed_op = payload.get("op")
        if completed_sha is not None and observed_op != completed_op:
            return  # a newer authorization owns this file now
        scenarios = payload.get("scenarios")
        if isinstance(scenarios, list):
            payload["scenarios"] = [s for s in scenarios if s != scenario_id]
        completed = payload.get("completed")
        if not isinstance(completed, dict):
            completed = {}
        pending = payload.get("pending")
        if isinstance(pending, dict):
            pending.pop(scenario_id, None)
            payload["pending"] = pending
        installed = payload.get("installed")
        if isinstance(installed, dict):
            installed.pop(scenario_id, None)
            payload["installed"] = installed
        if completed_sha is not None:
            completed[scenario_id] = {"op": completed_op, "sha": completed_sha}
        else:
            completed.pop(scenario_id, None)
        payload["completed"] = completed
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = intent_path.parent / (
            f".{intent_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, intent_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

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
        intent_payload = self._replace_intent_payload()
        replace_intent = scenario_id in intent_payload["scenarios"]
        intent_path_probe = self._replace_intent_path()
        intent_payload = self._replace_intent_payload()
        if intent_path_probe.exists() and intent_payload["op"] is None:
            # R4-F02: a present-but-unreadable intent file cannot prove or
            # revoke any authorization; recording over that state would be
            # unqualified. Typed refusal; the operator repairs the file.
            raise ConcurrentRecordingError(
                "replacement intent file exists but is unreadable; repair or "
                "remove it explicitly before recording"
            )
        intent_op = intent_payload["op"]
        installed_binding = intent_payload["installed"].get(scenario_id)
        installed_usable = (
            isinstance(installed_binding, dict)
            and installed_binding.get("op") == intent_op
            and staged_path.exists()
        )
        if installed_usable:
            # R4-F01: installation evidence — persisted by the commit path
            # AFTER the cassette bytes hit disk, bound to this operation — is
            # the ONLY licence to resume without a fresh transport. Admission
            # alone (pending) never proves an installed response, so a failed
            # transport over a seeded cassette never replays old bytes.
            installed_sha = installed_binding.get("cassette_sha256")
            installed_response = installed_binding.get("response_identity")
            staged_bytes_sha = hashlib.sha256(staged_path.read_bytes()).hexdigest()
            resumed = self._playback(
                staged_path,
                scenario_id,
                scenario_path,
                request,
                validate_response,
                manifest=self.staged_manifest,
            )
            if (
                staged_bytes_sha != installed_sha
                or response_identity(resumed[0].content) != installed_response
            ):
                raise StaleStagingError(
                    f"staged cassette for {scenario_id!r} does not match its "
                    "operation installation evidence; discard the intent "
                    "explicitly before recording again"
                )
            with record_lock(self.config.cassettes_root, self.config.model_slug):
                # R4-F03: re-verify the observed operation under the lock —
                # a newer authorization (revoke + re-authorize during this
                # playback) keeps its state untouched; its owner decides.
                observed = self._replace_intent_payload()
                if observed["op"] == intent_op:
                    self._consume_replace_intent_locked(scenario_id, completed_op=intent_op)
            return resumed
        admission_op = intent_op
        replace_intent_live = (
            replace_intent and intent_op is not None and scenario_id in intent_payload["scenarios"]
        )
        if replace_intent and not replace_intent_live:
            # R4-F02: malformed/unreadable intent state must not silently
            # downgrade to an unauthorized recording attempt.
            raise ConcurrentRecordingError(
                f"replacement authorization for {scenario_id!r} is unreadable "
                "or stale; re-authorize the replacement explicitly"
            )
        if replace_intent_live:
            # R4-F02: admission must SUCCEED under the current authorization
            # before the transport attempt; a revoked or superseded intent
            # refuses here with zero transport calls.
            with record_lock(self.config.cassettes_root, self.config.model_slug):
                admitted = self._mark_replacement_pending_locked(scenario_id, admission_op)
            if not admitted:
                raise ConcurrentRecordingError(
                    f"replacement authorization for {scenario_id!r} was lost "
                    "before transport; refusing an unauthorized recording "
                    "attempt"
                )
        captured_epoch = self._staging_epoch()
        # Replacement intent bypasses BOTH the staged and the accepted
        # cassette playback fallback: the operator explicitly wants a fresh
        # recording. Without intent, existing cassettes are replayed.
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

        request_hash = request.request_hash()
        expected_transport_hash = transport_identity(request.api_payload())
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
                admission_op=admission_op if replace_intent_live else None,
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
        admission_op: str | None = None,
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
            # R4-F02: a replacement authorization observed at admission must
            # still be live at commit time AND be the SAME operation — this
            # fence applies independently of staged cassette existence, so a
            # delayed response of a revoked or superseded operation NEVER
            # lands, even when staging is empty.
            live_payload = self._replace_intent_payload()
            intent_still_active = bool(
                consume_replace_intent
                and scenario_id in live_payload["scenarios"]
                and live_payload["op"] == admission_op
            )
            # F14-01 fence: both the staged file and the manifest entry are
            # re-checked under the lock. The first committed recording wins;
            # a concurrent same-scenario response is never overwritten —
            # unless the operator's replacement intent is still live (R01).
            fresh = CassetteManifest.load(self.config.staged_manifest_path, self.config.model)
            existing_staged = staged_path.exists() or scenario_id in fresh.entries
            existing_completion = live_payload["completed"].get(scenario_id)
            same_op_binding = (
                isinstance(existing_completion, dict)
                and admission_op is not None
                and existing_completion.get("op") == admission_op
            )
            if same_op_binding:
                # Deterministic first-committer-wins within one replacement
                # operation: a racing holder of the same intent must not
                # overwrite its sibling's commit.
                raise ConcurrentRecordingError(
                    f"replacement for {scenario_id!r} was already committed "
                    "within this operation; refusing to overwrite it"
                )
            if consume_replace_intent and not intent_still_active:
                raise ConcurrentRecordingError(
                    f"replacement authorization for {scenario_id!r} is no "
                    "longer live at commit time; the delayed response is "
                    "refused and preserved in the rejected register"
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
                self._save_rejected(
                    {
                        "meta": {"id": scenario_id, "name": scenario_id},
                        "input": {},
                    },
                    superseded_spec_hash,
                    LLMResponse(
                        content=superseded_content,
                        request_id=superseded_request_id,
                        requested_model=self.config.model,
                        returned_model=None,
                        finish_reason="error",
                        native_finish_reason=None,
                        system_fingerprint=None,
                        prompt_tokens=None,
                        completion_tokens=None,
                        total_tokens=None,
                        cost=None,
                    ),
                    "replacement intent commit superseded a concurrently "
                    "committed staged recording; prior bytes preserved",
                )
            staged_path.parent.mkdir(parents=True, exist_ok=True)
            fresh.update(cassette, staged_path.name)
            temporary = staged_path.parent / (
                f".{staged_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                temporary.write_text(cassette.to_yaml(), encoding="utf-8")
                fresh.save(self.config.staged_manifest_path)
                os.replace(temporary, staged_path)
                if intent_still_active:
                    # R4-F01: durable operation-bound INSTALLATION evidence —
                    # persisted after the bytes hit disk and before completion
                    # consumption, so a resume can recognise exactly this
                    # installed take (full cassette-byte identity) without a
                    # fresh transport.
                    self._mark_replacement_installed_locked(
                        scenario_id,
                        admission_op,
                        cassette_sha256=hashlib.sha256(staged_path.read_bytes()).hexdigest(),
                        response_identity_hash=response_identity(cassette.response),
                    )
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            # Record the operation-completion binding under the SAME lock:
            # atomic with the cassette commit so a later resume (F14-R05)
            # can recognise this finished recording; the intent scenario is
            # fully consumed only when the completion is resumed/played.
            if intent_still_active:
                self._consume_replace_intent_locked(
                    scenario_id,
                    completed_sha=response_identity(cassette.response),
                    completed_op=admission_op,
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
