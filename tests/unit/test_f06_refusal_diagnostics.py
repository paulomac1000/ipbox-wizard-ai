"""F06: a single record operation proves billed refusal accounting and evidence."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMClient, ProviderResponseError
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.recorder import VCRRecorder

MODEL = "google/gemini-3-flash-preview"
RAW_REFUSAL = "I cannot assist with confidential taxpayer documents"


class _Response:
    def __init__(self, payload: dict) -> None:
        self.status_code = 200
        self.headers = {}
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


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


def test_single_record_operation_refusal_accounting_and_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = AttemptLedger.new_scope(
        "f06", per_model_limit=1, total_limit=1, root=tmp_path / "ledger"
    )
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(tmp_path / "ledger"))
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", "f06")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))

    calls = {"n": 0}

    def transport(*args, **kwargs):
        calls["n"] += 1
        return _Response(
            {
                "id": "req-refusal",
                "model": MODEL,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"status":"FINAL"}', "refusal": RAW_REFUSAL},
                    }
                ],
                "usage": {
                    "cost": 0.2,
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    client = LLMClient(synthetic_transport=True, enforce_cost_limits=True, transport=transport)
    recorder = VCRRecorder(VCRConfig())
    scenario = {"meta": {"id": "refusal-scenario", "name": "refusal-scenario"}, "input": {}}
    scenario_path = tmp_path / "refusal-scenario.yaml"
    scenario_path.write_text(
        "meta:\n  id: refusal-scenario\n  name: refusal-scenario\ninput: {}\n", encoding="utf-8"
    )

    with pytest.raises(ProviderResponseError, match="refusal_sha256"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=scenario_path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )

    # One physical attempt, one persisted attempt, no semantic retry.
    assert calls["n"] == 1
    records = ledger._records()
    admits = [r for r in records if r["kind"] == "admit"]
    assert len(admits) == 1
    assert admits[0]["retry"] == 0
    states = ledger._state(records)
    assert len(states) == 1
    state = next(iter(states.values()))
    assert state["cost"] == Decimal("0.2")
    assert state["outcome"] == "REJECTED"
    assert state["unresolved"] is False
    assert ledger.totals()["total"] == Decimal("0.2")

    # Exactly one sanitized rejected record; no accepted cassette; no raw text.
    rejected = list((tmp_path / "rejected").rglob("*.json"))
    assert len(rejected) == 1
    payload = json.loads(rejected[0].read_text(encoding="utf-8"))
    assert "refusal_sha256" in payload["reason"]
    assert payload["response"] == "[REDACTED:provider_refusal]"
    assert RAW_REFUSAL not in json.dumps(payload)
    assert list((tmp_path / "cassettes").rglob("*.yaml")) == []


def test_non_refusal_provider_error_is_not_labelled_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = AttemptLedger.new_scope(
        "f06-err", per_model_limit=1, total_limit=1, root=tmp_path / "ledger"
    )
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(tmp_path / "ledger"))
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", "f06-err")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))

    def transport(*args, **kwargs):
        return _Response(
            {
                "id": "req-noc",
                "model": MODEL,
                "choices": [],
                "usage": {
                    "cost": 0.1,
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    client = LLMClient(synthetic_transport=True, enforce_cost_limits=True, transport=transport)
    recorder = VCRRecorder(VCRConfig())
    scenario = {"meta": {"id": "no-choices", "name": "no-choices"}, "input": {}}
    scenario_path = tmp_path / "no-choices.yaml"
    scenario_path.write_text(
        "meta:\n  id: no-choices\n  name: no-choices\ninput: {}\n", encoding="utf-8"
    )
    with pytest.raises(ProviderResponseError, match="no choices"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=scenario_path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )
    rejected = list((tmp_path / "rejected").rglob("*.json"))
    assert len(rejected) == 1
    payload = json.loads(rejected[0].read_text(encoding="utf-8"))
    assert payload["response"] == "[REDACTED:provider_error]"
    assert "refusal_sha256" not in payload["reason"]
