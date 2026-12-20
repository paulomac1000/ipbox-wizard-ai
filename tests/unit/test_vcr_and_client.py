from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import requests
import yaml

from tests.llm.client import LLMClient, LLMResponse, TransportAttempt
from tests.llm.models import BENCHMARK_MODELS, get_model_profile
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.cassette import Cassette, CassetteManifest
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.recorder import (
    CassetteMissingError,
    CassetteStaleError,
    RecordingRejectedError,
    VCRRecorder,
)


def attempt(resp, request) -> TransportAttempt:
    """Wrap a synthetic response in the real transport-attempt contract."""
    return TransportAttempt(response=resp, payload=request.api_payload())


TEST_ENGINE_HASH = "a" * 64


def validated(content: str) -> dict:
    parsed = json.loads(content)
    parsed["calculation_meta"] = {
        "engine_source_hash": TEST_ENGINE_HASH,
        "calculated_at": "2026-01-01T00:00:00Z",
    }
    return parsed


def response(content='{"ok":true}', finish="stop") -> LLMResponse:
    return LLMResponse(
        content=content,
        request_id="req",
        requested_model="google/gemini-3-flash-preview",
        returned_model="google/gemini-3-flash-preview",
        finish_reason=finish,
        native_finish_reason="STOP",
        system_fingerprint="fp",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost=0.01,
    )


def spec(model="google/gemini-3-flash-preview") -> LLMRequestSpec:
    return LLMRequestSpec(
        provider="openrouter",
        model=model,
        system_prompt="system",
        user_prompt="user",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )


def scenario_file(tmp_path: Path) -> tuple[dict, Path]:
    scenario = {"meta": {"id": "s", "name": "S"}, "input": {}, "assertions": {"x": True}}
    path = tmp_path / "s.yaml"
    path.write_text(yaml.safe_dump(scenario), encoding="utf-8")
    return scenario, path


def set_config_env(
    monkeypatch, tmp_path: Path, mode="playback", model="google/gemini-3-flash-preview"
):
    monkeypatch.setenv("VCR_MODE", mode)
    monkeypatch.setenv("LLM_MODEL", model)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))


def publish_staged_to_accepted(recorder: VCRRecorder) -> None:
    """Simulate a promotion in fixtures: staged candidate bytes become accepted.

    Real promotions run through tests/llm/vcr/publication.py; record tests that
    exercise the accepted-view (playback, tampering) need the same bytes in the
    accepted root.
    """
    accepted_cassette = recorder.config.cassette_path("s")
    accepted_cassette.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(recorder.config.staged_cassette_path("s"), accepted_cassette)
    shutil.copy2(recorder.config.staged_manifest_path, recorder.config.manifest_path)


def record_valid_cassette(monkeypatch, tmp_path: Path) -> tuple[dict, Path, VCRRecorder]:
    set_config_env(monkeypatch, tmp_path, "record")
    scenario, path = scenario_file(tmp_path)
    recorder = VCRRecorder(VCRConfig())
    recorder.get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=spec(),
        api_call=lambda req: attempt(response(), req),
        validate_response=validated,
    )
    publish_staged_to_accepted(recorder)
    return scenario, path, recorder


def test_model_profiles_cover_eight_distinct_families() -> None:
    assert BENCHMARK_MODELS == (
        "google/gemini-3-flash-preview",
        "anthropic/claude-haiku-4.5",
        "deepseek/deepseek-chat-v3.1",
        "minimax/minimax-m2.5",
        "moonshotai/kimi-k2.5",
        "qwen/qwen3.5-flash-02-23",
        "mistralai/mistral-small-24b-instruct-2501",
        "openai/gpt-5-mini",
    )
    assert len({get_model_profile(model).family for model in BENCHMARK_MODELS}) == 8
    json_object_models = {
        model
        for model in BENCHMARK_MODELS
        if get_model_profile(model).response_format_type == "json_object"
    }
    # MiniMax needs json_object: its DigitalOcean provider returns null content with json_schema.
    assert json_object_models <= {"minimax/minimax-m2.5"}
    with pytest.raises(ValueError):
        get_model_profile("openai/gpt-5-nano")
    with pytest.raises(ValueError):
        get_model_profile("z-ai/glm-4.7-flash")
    with pytest.raises(ValueError):
        get_model_profile("bad")


def test_request_hash_changes_for_every_material_field() -> None:
    a = spec()
    assert a.request_hash() == spec().request_hash()
    # Build an otherwise identical request with one changed field.
    b = LLMRequestSpec(
        provider=a.provider,
        model=a.model,
        system_prompt=a.system_prompt,
        user_prompt="different",
        temperature=a.temperature,
        max_tokens=a.max_tokens,
        response_format=a.response_format,
        provider_preferences=a.provider_preferences,
        seed=a.seed,
        reasoning=a.reasoning,
    )
    assert a.request_hash() != b.request_hash()
    assert a.api_payload()["reasoning"] == {"effort": "minimal"}


def test_playback_missing_never_calls_api(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path)
    scenario, path = scenario_file(tmp_path)
    called = False

    def api(_):
        nonlocal called
        called = True
        return response()

    with pytest.raises(CassetteMissingError):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(api(req), req),
            validate_response=validated,
        )
    assert called is False


def test_record_then_offline_playback(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, "record")
    scenario, path = scenario_file(tmp_path)
    recorder = VCRRecorder(VCRConfig())
    live, parsed = recorder.get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=spec(),
        api_call=lambda req: attempt(response(), req),
        validate_response=validated,
    )
    assert parsed == validated('{"ok":true}')
    # Individual recording stages the candidate (#14); the accepted root is
    # mutated only by a promotion.
    assert recorder.config.staged_cassette_path("s").exists()
    assert recorder.config.staged_manifest_path.exists()
    assert not recorder.config.cassette_path("s").exists()
    publish_staged_to_accepted(recorder)
    monkeypatch.setenv("VCR_MODE", "playback")
    playback, parsed2 = VCRRecorder(VCRConfig()).get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=spec(),
        api_call=None,
        validate_response=validated,
    )
    assert playback.content == live.content
    assert parsed2 == parsed


def test_cassette_meta_rejects_incomplete_finish_reason(monkeypatch, tmp_path) -> None:
    _, _, recorder = record_valid_cassette(monkeypatch, tmp_path)
    cassette = Cassette.load(recorder.config.cassette_path("s"))
    with pytest.raises(ValueError, match="finish_reason"):
        replace(cassette.meta, finish_reason="length")


def _tamper_manifest(path: Path, scenario_id: str, field: str, value: object) -> None:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["entries"][scenario_id][field] = value
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("returned_model", "provider/substituted-model", "returned_model"),
        ("recorded_at", "2026-01-02T00:00:00+00:00", "recorded_at"),
        ("cost", 0.02, "cost"),
    ),
)
def test_playback_rejects_manifest_identity_tampering(
    monkeypatch, tmp_path, field: str, value: object, message: str
) -> None:
    scenario, path, recorder = record_valid_cassette(monkeypatch, tmp_path)
    _tamper_manifest(recorder.config.manifest_path, "s", field, value)
    monkeypatch.setenv("VCR_MODE", "playback")
    with pytest.raises(CassetteStaleError, match=message):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=None,
            validate_response=validated,
        )


def test_record_mode_reuses_valid_cassette_without_calling_api(monkeypatch, tmp_path) -> None:
    scenario, path, recorder = record_valid_cassette(monkeypatch, tmp_path)
    cassette_path = recorder.config.cassette_path("s")
    original = cassette_path.read_bytes()
    called = False

    def api(_):
        nonlocal called
        called = True
        return response(content='{"ok":false}')

    played, parsed = VCRRecorder(VCRConfig()).get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=spec(),
        api_call=lambda req: attempt(api(req), req),
        validate_response=validated,
    )
    assert called is False
    assert parsed == validated('{"ok":true}')
    assert played.content == '{"ok":true}'
    assert cassette_path.read_bytes() == original


def test_record_mode_refuses_to_overwrite_stale_cassette(monkeypatch, tmp_path) -> None:
    scenario, path, recorder = record_valid_cassette(monkeypatch, tmp_path)
    cassette_path = recorder.config.cassette_path("s")
    original = cassette_path.read_bytes()
    changed = LLMRequestSpec(
        provider="openrouter",
        model="google/gemini-3-flash-preview",
        system_prompt="system",
        user_prompt="changed",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )
    called = False

    def api(_):
        nonlocal called
        called = True
        return response()

    with pytest.raises(CassetteStaleError, match="Refusing to overwrite"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=changed,
            api_call=lambda req: attempt(api(req), req),
            validate_response=validated,
        )
    assert called is False
    assert cassette_path.read_bytes() == original


def test_playback_detects_stale_request(monkeypatch, tmp_path) -> None:
    scenario, path, _ = record_valid_cassette(monkeypatch, tmp_path)
    monkeypatch.setenv("VCR_MODE", "playback")
    with pytest.raises(CassetteStaleError):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=LLMRequestSpec(
                provider="openrouter",
                model="google/gemini-3-flash-preview",
                system_prompt="s",
                user_prompt="changed",
                temperature=None,
                max_tokens=100,
                response_format={"type": "json_object"},
                reasoning={"effort": "minimal"},
            ),
            api_call=None,
            validate_response=validated,
        )


def test_record_rejects_invalid_or_truncated_response(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, "record")
    scenario, path = scenario_file(tmp_path)
    recorder = VCRRecorder(VCRConfig())
    with pytest.raises(RecordingRejectedError):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(response("not json"), req),
            validate_response=validated,
        )
    assert not recorder.config.cassette_path("s").exists()
    assert not recorder.config.staged_cassette_path("s").exists()
    assert not recorder.config.staged_manifest_path.exists()
    rejected_files = list(
        (recorder.config.rejected_root / recorder.config.model_slug).glob("s__*.json")
    )
    assert len(rejected_files) == 1
    with pytest.raises(RecordingRejectedError):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(response(finish="length"), req),
            validate_response=validated,
        )


def test_rejected_attempts_are_immutable_and_all_costs_are_counted(monkeypatch, tmp_path) -> None:
    from scripts.record_model import rejected_cost_since

    set_config_env(monkeypatch, tmp_path, "record")
    scenario, path = scenario_file(tmp_path)
    recorder = VCRRecorder(VCRConfig())
    attempts = (
        replace(response("not json"), request_id="req-one", cost=0.02),
        replace(response("still not json"), request_id="req-two", cost=0.03),
    )
    for rejected in attempts:
        with pytest.raises(RecordingRejectedError):
            recorder.get_or_record(
                scenario=scenario,
                scenario_path=path,
                request=spec(),
                api_call=lambda req, value=rejected: attempt(value, req),
                validate_response=validated,
            )

    rejected_dir = recorder.config.rejected_root / recorder.config.model_slug
    files = sorted(rejected_dir.glob("s__*.json"))
    assert len(files) == 2
    assert len({file.name for file in files}) == 2
    payloads = [json.loads(file.read_text(encoding="utf-8")) for file in files]
    assert {payload["metadata"]["request_id"] for payload in payloads} == {
        "req-one",
        "req-two",
    }
    assert rejected_cost_since(recorder.config.rejected_root, since=0) == pytest.approx(0.05)


def test_cassette_and_manifest_reject_noncanonical_fields(tmp_path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        "meta: {}\nresponse: x\nparsed_response: {}\nunexpected: true\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="fields mismatch"):
        Cassette.load(path)
    manifest = tmp_path / "m.yaml"
    manifest.write_text(
        "model: x\ngenerated_at: '2026-01-01T00:00:00Z'\nentries: {}\nunexpected: true\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="fields mismatch"):
        CassetteManifest.load(manifest, "x")


def test_vcr_config_model_only_path(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, model="anthropic/claude-haiku-4.5")
    config = VCRConfig()
    assert config.model_directory.name == "anthropic_claude_haiku_4_5"
    assert "openrouter" not in str(config.model_directory.relative_to(config.cassettes_root))


def test_client_requires_key_and_rejects_provider(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError):
        LLMClient()
    monkeypatch.setenv("LLM_PROVIDER", "direct")
    with pytest.raises(ValueError):
        LLMClient(require_api_key=False, synthetic_transport=True, transport=_post)


def test_request_spec_snapshots_mutable_inputs_and_returns_independent_payloads() -> None:
    response_format = {"type": "json_schema", "json_schema": {"strict": True}}
    reasoning = {"effort": "minimal"}
    request = LLMRequestSpec(
        provider="openrouter",
        model="google/gemini-3-flash-preview",
        system_prompt="system",
        user_prompt="user",
        max_tokens=100,
        response_format=response_format,
        reasoning=reasoning,
    )
    original_hash = request.request_hash()
    response_format["json_schema"]["strict"] = False
    reasoning["effort"] = "high"
    assert request.request_hash() == original_hash
    assert request.api_payload()["reasoning"] == {"effort": "minimal"}

    payload = request.api_payload()
    payload["response_format"]["json_schema"]["strict"] = False
    payload["reasoning"]["effort"] = "high"
    assert request.request_hash() == original_hash
    assert request.api_payload()["response_format"]["json_schema"]["strict"] is True


def test_none_mode_requires_complete_finish_reason(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, "none")
    scenario, path = scenario_file(tmp_path)
    with pytest.raises(RecordingRejectedError, match="finish_reason"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(response(finish=None), req),
            validate_response=validated,
        )


def test_none_mode_rejects_returned_model_substitution(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, "none")
    scenario, path = scenario_file(tmp_path)
    substituted = replace(response(), returned_model="provider/substituted-model")
    with pytest.raises(RecordingRejectedError, match="returned_model"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(substituted, req),
            validate_response=validated,
        )


def test_playback_rejects_tampered_parsed_response(monkeypatch, tmp_path) -> None:
    scenario, path, recorder = record_valid_cassette(monkeypatch, tmp_path)
    cassette_path = recorder.config.cassette_path("s")
    cassette = Cassette.load(cassette_path)
    Cassette(
        meta=cassette.meta,
        recording=cassette.recording,
        validation=cassette.validation,
        response=cassette.response,
        parsed_response=validated('{"ok":false}'),
    ).save(cassette_path)

    monkeypatch.setenv("VCR_MODE", "playback")
    with pytest.raises(CassetteStaleError, match="parsed_response"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=None,
            validate_response=validated,
        )


def test_client_retries_only_safe_transient_failures(monkeypatch) -> None:
    import requests

    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    client = LLMClient(require_api_key=False, synthetic_transport=True, transport=_post)
    sleeps = []
    monkeypatch.setattr("tests.llm.client.time.sleep", sleeps.append)

    response_429 = requests.Response()
    response_429.status_code = 429
    response_429.headers["Retry-After"] = "0"
    attempts = 0

    def transient(payload, timeout=180):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise requests.HTTPError(response=response_429)
        return response()

    monkeypatch.setattr(client, "call", lambda payload, timeout=180, **_: transient(payload))
    assert client.call_with_retry({"model": "x"}, retries=1).content
    assert attempts == 2
    assert sleeps == [0.0]

    response_500 = requests.Response()
    response_500.status_code = 500
    attempts = 0

    def permanent(payload, timeout=180):
        nonlocal attempts
        attempts += 1
        raise requests.HTTPError(response=response_500)

    monkeypatch.setattr(client, "call", lambda payload, timeout=180, **_: permanent(payload))
    with pytest.raises(requests.HTTPError):
        client.call_with_retry({"model": "x"}, retries=2, delay=0)
    assert attempts == 1


def test_client_does_not_retry_read_timeout_or_decode_failure(monkeypatch) -> None:
    import requests

    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    client = LLMClient(require_api_key=False, synthetic_transport=True, transport=_post)
    attempts = 0

    def read_timeout(payload, timeout=180):
        nonlocal attempts
        attempts += 1
        raise requests.ReadTimeout("response may have started")

    monkeypatch.setattr(client, "call", lambda payload, timeout=180, **_: read_timeout(payload))
    with pytest.raises(requests.ReadTimeout):
        client.call_with_retry({"model": "x"}, retries=2, delay=0)
    assert attempts == 1

    attempts = 0

    def decode_failure(payload, timeout=180):
        nonlocal attempts
        attempts += 1
        raise ValueError("invalid JSON")

    monkeypatch.setattr(client, "call", lambda payload, timeout=180, **_: decode_failure(payload))
    with pytest.raises(ValueError, match="invalid JSON"):
        client.call_with_retry({"model": "x"}, retries=2, delay=0)
    assert attempts == 1


def test_vcr_precommit_rejects_incomplete_or_tampered_payload(monkeypatch, tmp_path) -> None:
    from scripts.vcr_precommit import cassette_payload_errors

    _, _, recorder = record_valid_cassette(monkeypatch, tmp_path)
    cassette = Cassette.load(recorder.config.cassette_path("s"))
    assert cassette_payload_errors(cassette, validated('{"ok":true}')) == []

    with pytest.raises(ValueError, match="finish_reason"):
        replace(cassette.meta, finish_reason=None)
    assert any(
        "parsed_response" in error
        for error in cassette_payload_errors(cassette, validated('{"ok":false}'))
    )
    substituted = Cassette(
        meta=replace(cassette.meta, returned_model="provider/substituted-model"),
        recording=cassette.recording,
        validation=cassette.validation,
        response=cassette.response,
        parsed_response=cassette.parsed_response,
    )
    assert any(
        "returned_model" in error
        for error in cassette_payload_errors(
            substituted, validated('{"ok":true}'), "google/gemini-3-flash-preview"
        )
    )


def test_vcr_precommit_detects_orphan_cassette_files(tmp_path) -> None:
    from scripts.vcr_precommit import orphan_cassette_ids

    (tmp_path / "known.yaml").write_text("x", encoding="utf-8")
    (tmp_path / "orphan.yaml").write_text("x", encoding="utf-8")
    (tmp_path / "_manifest.yaml").write_text("x", encoding="utf-8")
    assert orphan_cassette_ids(tmp_path, {"known"}) == {"orphan"}


def test_recording_scripts_fail_closed_and_offer_no_force_override() -> None:
    import subprocess
    import sys

    root = Path(__file__).parents[2]
    process = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/record_model.py"),
            "--model",
            "google/gemini-3-flash-preview",
            "--force",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 2
    assert "unrecognized arguments: --force" in process.stderr
    shell = (root / "scripts/record_all_models.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" in shell


def test_workflows_harden_checkout_and_shell_inputs() -> None:
    root = Path(__file__).parents[2]
    deterministic = (root / ".github/workflows/deterministic-ci.yml").read_text(encoding="utf-8")
    paid = (root / ".github/workflows/llm-benchmark.yml").read_text(encoding="utf-8")
    assert "persist-credentials: false" in deterministic
    assert "persist-credentials: false" in paid
    assert "BENCHMARK_MODEL: ${{ inputs.model }}" in paid
    assert "MAX_COST_PER_MODEL_USD: ${{ inputs.max-cost-per-model-usd }}" in paid
    assert "MAX_TOTAL_COST_USD: ${{ inputs.max-total-cost-usd }}" in paid
    assert "inputs.confirmation == 'RUN_PAID_BENCHMARK'" in paid
    assert "must be finite and > 0" in paid
    assert "0 disables" not in paid
    assert 'if [ "${{ inputs.model }}"' not in paid


def test_record_model_refuses_to_overwrite_stale_cassette(monkeypatch, tmp_path) -> None:
    import sys

    import scripts.record_model as record_model

    scenario_dir = tmp_path / "scenarios"
    cassette_root = tmp_path / "cassettes"
    scenario_dir.mkdir()
    (scenario_dir / "01_case.yaml").write_text("meta: {id: 01_case}\n", encoding="utf-8")
    model = "google/gemini-3-flash-preview"
    cassette = cassette_root / record_model.slug(model) / "01_case.yaml"
    cassette.parent.mkdir(parents=True)
    cassette.write_text("do-not-overwrite", encoding="utf-8")

    calls = []
    monkeypatch.setattr(record_model, "SCENARIO_DIR", scenario_dir)
    monkeypatch.setattr(record_model, "CASSETTE_ROOT", cassette_root)
    monkeypatch.setattr(record_model, "run", lambda command, env: calls.append(command) or 1)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record_model.py",
            "--model",
            model,
            "--max-cost-per-model-usd",
            "1",
            "--max-total-cost-usd",
            "2",
        ],
    )

    assert record_model.main() == 1
    assert len(calls) == 1
    assert "--vcr-mode=playback" in calls[0]
    assert cassette.read_text(encoding="utf-8") == "do-not-overwrite"


def test_pytest_scenario_option_filters_collection() -> None:
    import subprocess
    import sys

    root = Path(__file__).parents[2]
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/llm/test_scenarios.py",
            "--collect-only",
            "-q",
            "--scenario",
            "44_mix_revenue_key_kis",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    assert "1 test collected" in process.stdout
    assert "44_mix_revenue_key_kis" in process.stdout


def test_pytest_scenario_option_rejects_no_match() -> None:
    import subprocess
    import sys

    root = Path(__file__).parents[2]
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/llm/test_scenarios.py",
            "--collect-only",
            "-q",
            "--scenario",
            "definitely_missing_scenario",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode != 0
    assert "matched no scenarios" in process.stdout + process.stderr


def test_runner_rejects_markdown_fenced_json() -> None:
    from tests.llm.runner import LLMTestRunner

    with pytest.raises(ValueError, match="pure JSON"):
        LLMTestRunner(None).parse_decision(
            '```json\n{"status":"FINAL","stops":[],"reviews":[]}\n```'
        )


def test_cassette_rejects_missing_canonical_metadata(monkeypatch, tmp_path) -> None:
    _, _, recorder = record_valid_cassette(monkeypatch, tmp_path)
    source = recorder.config.cassette_path("s")
    payload = yaml.safe_load(source.read_text(encoding="utf-8"))
    payload["meta"].pop("cost")
    path = tmp_path / "invalid.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="missing=.*cost"):
        Cassette.load(path)


def test_record_rejects_provider_model_substitution(monkeypatch, tmp_path) -> None:
    set_config_env(monkeypatch, tmp_path, "record")
    scenario, path = scenario_file(tmp_path)
    substituted = replace(response(), returned_model="provider/other-model")
    with pytest.raises(RecordingRejectedError, match="does not match requested"):
        VCRRecorder(VCRConfig()).get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=spec(),
            api_call=lambda req: attempt(substituted, req),
            validate_response=validated,
        )


def test_policy_detects_unexpected_model_directory(tmp_path) -> None:
    from scripts.check_cassette_policy import unexpected_model_directories

    (tmp_path / "unexpected_model").mkdir()
    assert unexpected_model_directories(tmp_path) == {"unexpected_model"}


def test_benchmark_scenario_ids_require_filename_identity(tmp_path, monkeypatch) -> None:
    import scripts.benchmark_report as report

    root = tmp_path
    scenario_dir = root / "tests/llm/scenarios"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "filename.yaml").write_text("meta: {id: different}\n", encoding="utf-8")
    monkeypatch.setattr(report, "ROOT", root)
    with pytest.raises(ValueError, match="must equal filename stem"):
        report.scenario_ids_from_yaml()


def test_paid_entry_points_include_shell_gate_and_make_record_depends_on_test() -> None:
    root = Path(__file__).parents[2]
    makefile = (root / "Makefile").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/llm-benchmark.yml").read_text(encoding="utf-8")
    assert "record: test" in makefile
    assert 'bash -n "$$script"' in makefile
    assert 'bash -n "$script"' in workflow


@pytest.mark.parametrize(
    ("arguments", "message"),
    (
        ([], "LLM_MAX_COST_PER_MODEL_USD is required"),
        (["--max-cost-per-model-usd", "1"], "LLM_MAX_TOTAL_COST_USD is required"),
        (
            [
                "--max-cost-per-model-usd",
                "0",
                "--max-total-cost-usd",
                "1",
            ],
            "greater than zero",
        ),
        (
            [
                "--max-cost-per-model-usd",
                "1",
                "--max-total-cost-usd",
                "0",
            ],
            "greater than zero",
        ),
    ),
)
def test_record_model_requires_two_positive_limits_before_any_subprocess(
    monkeypatch, capsys, arguments: list[str], message: str
) -> None:
    import sys

    import scripts.record_model as record_model

    calls: list[list[str]] = []
    monkeypatch.setattr(record_model, "load_local_env", lambda: ())
    monkeypatch.setattr(record_model, "run", lambda command, env: calls.append(command) or 0)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MAX_COST_PER_MODEL_USD", raising=False)
    monkeypatch.delenv("LLM_MAX_TOTAL_COST_USD", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record_model.py",
            "--model",
            "google/gemini-3-flash-preview",
            *arguments,
        ],
    )
    with pytest.raises(SystemExit) as exc:
        record_model.main()
    assert exc.value.code == 2
    assert calls == []
    assert message in capsys.readouterr().err


def test_positive_limits_are_accepted_before_api_key_validation(monkeypatch, capsys) -> None:
    import sys

    import scripts.record_model as record_model

    calls: list[list[str]] = []
    monkeypatch.setattr(record_model, "load_local_env", lambda: ())
    monkeypatch.setattr(record_model, "run", lambda command, env: calls.append(command) or 0)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record_model.py",
            "--model",
            "google/gemini-3-flash-preview",
            "--max-cost-per-model-usd",
            "1",
            "--max-total-cost-usd",
            "2",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        record_model.main()
    assert exc.value.code == 2
    assert "OPENROUTER_API_KEY is required" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("value", [0, float("nan"), float("inf"), float("-inf"), -1])
def test_paid_limits_require_finite_positive_values(value: float) -> None:
    from scripts.record_model import _finite_positive

    with pytest.raises(ValueError, match="finite|greater than zero"):
        _finite_positive("limit", value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1])
def test_paid_cost_guards_reject_nonfinite_or_negative_values(value: float) -> None:
    from scripts.record_model import _finite_nonnegative

    with pytest.raises(ValueError, match="finite non-negative"):
        _finite_nonnegative("limit", value)


@pytest.mark.parametrize("raw", ["nan", "inf", "+inf", "-inf"])
def test_record_model_cli_rejects_nonfinite_limits(raw: str) -> None:
    import subprocess
    import sys

    root = Path(__file__).parents[2]
    process = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/record_model.py"),
            "--model",
            "google/gemini-3-flash-preview",
            f"--max-cost-per-model-usd={raw}",
            "--max-total-cost-usd=1",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": __import__("os").environ.get("PATH", "")},
    )
    assert process.returncode == 2
    assert "finite non-negative" in process.stderr


def test_record_model_rejects_nonfinite_session_timestamp(monkeypatch) -> None:
    import sys

    import scripts.record_model as record_model

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("LLM_RECORDING_STARTED_AT", "inf")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record_model.py",
            "--model",
            "google/gemini-3-flash-preview",
            "--max-cost-per-model-usd",
            "1",
            "--max-total-cost-usd",
            "2",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        record_model.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("kind", ["accepted", "rejected"])
def test_cost_accounting_rejects_nonfinite_metadata(tmp_path: Path, kind: str) -> None:
    from scripts.record_model import accepted_cost_since, rejected_cost_since

    if kind == "accepted":
        root = tmp_path / "cassettes"
        model_dir = root / "model"
        model_dir.mkdir(parents=True)
        path = model_dir / "case.yaml"
        path.write_text("meta:\n  cost: .inf\n", encoding="utf-8")
        with pytest.raises(ValueError, match="invalid paid-cost metadata"):
            accepted_cost_since(root, since=0)
    else:
        root = tmp_path / "rejected"
        root.mkdir()
        path = root / "case.json"
        path.write_text('{"metadata":{"cost":Infinity}}', encoding="utf-8")
        with pytest.raises(ValueError, match="invalid paid-cost metadata"):
            rejected_cost_since(root, since=0)


def test_local_env_loads_only_allowlisted_missing_values_without_shell_execution(
    tmp_path: Path,
) -> None:
    from scripts.local_env import load_local_env

    marker = tmp_path / "should-not-exist"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "OPENROUTER_API_KEY=$(touch " + str(marker) + ")\n"
        "LLM_MAX_TOTAL_COST_USD=5\n"
        "UNRELATED_SECRET=ignored\n",
        encoding="utf-8",
    )
    environ = {"LLM_MAX_TOTAL_COST_USD": "7"}
    loaded = load_local_env(env_path, environ=environ)
    assert loaded == ("OPENROUTER_API_KEY",)
    assert environ["OPENROUTER_API_KEY"].startswith("$(touch ")
    assert environ["LLM_MAX_TOTAL_COST_USD"] == "7"
    assert "UNRELATED_SECRET" not in environ
    assert not marker.exists()


def test_local_env_effective_value_preserves_process_precedence_and_never_prints_key(
    tmp_path: Path, capsys
) -> None:
    from scripts.local_env import effective_local_value

    env_path = tmp_path / ".env"
    configured_root = tmp_path / "rejected records with spaces"
    env_path.write_text(
        f'VCR_REJECTED_ROOT="{configured_root}"\n'
        "OPENROUTER_API_KEY=secret-that-must-not-be-printed\n",
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    assert effective_local_value(
        "VCR_REJECTED_ROOT",
        default="/tmp/default",
        path=env_path,
        environ={},
    ) == str(configured_root)
    assert (
        effective_local_value(
            "VCR_REJECTED_ROOT",
            default="/tmp/default",
            path=env_path,
            environ={"VCR_REJECTED_ROOT": "/already/set"},
        )
        == "/already/set"
    )
    with pytest.raises(ValueError, match="not an allowed printable"):
        effective_local_value(
            "OPENROUTER_API_KEY",
            default="",
            path=env_path,
            environ={},
        )
    captured = capsys.readouterr()
    assert "secret-that-must-not-be-printed" not in captured.out + captured.err


def test_local_env_cli_returns_only_requested_nonsecret_value(tmp_path: Path) -> None:
    import subprocess
    import sys

    root = Path(__file__).parents[2]
    env_path = tmp_path / ".env"
    configured_root = tmp_path / "directory with spaces"
    env_path.write_text(
        f'VCR_REJECTED_ROOT="{configured_root}"\nOPENROUTER_API_KEY=never-print-this-value\n',
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    process = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/local_env.py"),
            "--get",
            "VCR_REJECTED_ROOT",
            "--default",
            "/tmp/default",
            "--env-file",
            str(env_path),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": __import__("os").environ.get("PATH", "")},
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout == str(configured_root)
    assert "never-print-this-value" not in process.stdout + process.stderr


def test_record_all_models_resolves_rejected_root_without_sourcing_env() -> None:
    root = Path(__file__).parents[2]
    shell = (root / "scripts/record_all_models.sh").read_text(encoding="utf-8")
    assert "python scripts/local_env.py" in shell
    assert "--get VCR_REJECTED_ROOT" in shell
    assert "source .env" not in shell
    assert "eval " not in shell


def test_local_env_rejects_malformed_data(tmp_path: Path) -> None:
    from scripts.local_env import load_local_env

    path = tmp_path / ".env"
    path.write_text("not an assignment\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected KEY=VALUE"):
        load_local_env(path, environ={})


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        (lambda payload: payload.pop("generated_at"), "missing=.*generated_at"),
        (lambda payload: payload.__setitem__("generated_at", "not-a-date"), "ISO-8601"),
        (
            lambda payload: payload["entries"]["s"].__setitem__("spec_hash", "bad"),
            "64 lowercase",
        ),
        (
            lambda payload: payload["entries"]["s"].__setitem__("cost", float("nan")),
            "finite non-negative",
        ),
        (
            lambda payload: payload["entries"]["s"].__setitem__("file", "other.yaml"),
            "file stem",
        ),
        (
            lambda payload: payload["entries"]["s"].__setitem__("unexpected", True),
            "fields mismatch",
        ),
    ),
)
def test_manifest_loader_rejects_invalid_schema(
    monkeypatch, tmp_path: Path, mutation, message: str
) -> None:
    _, _, recorder = record_valid_cassette(monkeypatch, tmp_path)
    path = recorder.config.manifest_path
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutation(payload)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        CassetteManifest.load(path, recorder.config.model)


def test_policy_detects_unexpected_root_file(tmp_path: Path) -> None:
    from scripts.check_cassette_policy import unexpected_root_entries

    (tmp_path / "unexpected.yaml").write_text("x", encoding="utf-8")
    assert unexpected_root_entries(tmp_path) == {"unexpected.yaml"}


def test_paid_workflow_reports_only_selected_model_and_checks_finite_limits() -> None:
    root = Path(__file__).parents[2]
    workflow = (root / ".github/workflows/llm-benchmark.yml").read_text(encoding="utf-8")
    assert 'python scripts/benchmark_report.py --model "$BENCHMARK_MODEL"' in workflow
    assert "math.isfinite(value)" in workflow


def _post(*args, **kwargs):
    return requests.post(*args, **kwargs)
