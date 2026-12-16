"""Durable paid-attempt ledger regressions (Issue #13).

Covers cost-state classification, exactly-once accounting, unknown-cost
fail-closed blocking, reconciliation, persistence failure, corrupt state,
foreign-scope isolation, retry accounting, and cross-process durable accounting.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

from tests.llm.attempt_ledger import (
    COST_KNOWN_NONZERO,
    COST_UNKNOWN,
    COST_ZERO,
    AttemptLedger,
    BudgetBlockedError,
    LedgerConflictError,
    LedgerPersistenceError,
    UnknownCostBlockedError,
    classify_cost,
)

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemini-3-flash-preview"


def _ledger(tmp_path: Path, scope: str = "test-scope") -> AttemptLedger:
    return AttemptLedger(scope, root=tmp_path / "ledger")


@pytest.mark.parametrize(
    ("value", "state", "amount"),
    [
        (0, COST_ZERO, 0.0),
        (0.0, COST_ZERO, 0.0),
        (0.25, COST_KNOWN_NONZERO, 0.25),
        (7, COST_KNOWN_NONZERO, 7.0),
        (None, COST_UNKNOWN, 0.0),
        (True, COST_UNKNOWN, 0.0),
        (False, COST_UNKNOWN, 0.0),
        ("0.5", COST_UNKNOWN, 0.0),
        (-1, COST_UNKNOWN, 0.0),
        (float("nan"), COST_UNKNOWN, 0.0),
        (float("inf"), COST_UNKNOWN, 0.0),
        ({"cost": 1}, COST_UNKNOWN, 0.0),
    ],
)
def test_classify_cost_rejects_invalid_wire_types(value: object, state: str, amount: float) -> None:
    assert classify_cost(value) == (state, amount)


def test_admission_allows_then_blocks_at_exact_boundary(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    attempt = ledger.admit(MODEL, per_model_limit=0.10, total_limit=1.0, request_hash="h1")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, 0.10)
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(BudgetBlockedError, match="paid cost limit reached"):
        ledger.admit(MODEL, per_model_limit=0.10, total_limit=1.0, request_hash="h2")


def test_total_limit_blocks_across_models(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    first = ledger.admit(MODEL, per_model_limit=1.0, total_limit=0.30, request_hash="a")
    ledger.settle_cost(first, COST_KNOWN_NONZERO, 0.30)
    with pytest.raises(BudgetBlockedError, match="total paid cost limit"):
        ledger.admit("other/model", per_model_limit=1.0, total_limit=0.30, request_hash="b")


def test_identical_settlement_is_idempotent(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    attempt = ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, 0.2)
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, 0.2)
    ledger.settle_terminal(attempt, "REJECTED")
    ledger.settle_terminal(attempt, "REJECTED")
    assert ledger.totals()["total"] == pytest.approx(0.2)
    assert ledger.totals()["attempts"] == 1


def test_conflicting_cost_is_rejected_and_becomes_unresolved(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    attempt = ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, 0.2)
    with pytest.raises(LedgerConflictError):
        ledger.settle_cost(attempt, COST_KNOWN_NONZERO, 0.9)
    assert ledger.totals()["unresolved"] == 1
    with pytest.raises(UnknownCostBlockedError):
        ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h2")


def test_unknown_cost_blocks_until_reconciled(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    attempt = ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0.0)
    ledger.mark_unresolved(attempt, "invalid JSON")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(UnknownCostBlockedError):
        ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h2")
    ledger.reconcile(attempt, cost_state=COST_KNOWN_NONZERO, cost=0.3, authority_ref="ticket:1")
    assert ledger.totals()["unresolved"] == 0
    assert ledger.totals()["total"] == pytest.approx(0.3)
    ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h3")


def test_restart_with_same_scope_sees_prior_cost(tmp_path: Path) -> None:
    first = _ledger(tmp_path)
    attempt = first.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")
    first.settle_cost(attempt, COST_KNOWN_NONZERO, 0.4)
    second = _ledger(tmp_path)
    assert second.totals()["total"] == pytest.approx(0.4)
    with pytest.raises(BudgetBlockedError):
        second.admit(MODEL, per_model_limit=0.4, total_limit=1.0, request_hash="h2")


def test_foreign_scope_is_isolated(tmp_path: Path) -> None:
    a = _ledger(tmp_path, "scope-a")
    attempt = a.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")
    a.settle_cost(attempt, COST_KNOWN_NONZERO, 0.9)
    b = _ledger(tmp_path, "scope-b")
    assert b.totals()["total"] == 0.0
    b.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")


def test_persistence_failure_fails_closed(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    ledger = AttemptLedger("scope", root=blocker)
    with pytest.raises(LedgerPersistenceError):
        ledger.admit(MODEL, per_model_limit=1.0, total_limit=1.0, request_hash="h")


def test_corrupt_ledger_fails_closed(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger._ensure_dir()
    ledger.ledger_path.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(LedgerPersistenceError, match="corrupt ledger"):
        ledger.snapshot()


def test_retry_attempts_are_counted_separately(tmp_path: Path) -> None:
    from tests.llm.client import LLMClient

    ledger = _ledger(tmp_path, "retry-scope")
    client = LLMClient(require_api_key=False)
    client.api_key = "test-key"
    client.ledger = ledger
    from tests.llm.client import PaidCostGuard

    client.cost_guard = PaidCostGuard(1.0, 1.0)

    class _Resp:
        headers: ClassVar[dict[str, str]] = {}
        status_code = 503

        def raise_for_status(self) -> None:
            import requests

            raise requests.HTTPError("HTTP 503", response=self)

        def json(self) -> dict:
            return {"usage": {"cost": 0.1}, "id": "x", "model": MODEL}

    responses = [_Resp(), _Resp()]

    def post(*args: object, **kwargs: object) -> _Resp:
        return responses.pop(0)

    import tests.llm.client as client_module

    original = client_module.requests.post
    original_sleep = client_module.time.sleep
    client_module.requests.post = post
    client_module.time.sleep = lambda _s: None
    try:
        with pytest.raises(Exception):  # noqa: B017 - retries exhausted
            client.call_with_retry({"model": MODEL}, retries=1, delay=0)
    finally:
        client_module.requests.post = original
        client_module.time.sleep = original_sleep

    totals = ledger.totals()
    assert totals["attempts"] == 2
    assert totals["total"] == pytest.approx(0.2)


_CHILD = r"""
import json, os, sys
sys.path.insert(0, os.getcwd())
import requests
import tests.llm.client as client_module
from tests.llm.client import LLMClient

MODEL = "google/gemini-3-flash-preview"
MODE = os.environ["SCEN_MODE"]
COST = float(os.environ.get("SCEN_COST", "0.1"))
calls = {"n": 0}

class Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}
    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("HTTP %d" % self.status_code, response=self)
    def json(self):
        if self._payload is None:
            raise ValueError("malformed json")
        return self._payload

def payload(cost):
    return {"id": "x", "model": MODEL,
            "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            "usage": {"cost": cost}}

def post(*a, **k):
    calls["n"] += 1
    if MODE == "billed_error":
        return Resp(payload(COST), status=500)
    if MODE == "unknown_cost":
        return Resp(None, status=500)
    if MODE == "ok":
        return Resp(payload(COST), status=200)
    raise AssertionError("bad mode")

client_module.requests.post = post
client = LLMClient(require_api_key=False, enforce_cost_limits=True)
outcome = "no_raise"
try:
    client.call({"model": MODEL})
except Exception as exc:
    outcome = type(exc).__name__ + ":" + str(exc)[:60]
print(json.dumps({"outcome": outcome, "post_calls": calls["n"]}))
"""


def _run_child(
    tmp_path: Path,
    *,
    mode: str,
    cost: float,
    scope: str = "cp-scope",
    per_model: float = 1.0,
    total: float = 0.5,
) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "SCEN_MODE": mode,
            "SCEN_COST": str(cost),
            "OPENROUTER_API_KEY": "test-key",
            "LLM_PROVIDER": "openrouter",
            "LLM_BUDGET_SCOPE_ID": scope,
            "LLM_ATTEMPT_LEDGER_ROOT": str(tmp_path / "ledger"),
            "LLM_MAX_COST_PER_MODEL_USD": str(per_model),
            "LLM_MAX_TOTAL_COST_USD": str(total),
            "PYTHONPATH": str(ROOT),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_cross_process_billed_failure_blocks_next_process(tmp_path: Path) -> None:
    first = _run_child(tmp_path, mode="billed_error", cost=0.6, total=0.5)
    assert first["outcome"].startswith("HTTPError"), first
    assert first["post_calls"] == 1

    second = _run_child(tmp_path, mode="ok", cost=0.1, total=0.5)
    assert second["post_calls"] == 0, second
    assert second["outcome"].startswith("BudgetBlockedError") or second["outcome"].startswith(
        "PaidCostLimitError"
    ), second


def test_cross_process_unknown_cost_blocks_next_process(tmp_path: Path) -> None:
    first = _run_child(tmp_path, mode="unknown_cost", cost=0.0, total=0.5)
    assert first["post_calls"] == 1
    second = _run_child(tmp_path, mode="ok", cost=0.1, total=0.5)
    assert second["post_calls"] == 0, second
    assert second["outcome"].startswith("UnknownCostBlockedError") or second["outcome"].startswith(
        "PaidCostLimitError"
    ), second


def test_cross_process_remaining_budget_still_admits(tmp_path: Path) -> None:
    first = _run_child(tmp_path, mode="billed_error", cost=0.1, total=0.5)
    assert first["post_calls"] == 1
    second = _run_child(tmp_path, mode="ok", cost=0.1, total=0.5)
    assert second["post_calls"] == 1, second
    assert second["outcome"] == "no_raise", second
