"""Provider response admission regressions (Issue #13).

These tests drive the *real* ``LLMClient.call`` parser across a fake
``requests.post`` boundary and then through ``VCRRecorder`` so the raw HTTP
contract, rejection diagnostics, and cost preservation are exercised rather
than a hand-built ``LLMResponse``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests

from tests.llm.client import LLMClient, ProviderResponseError, TransportAttempt
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.recorder import RecordingRejectedError, VCRRecorder

MODEL = "google/gemini-3-flash-preview"


def _post(*args, **kwargs):
    return requests.post(*args, **kwargs)


ENGINE_HASH = "a" * 64
VALID_CONTENT = json.dumps(
    {"calculation_meta": {"engine_source_hash": ENGINE_HASH}, "decision": {"status": "ok"}}
)


class _FakeResponse:
    def __init__(
        self,
        payload: Any,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        json_error: Exception | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {"x-request-id": "req-admission"}
        self._json_error = json_error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"HTTP {self.status_code}",
                response=self,  # type: ignore[arg-type]
            )

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._payload


def _payload(
    *,
    content: Any = VALID_CONTENT,
    refusal: Any = None,
    model: str = MODEL,
    finish_reason: str = "stop",
    cost: Any = 0.05,
    message: Any = None,
) -> dict[str, Any]:
    if message is None:
        message = {"content": content, "refusal": refusal}
    return {
        "id": "req-admission",
        "model": model,
        "choices": [
            {
                "finish_reason": finish_reason,
                "native_finish_reason": "STOP",
                "message": message,
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "cost": cost,
        },
    }


def _install(monkeypatch: pytest.MonkeyPatch, response: _FakeResponse) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setattr("tests.llm.client.requests.post", lambda *a, **k: response)


def _request() -> LLMRequestSpec:
    return LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt="user",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )


def _scenario(tmp_path: Path, scenario_id: str) -> tuple[dict[str, Any], Path]:
    scenario = {"meta": {"id": scenario_id, "name": scenario_id}, "input": {}}
    path = tmp_path / f"{scenario_id}.yaml"
    path.write_text(
        f"meta:\n  id: {scenario_id}\n  name: {scenario_id}\ninput: {{}}\n", encoding="utf-8"
    )
    return scenario, path


def _recorder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> VCRRecorder:
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))
    return VCRRecorder(VCRConfig())


def _client(monkeypatch: pytest.MonkeyPatch) -> LLMClient:
    return LLMClient(synthetic_transport=True, transport=_post)


def test_nonempty_refusal_with_valid_content_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, _FakeResponse(_payload(refusal="I cannot help with that")))
    client = _client(monkeypatch)
    recorder = _recorder(monkeypatch, tmp_path)
    scenario, path = _scenario(tmp_path, "refusal-valid")

    with pytest.raises(ProviderResponseError, match="explicit refusal"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )

    assert not (recorder.config.model_directory / "refusal-valid.yaml").exists()
    # F06: billed refusals leave sanitized rejected evidence — redacted body,
    # digest-only reason, never the raw refusal text.
    rejected = list((recorder.config.rejected_root / recorder.config.model_slug).glob("*.json"))
    assert len(rejected) == 1
    payload = json.loads(rejected[0].read_text(encoding="utf-8"))
    assert "refusal_sha256" in payload["reason"]
    assert payload["response"] == "[REDACTED:provider_refusal]"
    assert "I cannot help with that" not in json.dumps(payload)


@pytest.mark.parametrize("refusal", [None, ""])
def test_null_or_empty_refusal_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refusal: object
) -> None:
    _install(monkeypatch, _FakeResponse(_payload(refusal=refusal)))
    client = _client(monkeypatch)
    recorder = _recorder(monkeypatch, tmp_path)
    scenario, path = _scenario(tmp_path, f"refusal-absent-{refusal!r}".replace("'", ""))

    def api_call(req: LLMRequestSpec) -> TransportAttempt:
        payload = req.api_payload()
        return TransportAttempt(response=client.call(payload), payload=payload)

    response, parsed = recorder.get_or_record(
        scenario=scenario,
        scenario_path=path,
        request=_request(),
        api_call=api_call,
        validate_response=json.loads,
    )
    assert response.provider_error is None
    assert parsed["decision"]["status"] == "ok"


@pytest.mark.parametrize("refusal", [{"nested": "refusal"}, 5, ["a"]])
def test_malformed_refusal_shape_is_a_controlled_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refusal: object
) -> None:
    _install(monkeypatch, _FakeResponse(_payload(refusal=refusal)))
    client = _client(monkeypatch)
    recorder = _recorder(monkeypatch, tmp_path)
    scenario, path = _scenario(tmp_path, "refusal-malformed")

    with pytest.raises(ProviderResponseError, match="explicit refusal"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )
    assert not (recorder.config.model_directory / "refusal-malformed.yaml").exists()


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"id": "x", "model": MODEL, "usage": {"cost": 0.05}}, "no choices"),
        ({"id": "x", "model": MODEL, "choices": [], "usage": {"cost": 0.05}}, "no choices"),
        (
            {"id": "x", "model": MODEL, "choices": {"0": {}}, "usage": {"cost": 0.05}},
            "no choices",
        ),
        (
            {
                "id": "x",
                "model": MODEL,
                "choices": ["not-an-object"],
                "usage": {"cost": 0.05},
            },
            "choice is not an object",
        ),
        (
            {
                "id": "x",
                "model": MODEL,
                "choices": [{"finish_reason": "stop", "message": "nope"}],
                "usage": {"cost": 0.05},
            },
            "message is not an object",
        ),
    ],
)
def test_structurally_malformed_payloads_raise_controlled_errors(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], match: str
) -> None:
    _install(monkeypatch, _FakeResponse(payload))
    client = _client(monkeypatch)
    with pytest.raises(ProviderResponseError, match=match):
        client.call({"model": MODEL})


def test_non_string_content_is_rejected_not_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, _FakeResponse(_payload(content=None)))
    client = _client(monkeypatch)
    recorder = _recorder(monkeypatch, tmp_path)
    scenario, path = _scenario(tmp_path, "content-null")

    with pytest.raises(RecordingRejectedError, match="content is empty"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )
    assert not (recorder.config.model_directory / "content-null.yaml").exists()


def test_finish_reason_length_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, _FakeResponse(_payload(finish_reason="length")))
    client = _client(monkeypatch)
    recorder = _recorder(monkeypatch, tmp_path)
    scenario, path = _scenario(tmp_path, "finish-length")

    with pytest.raises(RecordingRejectedError, match="finish_reason"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )
    assert not (recorder.config.model_directory / "finish-length.yaml").exists()
