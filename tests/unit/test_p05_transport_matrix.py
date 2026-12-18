"""P05: transport admission matrix (no real provider calls)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMClient, ProviderResponseError


class _Response:
    def __init__(self, status_code: int, payload: dict, headers: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


def _ok_payload(content: str = '{"status":"FINAL","stops":[],"reviews":[]}') -> dict:
    return {
        "id": "fake",
        "model": "m",
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"cost": 0.1, "prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _ledger_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str = "p05"
) -> AttemptLedger:
    ledger = AttemptLedger.new_scope(scope, per_model_limit=1, total_limit=1, root=tmp_path / "l")
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(tmp_path / "l"))
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", scope)
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    return ledger


def test_real_client_without_ledger_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic")
    monkeypatch.delenv("LLM_BUDGET_SCOPE_ID", raising=False)
    monkeypatch.delenv("LLM_MAX_COST_PER_MODEL_USD", raising=False)
    monkeypatch.delenv("LLM_MAX_TOTAL_COST_USD", raising=False)
    with pytest.raises(ValueError, match="durable attempt ledger"):
        LLMClient()


def test_synthetic_without_transport_is_rejected() -> None:
    with pytest.raises(ValueError, match="explicit fake transport"):
        LLMClient(synthetic_transport=True, require_api_key=False)


def test_accidental_live_transport_is_rejected() -> None:
    import requests

    with pytest.raises(ValueError, match="must not be requests.post"):
        LLMClient(synthetic_transport=True, transport=requests.post, require_api_key=False)


def test_redirect_is_not_admitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ledger = _ledger_env(monkeypatch, tmp_path)
    captured: list[dict] = []

    def transport(*args, **kwargs):
        captured.append(kwargs)
        return _Response(302, _ok_payload())

    client = LLMClient(
        synthetic_transport=True,
        enforce_cost_limits=True,
        transport=transport,
    )
    with pytest.raises(ProviderResponseError, match="redirect"):
        client.call({"model": "m"})
    assert captured and captured[0].get("allow_redirects") is False
    states = ledger._state(ledger._records())
    assert len(states) == 1
    state = next(iter(states.values()))
    assert state["cost"] == Decimal("0.1")
    assert state["outcome"] == "REJECTED"


def test_retry_and_scenario_attribution_across_real_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import requests

    ledger = _ledger_env(monkeypatch, tmp_path, scope="p05-attribution")
    captured: list[dict] = []
    calls = {"n": 0}

    class _Limited(_Response):
        def raise_for_status(self) -> None:
            raise requests.HTTPError("HTTP 429", response=self)

    def transport(*args, **kwargs):
        captured.append(kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            return _Limited(429, _ok_payload(), {"Retry-After": "0"})
        return _Response(200, _ok_payload())

    client = LLMClient(synthetic_transport=True, enforce_cost_limits=True, transport=transport)
    client.scenario_id = "scenario-x"
    first = client.call_with_retry({"model": "m"}, retries=2, delay=0)
    second = client.call({"model": "m"})
    assert first.cost == pytest.approx(0.1)
    assert second.cost == pytest.approx(0.1)
    assert all(kwargs.get("allow_redirects") is False for kwargs in captured)
    records = [r for r in ledger._records() if r["kind"] == "admit"]
    assert [r["scenario"] for r in records] == ["scenario-x", "scenario-x", "scenario-x"]
    assert [r["retry"] for r in records] == [0, 1, 0]
    assert len({r["attempt_id"] for r in records}) == 3
    assert ledger.totals()["total"] == Decimal("0.3")
    assert ledger.totals()["unresolved"] == 0


