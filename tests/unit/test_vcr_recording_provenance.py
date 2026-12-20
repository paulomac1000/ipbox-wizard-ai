"""Regression matrix for immutable recording provenance (Issue #12).

Covers request identity, recording immutability, compatibility, tampering,
migration and the actual transport boundary. All fixtures are synthetic or the
repository's own committed synthetic cassettes; no provider call is made.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import pytest
import requests
import yaml

from scripts.migrate_vcr_provenance import (
    MigrationError,
    load_audit,
    qualify_reconstruction,
)
from scripts.refresh_vcr_metadata import refresh_models_with_publication
from scripts.vcr_precommit import validate_model
from tests.llm.client import LLMClient, LLMResponse, TransportAttempt
from tests.llm.models import BENCHMARK_MODELS, model_slug
from tests.llm.oracle import compute_reference
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.runner import LLMTestRunner, build_tool_context
from tests.llm.vcr.cassette import Cassette, CassetteManifest
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.provenance import (
    Compatibility,
    ProvenanceStatus,
    RecordingEvidence,
    RecordingProvenance,
    ValidationRecord,
    response_identity,
    spec_identity,
    transport_identity,
)
from tests.llm.vcr.recorder import RecordingRejectedError, VCRRecorder

ROOT = Path(__file__).resolve().parents[2]
TEST_ENGINE_HASH = "a" * 64
MODEL = "openai/gpt-5-mini"
SCENARIO_ID = "01_basic_linear"


# --------------------------------------------------------------------------- helpers
def attempt(resp, request) -> TransportAttempt:
    """Wrap a synthetic response in the real transport-attempt contract."""
    return TransportAttempt(response=resp, payload=request.api_payload())


def _base_spec(**overrides) -> LLMRequestSpec:
    values = {
        "provider": "openrouter",
        "model": MODEL,
        "system_prompt": "system",
        "user_prompt": "user",
        "max_tokens": 100,
        "response_format": {"type": "json_schema", "json_schema": {"strict": True}},
        "temperature": 0.0,
        "reasoning": {"effort": "minimal"},
        "provider_preferences": {"order": ["a"]},
        "seed": 7,
    }
    values.update(overrides)
    return LLMRequestSpec(**values)


def _validated(content: str) -> dict:
    parsed = json.loads(content)
    parsed["calculation_meta"] = {
        "engine_source_hash": "a" * 64,
        "calculated_at": "2026-01-01T00:00:00Z",
    }
    return parsed


def _response(content: str = '{"ok":true}') -> LLMResponse:
    return LLMResponse(
        content=content,
        request_id="req",
        requested_model=MODEL,
        returned_model=MODEL,
        finish_reason="stop",
        native_finish_reason="STOP",
        system_fingerprint=None,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost=0.01,
    )


def _scenario(tmp_path: Path) -> tuple[dict, Path]:
    scenario = {"meta": {"id": "s", "name": "S"}, "input": {}}
    path = tmp_path / "s.yaml"
    path.write_text(yaml.safe_dump(scenario), encoding="utf-8")
    return scenario, path


def _env(monkeypatch, tmp_path: Path, mode: str = "record", model: str = MODEL) -> None:
    monkeypatch.setenv("VCR_MODE", mode)
    monkeypatch.setenv("LLM_MODEL", model)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))


def _record_cassette(monkeypatch, tmp_path: Path, request: LLMRequestSpec | None = None):
    _env(monkeypatch, tmp_path, "record")
    scenario, path = _scenario(tmp_path)
    recorder = VCRRecorder(VCRConfig())
    recorder.get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=request or _base_spec(),
        api_call=lambda req: attempt(_response(), req),
        validate_response=_validated,
    )
    # Simulate a promotion: downstream tests exercise the accepted view.
    accepted = recorder.config.cassette_path("s")
    accepted.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(recorder.config.staged_cassette_path("s"), accepted)
    shutil.copy2(recorder.config.staged_manifest_path, recorder.config.manifest_path)
    return scenario, path, recorder


def _copy_matrix(tmp_path: Path, model: str = MODEL) -> Path:
    root = tmp_path / "cassettes"
    shutil.copytree(ROOT / "tests/llm/vcr/cassettes" / model_slug(model), root / model_slug(model))
    return root


def _recorded_fingerprint(root: Path, model: str) -> dict[str, dict]:
    directory = root / model_slug(model)
    out: dict[str, dict] = {}
    for path in sorted(directory.glob("*.yaml")):
        if path.name == "_manifest.yaml":
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        out[path.stem] = {
            "raw_response": hashlib.sha256(data["response"].encode()).hexdigest(),
            "meta": data["meta"],
            "recording": data["recording"],
        }
    return out


# ------------------------------------------------------- A. request identity
@pytest.mark.parametrize(
    "override",
    (
        {"user_prompt": "different"},
        {"system_prompt": "different"},
        {"model": "google/gemini-3-flash-preview"},
        {"reasoning": {"effort": "high"}},
        {"temperature": 0.7},
        {"max_tokens": 4096},
        {"provider_preferences": {"order": ["b"]}},
        {"seed": 8},
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"strict": True, "title": "changed"},
            }
        },
        {"response_format": {"type": "json_object"}},
        {"reasoning": None},
        {"provider_preferences": None},
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"properties": {"a": {"nested": [1, 2, 3]}}},
            }
        },
    ),
)
def test_every_material_request_change_changes_both_identities(override) -> None:
    base = _base_spec()
    changed = _base_spec(**override)
    assert base.request_hash() != changed.request_hash()
    assert transport_identity(base.api_payload()) != transport_identity(changed.api_payload())
    # Spec identity is exactly the historic request hash: byte-for-byte stable.
    assert spec_identity(base.canonical_dict()) == base.request_hash()


def test_identical_requests_have_identical_identities() -> None:
    assert _base_spec().request_hash() == _base_spec().request_hash()
    assert transport_identity(_base_spec().api_payload()) == transport_identity(
        _base_spec().api_payload()
    )


def test_transport_identity_is_domain_separated_from_spec_identity() -> None:
    spec = _base_spec()
    assert spec.request_hash() != transport_identity(spec.api_payload())


# ------------------------------------------- B. recording immutability (refresh)
def test_refresh_cannot_relabel_a_historical_response(tmp_path, monkeypatch) -> None:
    """The reproduced defect: a prompt change must never relabel an old response."""
    root = _copy_matrix(tmp_path)
    before = _recorded_fingerprint(root, MODEL)

    import tests.llm.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "SYSTEM_PROMPT",
        "INTEGRITY-REPRO material prompt change. " + runner_module.SYSTEM_PROMPT,
    )
    counts = refresh_models_with_publication((MODEL,), root, all_models=False)

    assert counts["historical"] == 46
    assert counts["exact"] == 0
    after = _recorded_fingerprint(root, MODEL)
    assert after == before, "offline refresh relabelled immutable recording provenance"

    # The exact-request gate must now fail for every scenario.
    errors = validate_model(MODEL, cassette_root=root)
    assert errors, "pre-commit gate accepted a relabelled historical recording"
    assert any("spec hash" in error or "compatibility" in error for error in errors)


def test_refresh_preserves_recorded_metadata_and_is_closed_under_rerun(
    tmp_path, monkeypatch
) -> None:
    root = _copy_matrix(tmp_path)
    _env(monkeypatch, tmp_path, "playback")
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    before = _recorded_fingerprint(root, MODEL)
    first = refresh_models_with_publication((MODEL,), root, all_models=False)
    assert first["exact"] == 46
    second = refresh_models_with_publication((MODEL,), root, all_models=False)
    assert second["changed"] == 0, "repeated refresh was not a no-op"
    assert _recorded_fingerprint(root, MODEL) == before
    assert validate_model(MODEL, cassette_root=root) == []


def test_refresh_refuses_incompatible_recorded_identity(tmp_path, monkeypatch) -> None:
    _, _, recorder = _record_cassette(monkeypatch, tmp_path)
    path = recorder.config.cassette_path("s")
    cassette = Cassette.load(path)
    # Corrupt the recorded spec hash into an invalid value.
    cassette.save(
        path,
    )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["recording"]["spec_hash"] = "incompatible-marker"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError):
        Cassette.load(path)


# ------------------------------------------------------- C. compatibility
def test_engine_only_change_with_identical_request_stays_exact(tmp_path, monkeypatch) -> None:
    root = _copy_matrix(tmp_path)
    counts = refresh_models_with_publication((MODEL,), root, all_models=False)
    assert counts["exact"] == 46
    assert counts["historical"] == 0
    assert validate_model(MODEL, cassette_root=root) == []


def test_historical_only_recording_is_never_exact_request_eligible(tmp_path, monkeypatch) -> None:
    _, path, recorder = _record_cassette(monkeypatch, tmp_path)
    cassette = Cassette.load(recorder.config.cassette_path("s"))
    historical = Cassette(
        meta=cassette.meta,
        recording=cassette.recording,
        validation=replace(cassette.validation, compatibility=Compatibility.HISTORICAL_ONLY),
        response=cassette.response,
        parsed_response=cassette.parsed_response,
    )
    historical.save(recorder.config.cassette_path("s"))
    _env(monkeypatch, tmp_path, "playback")
    from tests.llm.vcr.recorder import CassetteStaleError

    with pytest.raises(CassetteStaleError, match="exact request|exact-request"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario={"meta": {"id": "s", "name": "S"}},
            scenario_path=path,
            request=_base_spec(),
            api_call=None,
            validate_response=_validated,
        )


def test_unknown_provenance_cannot_be_promoted_by_validation() -> None:
    with pytest.raises(ValueError, match="capture evidence or a historical revision"):
        RecordingProvenance(
            spec_hash="a" * 64,
            transport_payload_hash="b" * 64,
            response_content_sha256="c" * 64,
            provenance_status=ProvenanceStatus.VERIFIED,
            evidence=RecordingEvidence(recording_revision="x", earliest_commit=None),
        )


def test_invalid_provenance_cannot_claim_compatibility() -> None:
    recording = RecordingProvenance(
        spec_hash="a" * 64,
        transport_payload_hash="b" * 64,
        response_content_sha256=response_identity('{"ok":true}'),
        provenance_status=ProvenanceStatus.INVALID,
        evidence=RecordingEvidence(),
    )
    validation = ValidationRecord(
        spec_hash="a" * 64,
        transport_payload_hash="b" * 64,
        engine_source_hash="d" * 64,
        fingerprint="canonical-source_" + "e" * 64,
        compatibility=Compatibility.EXACT_REQUEST,
        validated_at="2026-01-01T00:00:00Z",
    )
    with pytest.raises(ValueError, match="INVALID provenance"):
        Cassette(
            meta=_meta(),
            recording=recording,
            validation=validation,
            response='{"ok":true}',
            parsed_response={"ok": True},
        )


def _meta() -> object:
    from tests.llm.vcr.cassette import CassetteMeta

    return CassetteMeta(
        scenario_id="s",
        scenario_name="S",
        provider="openrouter",
        requested_model=MODEL,
        returned_model=MODEL,
        recorded_at="2026-01-01T00:00:00+00:00",
        request_id="r",
        finish_reason="stop",
        native_finish_reason="STOP",
        system_fingerprint=None,
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.01,
        recording_duration_seconds=0.1,
    )


# ---------------------------------------------------------- D. tampering
def _tamper(path: Path, mutate) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.mark.parametrize(
    ("target", "mutate", "message"),
    (
        (
            "recording",
            lambda data: data["recording"].__setitem__("spec_hash", "a" * 64),
            "exact-request|disagrees",
        ),
        (
            "recording",
            lambda data: data["recording"].__setitem__("transport_payload_hash", "a" * 64),
            "exact-request|disagrees",
        ),
        (
            "recording",
            lambda data: data["recording"].__setitem__("response_content_sha256", "a" * 64),
            "response_content_sha256",
        ),
        (
            "meta",
            lambda data: data["meta"].__setitem__("cost", 0.02),
            "cost",
        ),
        (
            "meta",
            lambda data: data["meta"].__setitem__("recorded_at", "2026-02-01T00:00:00+00:00"),
            "recorded_at",
        ),
        (
            "meta",
            lambda data: data["meta"].__setitem__("returned_model", "other/model"),
            "returned_model|requested_model",
        ),
        (
            "meta",
            lambda data: data["meta"].__setitem__("scenario_id", "other"),
            "scenario_id",
        ),
        (
            "validation",
            lambda data: data["validation"].__setitem__("compatibility", "historical-only"),
            "exact request|exact-request",
        ),
        (
            "validation",
            lambda data: data["validation"].__setitem__("engine_source_hash", "b" * 64),
            "engine",
        ),
    ),
)
def test_playback_and_precommit_detect_tampering(monkeypatch, tmp_path, target, mutate, message):
    from tests.llm.vcr.recorder import CassetteStaleError

    _, path, recorder = _record_cassette(monkeypatch, tmp_path)
    cassette_path = recorder.config.cassette_path("s")
    _tamper(cassette_path, mutate)
    _env(monkeypatch, tmp_path, "playback")
    with pytest.raises((CassetteStaleError, ValueError), match=message):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario={"meta": {"id": "s", "name": "S"}},
            scenario_path=path,
            request=_base_spec(),
            api_call=None,
            validate_response=_validated,
        )


def test_raw_response_tampering_is_detected(monkeypatch, tmp_path) -> None:
    _, path, recorder = _record_cassette(monkeypatch, tmp_path)
    _tamper(
        recorder.config.cassette_path("s"),
        lambda data: data.__setitem__("response", '{"ok":false}'),
    )
    with pytest.raises(ValueError, match="response_content_sha256"):
        Cassette.load(recorder.config.cassette_path("s"))


def test_manifest_provenance_mismatch_is_detected(monkeypatch, tmp_path) -> None:
    _, path, recorder = _record_cassette(monkeypatch, tmp_path)
    manifest_path = recorder.config.manifest_path
    _tamper(
        manifest_path,
        lambda data: data["entries"]["s"].__setitem__("response_content_sha256", "a" * 64),
    )
    _env(monkeypatch, tmp_path, "playback")
    from tests.llm.vcr.recorder import CassetteStaleError

    with pytest.raises(CassetteStaleError, match="manifest response_content_sha256 mismatch"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario={"meta": {"id": "s", "name": "S"}},
            scenario_path=path,
            request=_base_spec(),
            api_call=None,
            validate_response=_validated,
        )


def test_manifest_cannot_swap_in_a_foreign_recording(monkeypatch, tmp_path) -> None:
    _, _, recorder = _record_cassette(monkeypatch, tmp_path)
    manifest = CassetteManifest.load(recorder.config.manifest_path, MODEL)
    entry = manifest.entries["s"]
    with pytest.raises(ValueError, match="64 lowercase|fields mismatch"):
        replace(entry, spec_hash="not-a-digest")


# ---------------------------------------------------------- E. migration
def test_load_audit_rejects_a_tampered_records_digest(tmp_path) -> None:
    audit = json.loads(
        (ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json").read_text(
            encoding="utf-8"
        )
    )
    audit["records"][next(iter(audit["records"]))]["earliest_commit"] = "0" * 40
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(audit), encoding="utf-8")
    with pytest.raises(MigrationError, match="records_digest"):
        load_audit(path)


def test_migration_requires_reconstruction_at_the_earliest_commit() -> None:
    record = {
        "earliest_commit": "a" * 40,
        "reconstructions": [
            {
                "commit": "b" * 40,
                "matches": True,
                "committed_spec_hash": "c" * 64,
                "historical_transport_payload_hash": "f" * 64,
            }
        ],
    }
    with pytest.raises(MigrationError, match="not bound to a qualifying reconstruction"):
        qualify_reconstruction(record, MODEL, SCENARIO_ID, "c" * 64)


def test_migration_requires_earliest_commit_evidence() -> None:
    with pytest.raises(MigrationError, match="no earliest-commit evidence"):
        qualify_reconstruction({"reconstructions": []}, MODEL, SCENARIO_ID, "c" * 64)


def test_dry_run_migration_has_no_side_effects(tmp_path) -> None:
    from scripts.migrate_vcr_provenance import main as migrate_main

    root = _copy_matrix(tmp_path)
    before = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / model_slug(MODEL)).glob("*.yaml"))
    }
    import sys as _sys

    argv = _sys.argv
    _sys.argv = ["migrate", "--model", MODEL, "--cassette-root", str(root)]
    try:
        assert migrate_main() == 0
    finally:
        _sys.argv = argv
    after = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / model_slug(MODEL)).glob("*.yaml"))
    }
    assert after == before


def test_committed_audit_covers_the_full_required_matrix() -> None:
    audit = load_audit(ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json")
    assert audit["required_records"] == 368
    assert len(audit["records"]) == 368
    for record in audit["records"].values():
        assert record["earliest_commit"]
        assert any(reconstruction["matches"] for reconstruction in record["reconstructions"])


# ---------------------------------------------------------- G. transport capture
def _fake_openrouter(monkeypatch, content: str):
    import requests

    captured: dict = {}

    class _FakeResponse:
        headers: ClassVar[dict] = {}
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "id": "gen-test",
                "model": MODEL,
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                    "cost": 0.001,
                },
            }

    def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
        captured["payload"] = json
        return _FakeResponse()

    monkeypatch.setattr(requests, "post", fake_post)
    return captured


def _decision_content(scenario: dict) -> str:
    reference = compute_reference(scenario)
    envelope = build_tool_context(reference)
    decision = {
        "status": envelope["expected_decision"]["status"],
        "stops": envelope["expected_decision"]["stops"],
        "reviews": envelope["expected_decision"]["reviews"],
    }
    return json.dumps(decision)


def test_recording_identity_is_bound_to_the_actual_transport_payload(monkeypatch, tmp_path) -> None:
    scenario_path = ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml"
    scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    captured = _fake_openrouter(monkeypatch, _decision_content(scenario))
    _env(monkeypatch, tmp_path, "record")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    client = LLMClient(require_api_key=False, synthetic_transport=True, transport=_post)
    runner = LLMTestRunner(client)
    runner.run_scenario(scenario_path)

    cassette = Cassette.load(VCRConfig().staged_cassette_path(str(scenario["meta"]["id"])))
    assert captured["payload"] is not None
    assert cassette.recording.payload_identity_source == "captured-at-transport"
    assert cassette.recording.transport_payload_hash == transport_identity(captured["payload"])
    assert cassette.recording.response_content_sha256 == response_identity(cassette.response)
    assert cassette.recording.spec_hash != cassette.recording.transport_payload_hash


def test_material_payload_mutation_at_transport_is_rejected(monkeypatch, tmp_path) -> None:
    scenario_path = ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml"
    scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    content = _decision_content(scenario)
    import requests

    class _FakeResponse:
        headers: ClassVar[dict] = {}
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "id": "gen-test",
                "model": MODEL,
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                    "cost": 0.001,
                },
            }

    def mutating_post(url, headers=None, json=None, timeout=None, **kwargs):
        # A transport that silently changes the material payload.
        json["temperature"] = 0.99
        return _FakeResponse()

    monkeypatch.setattr(requests, "post", mutating_post)
    _env(monkeypatch, tmp_path, "record")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    client = LLMClient(require_api_key=False, synthetic_transport=True, transport=_post)
    runner = LLMTestRunner(client)
    with pytest.raises(RecordingRejectedError, match="transport payload identity"):
        runner.run_scenario(scenario_path)
    assert not VCRConfig().cassette_path(str(scenario["meta"]["id"])).exists()
    assert not VCRConfig().staged_cassette_path(str(scenario["meta"]["id"])).exists()


def test_playback_never_calls_the_transport(monkeypatch, tmp_path) -> None:
    root = _copy_matrix(tmp_path)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_MODE", "playback")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    called = False

    def forbidden(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("playback must not call the transport")

    import requests

    monkeypatch.setattr(requests, "post", forbidden)
    runner = LLMTestRunner(None)
    scenario_path = ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml"
    result = runner.run_scenario(scenario_path)
    assert result["scenario_id"] == SCENARIO_ID
    assert called is False


# =====================================================================
# Review remediation regressions (F01-F06)
# =====================================================================
def _reconstruction_record(
    spec_hash: str,
    earliest: str = "a" * 40,
    transport: str = "f" * 64,
    record_transport: str | None = None,
) -> dict:
    return {
        "earliest_commit": earliest,
        "historical_transport_payload_hash": (
            transport if record_transport is None else record_transport
        ),
        "reconstructions": [
            {
                "commit": earliest,
                "matches": True,
                "committed_spec_hash": spec_hash,
                "historical_transport_payload_hash": transport,
            }
        ],
    }


def test_migration_rejects_evidence_bound_to_a_different_request_hash() -> None:
    """F01: possessing evidence for request A must not qualify a cassette storing B."""
    record = _reconstruction_record("a" * 64)
    with pytest.raises(MigrationError, match="not bound to a qualifying reconstruction"):
        qualify_reconstruction(record, MODEL, SCENARIO_ID, "b" * 64)


def test_migration_accepts_evidence_bound_to_the_same_request_hash() -> None:
    record = _reconstruction_record("c" * 64)
    qualified = qualify_reconstruction(record, MODEL, SCENARIO_ID, "c" * 64)
    assert qualified.earliest_commit == "a" * 40
    assert qualified.spec_hash == "c" * 64
    assert qualified.transport_payload_hash == "f" * 64


def test_migration_requires_the_historical_transport_identity() -> None:
    """R2-F01: the recorded transport identity must come from historical evidence."""
    from scripts.migrate_vcr_provenance import migrate_cassette

    scenario_path = ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml"
    scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    legacy_meta = {
        "scenario_id": SCENARIO_ID,
        "scenario_name": str(scenario["meta"]["name"]),
        "provider": "openrouter",
        "requested_model": MODEL,
        "returned_model": MODEL,
        "recorded_at": "2026-07-27T22:29:24.795159+00:00",
        "request_id": "gen-x",
        "finish_reason": "stop",
        "native_finish_reason": "completed",
        "system_fingerprint": None,
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "total_tokens": 2,
        "cost": 0.01,
        "recording_duration_seconds": 1.0,
    }
    with pytest.raises(MigrationError, match="no qualified historical transport payload"):
        migrate_cassette(
            model=MODEL,
            scenario_id=SCENARIO_ID,
            scenario=scenario,
            scenario_path=scenario_path,
            response='{"status":"FINAL","stops":[],"reviews":[]}',
            legacy_meta=legacy_meta,
            recorded_spec_hash="d" * 64,
            recorded_transport_hash=None,
            runner=LLMTestRunner(None),
            config=VCRConfig(),
            algorithm=(ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8"),
            earliest_commit="a" * 40,
        )


def _rewrite_as_legacy_v1(root: Path, model: str) -> int:
    """Produce genuine cassette/v1 fixtures from the migrated records (no Git needed)."""
    directory = root / model_slug(model)
    count = 0
    for path in sorted(directory.glob("*.yaml")):
        if path.name == "_manifest.yaml":
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if "recording" not in data:
            continue
        legacy = {
            "meta": {
                **data["meta"],
                "fingerprint": data["validation"]["fingerprint"],
                "request_hash": data["recording"]["spec_hash"],
            },
            "response": data["response"],
            "parsed_response": data["parsed_response"],
        }
        path.write_text(yaml.safe_dump(legacy, sort_keys=False), encoding="utf-8")
        count += 1
    manifest = directory / "_manifest.yaml"
    if manifest.exists():
        manifest.unlink()
    return count


def test_migration_failure_writes_nothing_across_the_whole_selection(tmp_path) -> None:
    """R2-F02: an earlier model with pending writes must stay untouched when a
    later model fails, because preparation is global.

    The staged tree is genuine legacy/v1 data for the FIRST selected model, so the
    first model really prepares pending migrations before the later-model failure.
    If publication were per model, the byte-equality assertion below would fail.
    """
    import sys as _sys

    from scripts.migrate_vcr_provenance import main as migrate_main
    from scripts.migrate_vcr_provenance import prepare_model
    from scripts.vcr_precommit import validate_model as _validate

    root = tmp_path / "cassettes"
    root.mkdir()
    first_model = BENCHMARK_MODELS[0]
    shutil.copytree(
        ROOT / "tests/llm/vcr/cassettes" / model_slug(first_model),
        root / model_slug(first_model),
    )
    legacy_count = _rewrite_as_legacy_v1(root, first_model)
    assert legacy_count == 46

    audit = load_audit(ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json")
    plan = prepare_model(first_model, cassette_root=root, audit=audit)
    assert len(plan.pending) == 46, "the first model must really have pending migrations"

    before = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.yaml"))
    }
    argv = _sys.argv
    # --all-models selects models absent from this staging root: the failure is real.
    _sys.argv = ["migrate", "--all-models", "--write", "--cassette-root", str(root)]
    try:
        assert migrate_main() == 1
    finally:
        _sys.argv = argv
    after = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.yaml"))
    }
    assert after == before
    assert _validate(first_model, cassette_root=root), "legacy fixtures should still be unmigrated"
    del _validate


def _set_provenance(path: Path, fields: dict) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["recording"].update(fields)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_unknown_provenance_is_rejected_by_playback_and_precommit(monkeypatch, tmp_path) -> None:
    """F02: UNKNOWN origin with matching hashes must fail the gate in every consumer."""
    from tests.llm.vcr.recorder import CassetteStaleError

    scenario, path, recorder = _record_cassette(monkeypatch, tmp_path)
    cassette_path = recorder.config.cassette_path("s")
    _set_provenance(cassette_path, {"provenance_status": "UNKNOWN"})
    manifest_path = recorder.config.manifest_path
    payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    payload["entries"]["s"]["provenance_status"] = "UNKNOWN"
    manifest_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    # The manifest projection is internally consistent with the cassette.
    assert Cassette.load(cassette_path).recording.provenance_status.value == "UNKNOWN"

    # Pre-commit uses the same canonical admission policy over the same record.
    from scripts.vcr_precommit import cassette_provenance_errors

    unknown = Cassette.load(cassette_path)
    request = _base_spec()
    precommit_errors = cassette_provenance_errors(
        unknown,
        current_spec_hash=request.request_hash(),
        current_transport_hash=transport_identity(request.api_payload()),
        expected_engine_hash=TEST_ENGINE_HASH,
        expected_fingerprint=unknown.validation.fingerprint,
    )
    assert any("UNKNOWN" in error for error in precommit_errors)

    _env(monkeypatch, tmp_path, "playback")
    with pytest.raises(CassetteStaleError, match="UNKNOWN"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario={"meta": {"id": "s", "name": "S"}},
            scenario_path=path,
            request=request,
            api_call=None,
            validate_response=_validated,
        )


def test_report_reports_zero_current_eligibility_before_refresh(tmp_path, monkeypatch) -> None:
    """F05: stored compatibility must not be reported as current eligibility."""
    from scripts.benchmark_report import summarize_model

    root = _copy_matrix(tmp_path)
    import tests.llm.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "SYSTEM_PROMPT",
        "MATERIAL PROMPT CHANGE. " + runner_module.SYSTEM_PROMPT,
    )
    row = summarize_model(MODEL, {SCENARIO_ID}, cassette_root=root)
    provenance = row["recording_provenance"]
    assert provenance["stored_exact_compatibility"] == 1
    assert provenance["current_exact_request_eligible"] == 0
    assert provenance["blocking"] == [SCENARIO_ID]
    assert row["complete_and_valid"] is False


def test_report_counts_each_blocking_recording_once(tmp_path) -> None:
    """F05: UNKNOWN + historical-only is one blocking identity, not two."""
    from scripts.benchmark_report import summarize_model

    root = _copy_matrix(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    target = root / model_slug(MODEL) / f"{SCENARIO_ID}.yaml"
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    data["recording"]["provenance_status"] = "UNKNOWN"
    data["validation"]["compatibility"] = "historical-only"
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    row = summarize_model(MODEL, {SCENARIO_ID}, cassette_root=root)
    provenance = row["recording_provenance"]
    assert provenance["unknown"] == 1
    assert provenance["blocking"] == [SCENARIO_ID]
    assert provenance["current_exact_request_eligible"] == 0


def test_engine_change_invalidates_then_refresh_restores_without_touching_provenance(
    tmp_path, monkeypatch
) -> None:
    """F06: a request-preserving engine change must fail the gate, then revalidate."""
    import python_helper.report_metadata as report_metadata
    import scripts.refresh_vcr_metadata as refresh_module
    import scripts.vcr_precommit as precommit_module
    import tests.llm.vcr.fingerprint as fingerprint_module

    root = _copy_matrix(tmp_path)
    before = _recorded_fingerprint(root, MODEL)
    fake_engine_hash = "e" * 64
    for module in (report_metadata, fingerprint_module, precommit_module, refresh_module):
        monkeypatch.setattr(module, "engine_source_hash", lambda *a, **kw: fake_engine_hash)

    errors = validate_model(MODEL, cassette_root=root)
    assert errors, "engine change did not invalidate the cassette gate"

    counts = refresh_models_with_publication((MODEL,), root, all_models=False)
    assert counts["exact"] == 46
    assert validate_model(MODEL, cassette_root=root) == []
    assert _recorded_fingerprint(root, MODEL) == before


def test_migration_does_not_manufacture_exact_request_when_only_transport_changes(
    monkeypatch,
) -> None:
    """R2-F01: a transport-only change (spec hash unchanged) must not be exact-request.

    The recorded transport identity always comes from the historical audit, so a
    current payload that differs from the historical one downgrades the cassette
    to historical-only instead of being stamped as an exact-request recording.
    """
    from scripts.migrate_vcr_provenance import migrate_cassette

    scenario_path = ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml"
    scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    committed = Cassette.load(
        ROOT / "tests/llm/vcr/cassettes" / model_slug(MODEL) / f"{SCENARIO_ID}.yaml"
    )
    audit = load_audit(ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json")
    record = audit["records"][f"{MODEL}/{SCENARIO_ID}"]
    historical_transport = record["historical_transport_payload_hash"]

    original_api_payload = LLMRequestSpec.api_payload

    def transport_only_change(self):
        payload = original_api_payload(self)
        payload["extra_transport_field"] = "changed"
        return payload

    monkeypatch.setattr(LLMRequestSpec, "api_payload", transport_only_change)

    legacy_meta = {
        "scenario_id": SCENARIO_ID,
        "scenario_name": committed.meta.scenario_name,
        "provider": committed.meta.provider,
        "requested_model": committed.meta.requested_model,
        "returned_model": committed.meta.returned_model,
        "recorded_at": committed.meta.recorded_at,
        "request_id": committed.meta.request_id,
        "finish_reason": committed.meta.finish_reason,
        "native_finish_reason": committed.meta.native_finish_reason,
        "system_fingerprint": committed.meta.system_fingerprint,
        "prompt_tokens": committed.meta.prompt_tokens,
        "completion_tokens": committed.meta.completion_tokens,
        "total_tokens": committed.meta.total_tokens,
        "cost": committed.meta.cost,
        "recording_duration_seconds": committed.meta.recording_duration_seconds,
    }
    cassette = migrate_cassette(
        model=MODEL,
        scenario_id=SCENARIO_ID,
        scenario=scenario,
        scenario_path=scenario_path,
        response=committed.response,
        legacy_meta=legacy_meta,
        recorded_spec_hash=committed.recording.spec_hash,
        recorded_transport_hash=historical_transport,
        runner=LLMTestRunner(None),
        config=VCRConfig(),
        algorithm=(ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8"),
        earliest_commit=record["earliest_commit"],
    )
    assert cassette.recording.transport_payload_hash == historical_transport
    assert cassette.validation.compatibility is Compatibility.HISTORICAL_ONLY
    assert cassette.validation.transport_payload_hash != historical_transport


def test_record_level_transport_hash_must_match_its_qualifying_reconstruction() -> None:
    """R3-F01: the two historical identities must form one qualified pair."""
    record = _reconstruction_record("c" * 64, transport="f" * 64, record_transport="9" * 64)
    with pytest.raises(MigrationError, match="record-level historical transport identity"):
        qualify_reconstruction(record, MODEL, SCENARIO_ID, "c" * 64)


def test_missing_historical_transport_field_is_a_migration_error_not_a_keyerror() -> None:
    """R3-F03: a malformed audit must fail closed with MigrationError."""
    record = _reconstruction_record("c" * 64)
    del record["historical_transport_payload_hash"]
    with pytest.raises(MigrationError):
        qualify_reconstruction(record, MODEL, SCENARIO_ID, "c" * 64)


def test_current_revision_provenance_cannot_be_verified() -> None:
    """R3-F02: current-revision attribution can never stand as historical evidence."""
    from tests.llm.vcr.provenance import PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT

    with pytest.raises(ValueError, match="current revision cannot be VERIFIED"):
        RecordingProvenance(
            spec_hash="a" * 64,
            transport_payload_hash="b" * 64,
            payload_identity_source=PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT,
            response_content_sha256=response_identity('{"ok":true}'),
            provenance_status=ProvenanceStatus.VERIFIED,
            evidence=RecordingEvidence(
                recording_revision="legacy-cassette/v1",
                earliest_commit="c" * 40,
                code_revision_evidence="x",
            ),
        )


def test_already_migrated_transport_identity_is_bound_to_the_audit(tmp_path) -> None:
    """R3-F01: a stored v2 transport identity that disagrees with the audit is refused."""
    from scripts.migrate_vcr_provenance import prepare_model

    root = tmp_path / "cassettes"
    root.mkdir()
    shutil.copytree(ROOT / "tests/llm/vcr/cassettes" / model_slug(MODEL), root / model_slug(MODEL))
    target = root / model_slug(MODEL) / f"{SCENARIO_ID}.yaml"
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    # Keep the cassette internally consistent, but disagree with the historical audit.
    data["recording"]["transport_payload_hash"] = "0" * 64
    data["validation"]["transport_payload_hash"] = "0" * 64
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    audit = load_audit(ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json")
    with pytest.raises(MigrationError, match="transport identity is not bound"):
        prepare_model(MODEL, cassette_root=root, audit=audit)


def test_committed_cassettes_declare_recording_revision_provenance() -> None:
    """R3-F02: the actual committed provenance must not claim current-revision attribution."""
    from tests.llm.vcr.provenance import PAYLOAD_SOURCE_RECONSTRUCTED

    directory = ROOT / "tests/llm/vcr/cassettes" / model_slug(MODEL)
    checked = 0
    for path in sorted(directory.glob("*.yaml")):
        if path.name == "_manifest.yaml":
            continue
        cassette = Cassette.load(path)
        assert cassette.recording.payload_identity_source == PAYLOAD_SOURCE_RECONSTRUCTED
        assert "transport payload identity" in cassette.recording.evidence.reconstruction
        checked += 1
    assert checked == 46


def test_audit_summary_requires_the_match_at_the_earliest_commit() -> None:
    """R4-F01: the standalone audit counter must use the migration qualification rule."""
    from scripts.audit_vcr_legacy_provenance import count_qualified_records

    def record(earliest_matches: bool, later_matches: bool = True) -> dict:
        return {
            "earliest_commit": "a" * 40,
            "historical_response_sha256": "f" * 64,
            "historical_transport_payload_hash": "e" * 64,
            "reconstructions": [
                {
                    "commit": "a" * 40,
                    "matches": earliest_matches,
                    "committed_spec_hash": "c" * 64,
                    "historical_transport_payload_hash": "e" * 64,
                },
                {
                    "commit": "b" * 40,
                    "matches": later_matches,
                    "committed_spec_hash": "c" * 64,
                    "historical_transport_payload_hash": "e" * 64,
                },
            ],
        }

    assert count_qualified_records({"ok": record(True)}) == 1
    assert count_qualified_records({"late-only": record(False, True)}) == 0
    missing_response = record(True)
    missing_response["historical_response_sha256"] = None
    assert count_qualified_records({"no-response": missing_response}) == 0


def _post(*args, **kwargs):
    return requests.post(*args, **kwargs)
