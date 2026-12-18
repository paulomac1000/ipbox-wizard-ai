"""F06: billed refusals keep known cost and leave sanitized rejected evidence."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMClient, ProviderResponseError
from tests.llm.vcr.recorder import VCRRecorder


class _Response:
    def __init__(self, payload: dict) -> None:
        self.status_code = 200
        self.headers = {}
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


def _ledger_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AttemptLedger:
    ledger = AttemptLedger.new_scope("f06", per_model_limit=1, total_limit=1, root=tmp_path / "l")
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(tmp_path / "l"))
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", "f06")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    return ledger


def test_billed_refusal_keeps_cost_and_writes_sanitized_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = _ledger_env(monkeypatch, tmp_path)
    raw_refusal = "I cannot assist with confidential taxpayer documents"

    calls = {"n": 0}

    def transport(*args, **kwargs):
        calls["n"] += 1
        return _Response(
            {
                "id": "x",
                "model": "m",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"status":"FINAL"}', "refusal": raw_refusal},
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
    client.scenario_id = "refusal-scenario"
    with pytest.raises(ProviderResponseError, match="refusal_sha256"):
        client.call({"model": "m"})

    # Exactly one physical attempt, no semantic retry.
    assert calls["n"] == 1
    assert all(record["kind"] != "retry" for record in ledger._records())
    # Known cost stays durable; terminal outcome is REJECTED; nothing unresolved.
    states = ledger._state(ledger._records())
    assert len(states) == 1
    state = next(iter(states.values()))
    assert state["cost"] == Decimal("0.2")
    assert state["outcome"] == "REJECTED"
    assert state["unresolved"] is False

    # The record path must leave sanitized rejected evidence: no raw text.
    recorder = object.__new__(VCRRecorder)
    recorder.config = SimpleNamespace(
        rejected_root=tmp_path / "rejected", model_slug="m", model="m"
    )
    recorder.manifest = SimpleNamespace(entries={})
    request = SimpleNamespace(
        model="m", request_hash=lambda: "h", api_payload=lambda: {"model": "m"}
    )

    def api_call(_request):
        return client.call({"model": "m"})

    with pytest.raises(ProviderResponseError, match="refusal_sha256"):
        recorder._record(
            path=tmp_path / "cassette.yaml",
            scenario={"meta": {"id": "refusal-scenario"}},
            scenario_path=tmp_path / "refusal-scenario.yaml",
            request=request,
            api_call=api_call,
            validate_response=lambda content: {},
        )

    rejected_files = list((tmp_path / "rejected").rglob("*.json"))
    assert len(rejected_files) == 1
    payload = json.loads(rejected_files[0].read_text(encoding="utf-8"))
    assert "refusal_sha256" in payload["reason"]
    assert raw_refusal not in json.dumps(payload)
    assert len(list((tmp_path / "rejected").rglob("*.json"))) == 1
    assert payload["response"] == "[REDACTED:provider_refusal]"
    # No accepted cassette exists for a refused response.
    assert not (tmp_path / "cassette.yaml").exists()
