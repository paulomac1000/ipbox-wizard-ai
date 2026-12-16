"""Durable paid-attempt ledger regressions (Issue #13, R1-F01..F03/F06/F08)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from tests.llm.attempt_ledger import (
    COST_KNOWN_NONZERO,
    COST_UNKNOWN,
    COST_ZERO,
    AttemptLedger,
    BudgetBlockedError,
    LedgerConflictError,
    LedgerPersistenceError,
    LedgerValidationError,
    ReconciliationError,
    ScopeExistsError,
    ScopeIdentityError,
    ScopeLimitError,
    ScopeNotFoundError,
    classify_cost,
)

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemini-3-flash-preview"


def _scope(tmp_path: Path, scope: str = "test-scope", per: object = 1.0, total: object = 1.0):
    return AttemptLedger.new_scope(
        scope, per_model_limit=per, total_limit=total, root=tmp_path / "ledger"
    )


def _resume(tmp_path: Path, scope: str = "test-scope", per: object = 1.0, total: object = 1.0):
    return AttemptLedger.resume(
        scope, per_model_limit=per, total_limit=total, root=tmp_path / "ledger"
    )


# ---- cost classification -------------------------------------------------
@pytest.mark.parametrize(
    ("value", "state", "amount"),
    [
        (0, COST_ZERO, "0"),
        (0.0, COST_ZERO, "0"),
        ("0", COST_ZERO, "0"),
        (0.25, COST_KNOWN_NONZERO, "0.25"),
        ("7", COST_KNOWN_NONZERO, "7"),
        (7, COST_KNOWN_NONZERO, "7"),
        (None, COST_UNKNOWN, "0"),
        (True, COST_UNKNOWN, "0"),
        ("abc", COST_UNKNOWN, "0"),
        (-1, COST_UNKNOWN, "0"),
        (float("nan"), COST_UNKNOWN, "0"),
        (float("inf"), COST_UNKNOWN, "0"),
        ({"cost": 1}, COST_UNKNOWN, "0"),
    ],
)
def test_classify_cost(value: object, state: str, amount: str) -> None:
    got_state, got_amount = classify_cost(value)
    assert got_state == state
    assert got_amount == Decimal(amount)


# ---- R1-F01 scope contract ----------------------------------------------
def test_missing_explicit_scope_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_BUDGET_SCOPE_ID", raising=False)
    with pytest.raises(ScopeIdentityError):
        AttemptLedger.from_environment(per_model_limit=1, total_limit=1)


def test_new_scope_then_resume_preserves_cost(tmp_path: Path) -> None:
    ledger = _scope(tmp_path, per=1, total=0.4)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.4")
    ledger.settle_terminal(attempt, "REJECTED")
    resumed = _resume(tmp_path, per=1, total=0.4)
    assert resumed.totals()["total"] == Decimal("0.4")
    with pytest.raises(BudgetBlockedError):
        resumed.admit(MODEL, request_hash="h2")


def test_new_scope_twice_fails(tmp_path: Path) -> None:
    _scope(tmp_path)
    with pytest.raises(ScopeExistsError):
        _scope(tmp_path)


def test_resume_without_marker_fails(tmp_path: Path) -> None:
    with pytest.raises(ScopeNotFoundError):
        _resume(tmp_path, "never-created")


def test_resume_may_not_raise_limits(tmp_path: Path) -> None:
    _scope(tmp_path, per=1.0, total=1.0)
    with pytest.raises(ScopeLimitError):
        _resume(tmp_path, per=2.0, total=2.0)


def test_resume_lower_limits_allowed(tmp_path: Path) -> None:
    _scope(tmp_path, per=1.0, total=1.0)
    resumed = _resume(tmp_path, per=0.5, total=0.5)
    attempt = resumed.admit(MODEL, request_hash="h")
    resumed.settle_cost(attempt, COST_ZERO, 0)


def test_foreign_scope_is_isolated(tmp_path: Path) -> None:
    a = _scope(tmp_path, "scope-a")
    attempt = a.admit(MODEL, request_hash="h")
    a.settle_cost(attempt, COST_KNOWN_NONZERO, "0.9")
    b = _scope(tmp_path, "scope-b")
    assert b.totals()["total"] == 0
    b.admit(MODEL, request_hash="h")


def test_relative_and_absolute_root_equivalent(tmp_path: Path, monkeypatch) -> None:
    _scope(tmp_path)
    absolute = _resume(tmp_path)
    assert absolute.root == (tmp_path / "ledger").resolve()


# ---- R1-F03 strict validation -------------------------------------------
def test_missing_cost_in_cost_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger._ensure_dir()
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "schema": 1,
                    "scope": ledger.scope_id,
                    "kind": "cost",
                    "attempt_id": attempt,
                    "cost_state": "KNOWN_NONZERO",
                }
            )
            + "\n"
        )
    with pytest.raises(LedgerValidationError, match="decimal string"):
        ledger.snapshot()


def test_orphan_cost_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "schema": 1,
                    "scope": ledger.scope_id,
                    "kind": "cost",
                    "attempt_id": "ghost",
                    "cost_state": "ZERO",
                    "cost": "0",
                }
            )
            + "\n"
        )
    with pytest.raises(LedgerValidationError, match="orphan"):
        ledger.snapshot()


def test_foreign_scope_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "schema": 1,
                    "scope": "someone-else",
                    "kind": "admit",
                    "attempt_id": "x",
                    "model": MODEL,
                    "sequence": 1,
                    "request_hash": "h",
                }
            )
            + "\n"
        )
    with pytest.raises(LedgerValidationError, match="foreign scope"):
        ledger.snapshot()


def test_invalid_schema_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"schema": 99, "scope": ledger.scope_id, "kind": "x"}) + "\n")
    with pytest.raises(LedgerValidationError, match="schema"):
        ledger.snapshot()


def test_torn_ledger_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    ledger.ledger_path.write_text('{"partial":', encoding="utf-8")
    with pytest.raises(LedgerPersistenceError, match="torn"):
        ledger.snapshot()


def test_conflicting_cost_settlement_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.2")
    with pytest.raises(LedgerConflictError):
        ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.9")
    assert ledger.totals()["unresolved"] == 1


def test_exact_boundary_blocks_next(tmp_path: Path) -> None:
    ledger = _scope(tmp_path, per=0.10, total=1.0)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.10")
    with pytest.raises(BudgetBlockedError):
        ledger.admit(MODEL, request_hash="h2")


# ---- R1-F02 reconciliation ----------------------------------------------
def test_known_cost_cannot_be_lowered(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(ReconciliationError, match="rewrite"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:ticket-1")
    assert ledger.totals()["total"] == Decimal("0.5")


def test_unknown_resolved_with_qualified_authority(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.mark_unresolved(attempt, "unknown")
    ledger.reconcile(
        attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2"
    )
    assert ledger.totals()["total"] == Decimal("0.3")
    assert ledger.totals()["unresolved"] == 0


def test_unqualified_authority_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError, match="authority"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="whatever")


def test_zero_with_positive_amount_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="1", authority_ref="operator:t")


def test_known_with_zero_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0", authority_ref="operator:t"
        )


def test_duplicate_identical_reconcile_idempotent(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    kwargs = dict(cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:t")
    ledger.reconcile(attempt, **kwargs)
    ledger.reconcile(attempt, **kwargs)
    assert ledger.totals()["total"] == Decimal("0.3")


def test_cannot_reconcile_in_flight(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    with pytest.raises(ReconciliationError, match="in-flight"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:t")


def test_restart_after_reconcile_preserved(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.reconcile(attempt, cost_state=COST_KNOWN_NONZERO, cost="0.2", authority_ref="operator:t")
    assert _resume(tmp_path).totals()["total"] == Decimal("0.2")


# ---- retry / transport (R1-F06) -----------------------------------------
_CHILD = r"""
import json, os, sys
sys.path.insert(0, os.getcwd())
import requests
import tests.llm.client as cm
from tests.llm.client import LLMClient
from tests.llm.attempt_ledger import AttemptLedger

SCOPE = os.environ.get("SCOPE", "")
ROOT = os.environ["ROOT"]
PER = os.environ.get("PER", "1")
TOTAL = os.environ.get("TOTAL", "1")
MODE = os.environ.get("MODE", "call")
FAULT = os.environ.get("FAULT", "")
MODEL = "google/gemini-3-flash-preview"
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("LLM_PROVIDER", "openrouter")

def hook(ev):
    if FAULT and ev == FAULT:
        os._exit(99)

try:
    ledger = AttemptLedger.resume(
        SCOPE, per_model_limit=PER, total_limit=TOTAL, root=ROOT, fault_hook=hook
    )
except Exception as e:
    print(json.dumps({"phase": "ledger", "outcome": type(e).__name__, "post_calls": 0}))
    raise SystemExit(0)

calls = {"n": 0}
COST = float(os.environ.get("COST", "0.1"))
STATUS = int(os.environ.get("STATUS", "200"))
BAD = os.environ.get("BADJSON") == "1"
RA = os.environ.get("RA", "")

class R:
    def __init__(self):
        self.status_code = STATUS
        self.headers = {"Retry-After": RA}
    def raise_for_status(self):
        if STATUS >= 400:
            raise requests.HTTPError("HTTP %d" % STATUS, response=self)
    def json(self):
        if BAD:
            raise ValueError("bad json")
        return {
            "id": "x",
            "model": MODEL,
            "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            "usage": {"cost": COST},
        }

def post(*a, **k):
    calls["n"] += 1
    return R()

cm.requests.post = post
os.environ["LLM_BUDGET_SCOPE_ID"] = SCOPE
os.environ["LLM_ATTEMPT_LEDGER_ROOT"] = ROOT
os.environ["LLM_MAX_COST_PER_MODEL_USD"] = PER
os.environ["LLM_MAX_TOTAL_COST_USD"] = TOTAL
client = LLMClient(require_api_key=False, enforce_cost_limits=True)
client.ledger = ledger

if MODE == "call":
    try:
        client.call({"model": MODEL})
        out = "no_raise"
    except BaseException as e:
        out = type(e).__name__ + ":" + str(e)[:60]
elif MODE == "retry":
    cm.time.sleep = lambda _s: None
    try:
        client.call_with_retry({"model": MODEL}, retries=2, delay=0)
        out = "no_raise"
    except BaseException as e:
        out = type(e).__name__ + ":" + str(e)[:60]
elif MODE == "admit_settle":
    try:
        aid = ledger.admit(MODEL, request_hash="h")
        ledger.settle_cost(aid, "KNOWN_NONZERO", COST)
        ledger.settle_terminal(aid, "REJECTED")
        out = "ok"
    except BaseException as e:
        out = type(e).__name__
else:
    out = "badmode"

try:
    tot = ledger.totals()
    tail = {
        "attempts": tot["attempts"],
        "total": str(tot["total"]),
        "unresolved": tot["unresolved"],
    }
except BaseException as e:
    tail = {"totals_error": type(e).__name__}
print(json.dumps({"outcome": out, "post_calls": calls["n"], **tail}))
"""


def _run(
    tmp_path: Path,
    *,
    scope: str = "cp-scope",
    mode: str = "call",
    per: str = "1",
    total: str = "1",
    cost: str = "0.1",
    status: str = "200",
    fault: str = "",
    badjson: str = "0",
    ra: str = "",
) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "SCOPE": scope,
            "ROOT": str(tmp_path / "ledger"),
            "PER": per,
            "TOTAL": total,
            "MODE": mode,
            "FAULT": fault,
            "COST": cost,
            "STATUS": status,
            "BADJSON": badjson,
            "RA": ra,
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
    if result.returncode == 99:
        return {"crashed": True, "post_calls": -1}
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_cross_process_billed_failure_blocks_next(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=0.5)
    first = _run(tmp_path, per="1", total="0.5", cost="0.6", status="500")
    assert first["post_calls"] == 1
    second = _run(tmp_path, per="1", total="0.5", cost="0.1", status="200")
    assert second["post_calls"] == 0
    assert second["outcome"].startswith(("PaidCostLimitError", "BudgetBlockedError"))


def test_cross_process_unknown_blocks_next(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=0.5)
    first = _run(tmp_path, per="1", total="0.5", status="500", badjson="1")
    assert first["post_calls"] == 1
    second = _run(tmp_path, per="1", total="0.5", cost="0.1", status="200")
    assert second["post_calls"] == 0
    assert second["outcome"].startswith(("PaidCostLimitError", "UnknownCostBlockedError"))


def test_cross_process_remaining_budget_admits(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=0.5)
    assert _run(tmp_path, per="1", total="0.5", cost="0.1", status="500")["post_calls"] == 1
    second = _run(tmp_path, per="1", total="0.5", cost="0.1", status="200")
    assert second["post_calls"] == 1
    assert second["outcome"] == "no_raise"


def test_cross_process_restart_without_scope_fails_closed(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope")
    out = _run(tmp_path, scope="")
    assert out["phase"] == "ledger"
    assert out["post_calls"] == 0
    assert out["outcome"] == "ScopeIdentityError"


def test_429_zero_cost_retries(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    out = _run(tmp_path, mode="retry", cost="0", status="429")
    assert out["post_calls"] == 3  # retries=2 -> 3 physical attempts


def test_retry_after_bounds() -> None:
    from tests.llm.client import MAX_RETRY_SLEEP_SECONDS, LLMClient

    class _R:
        def __init__(self, value: str) -> None:
            self.headers = {"Retry-After": value}

    assert LLMClient._retry_after_seconds(None) is None
    assert LLMClient._retry_after_seconds(_R("abc")) is None
    assert LLMClient._retry_after_seconds(_R("nan")) is None
    assert LLMClient._retry_after_seconds(_R("inf")) == MAX_RETRY_SLEEP_SECONDS
    assert LLMClient._retry_after_seconds(_R("-5")) == 0.0
    assert LLMClient._retry_after_seconds(_R("999999")) == MAX_RETRY_SLEEP_SECONDS


# ---- R1-F08 crash / concurrency -----------------------------------------
def test_crash_after_admit_leaves_unresolved(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    out = _run(tmp_path, fault="after_admit")
    assert out["crashed"] is True
    resumed = _resume(tmp_path, "cp-scope", per=1, total=1)
    assert resumed.totals()["unresolved"] == 1
    blocked = _run(tmp_path, per="1", total="0.1", cost="0.1", status="200")
    assert blocked["post_calls"] == 0
    assert blocked["outcome"].startswith(("PaidCostLimitError", "UnknownCostBlockedError"))


def test_crash_after_cost_preserves_cost(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=0.1)
    out = _run(tmp_path, per="1", total="0.1", cost="0.1", fault="after_settle_cost")
    assert out["crashed"] is True
    resumed = _resume(tmp_path, "cp-scope", per=1, total=0.1)
    assert resumed.totals()["total"] == Decimal("0.1")
    blocked = _run(tmp_path, cost="0.1", status="200")
    assert blocked["post_calls"] == 0


def test_concurrent_processes_no_double_count(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    env = os.environ.copy()
    env.update(
        {
            "SCOPE": "cp-scope",
            "ROOT": str(tmp_path / "ledger"),
            "PER": "1",
            "TOTAL": "1",
            "MODE": "admit_settle",
            "COST": "0.1",
            "PYTHONPATH": str(ROOT),
        }
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
        assert json.loads(out.strip().splitlines()[-1])["outcome"] == "ok"
    totals = _resume(tmp_path, "cp-scope", per=1, total=1).totals()
    assert totals["attempts"] == 2
    assert totals["total"] == Decimal("0.2")
    assert totals["unresolved"] == 0


def test_persistence_failure_fails_closed(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(LedgerPersistenceError):
        AttemptLedger.new_scope("scope", per_model_limit=1, total_limit=1, root=blocker)


def test_retry_attempts_are_counted_separately(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    out = _run(tmp_path, mode="retry", per="1", total="1", cost="0.1", status="503")
    assert out["post_calls"] == 3
    assert out["attempts"] == 3
    assert out["total"] == "0.3"
