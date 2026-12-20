"""Independent-review R7 findings: F01 cost publication, F02 outcome summary, F03 attribution."""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMClient, PaidCostLimitError, ProviderResponseError
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.runner import LLMTestRunner
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.recorder import VCRRecorder

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemini-3-flash-preview"
SCENARIO_ID = "01_basic_linear"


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


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str) -> AttemptLedger:
    ledger = AttemptLedger.new_scope(
        scope, per_model_limit=10, total_limit=10, root=tmp_path / "ledger"
    )
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(tmp_path / "ledger"))
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", scope)
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "10")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "10")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))
    return ledger


def test_f01_unknown_cost_never_publishes_cassette(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = _env(monkeypatch, tmp_path, "r7-f01")
    calls = {"n": 0}

    def transport(*args, **kwargs):
        calls["n"] += 1
        return _Response(
            {
                "id": "req-precision",
                "model": MODEL,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"status":"FINAL"}', "refusal": None},
                    }
                ],
                "usage": {
                    "cost": 0.0000000000001,  # 13 decimal places: ledger classifies UNKNOWN
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    client = LLMClient(synthetic_transport=True, enforce_cost_limits=True, transport=transport)
    recorder = VCRRecorder(VCRConfig())
    scenario = {"meta": {"id": "f01", "name": "f01"}, "input": {}}
    scenario_path = tmp_path / "f01.yaml"
    scenario_path.write_text("meta:\n  id: f01\n  name: f01\ninput: {}\n", encoding="utf-8")

    with pytest.raises(ProviderResponseError, match="cost is not admissible"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=scenario_path,
            request=_request(),
            api_call=lambda req: client.call(req.api_payload()),
            validate_response=json.loads,
        )

    assert calls["n"] == 1
    assert list((tmp_path / "cassettes").rglob("*.yaml")) == []
    assert list((tmp_path / "cassettes").rglob("_manifest.yaml")) == []
    states = ledger._state(ledger._records())
    assert len(states) == 1
    state = next(iter(states.values()))
    assert state["cost_state"] == "UNKNOWN"
    assert state["unresolved"] is True
    assert state["outcome"] == "REJECTED"
    assert ledger.summary("r7-f01", tmp_path / "ledger")["unresolved"] == 1

    # Subsequent paid attempt in the scope is blocked with no transport call.
    with pytest.raises(PaidCostLimitError):
        client.call({"model": MODEL})
    assert calls["n"] == 1


def test_f02_summary_reports_incomplete_outcomes(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "r7-f02", per_model_limit=10, total_limit=10, root=tmp_path / "ledger"
    )
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, "KNOWN_NONZERO", "0.3")
    summary = AttemptLedger.summary("r7-f02", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["known_total"] == "0.3"
    assert summary["unresolved"] == 0
    assert summary["incomplete_outcomes"] == 1
    ledger.settle_terminal(attempt, "REJECTED")
    assert AttemptLedger.summary("r7-f02", tmp_path / "ledger")["incomplete_outcomes"] == 0


def test_f03_runner_propagates_scenario_to_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = _env(monkeypatch, tmp_path, "r7-f03")
    scenario_file = tmp_path / f"{SCENARIO_ID}.yaml"
    shutil.copyfile(ROOT / "tests/llm/scenarios" / f"{SCENARIO_ID}.yaml", scenario_file)
    recorded = yaml.safe_load(
        (
            ROOT / "tests/llm/vcr/cassettes/google_gemini_3_flash_preview" / f"{SCENARIO_ID}.yaml"
        ).read_text(encoding="utf-8")
    )
    content = recorded["response"]

    def transport(*args, **kwargs):
        return _Response(
            {
                "id": "req-runner",
                "model": MODEL,
                "choices": [
                    {"finish_reason": "stop", "message": {"content": content, "refusal": None}}
                ],
                "usage": {
                    "cost": 0.1,
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    client = LLMClient(synthetic_transport=True, enforce_cost_limits=True, transport=transport)
    runner = LLMTestRunner(client=client, algorithm_path=ROOT / "ipbox_algorytm.md")
    monkeypatch.setattr("tests.llm.runner.RESPONSE_ROOT", tmp_path / "responses")
    result = runner.run_scenario(scenario_file)
    assert result["scenario_id"] == SCENARIO_ID
    admits = [r for r in ledger._records() if r["kind"] == "admit"]
    assert len(admits) == 1
    assert admits[0]["scenario"] == SCENARIO_ID
    assert ledger.totals()["total"] == Decimal("0.1")
