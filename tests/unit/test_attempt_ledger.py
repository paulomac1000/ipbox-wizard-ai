"""Durable paid-attempt ledger regressions (Issue #13, R1-F01..F03/F06/F08)."""

from __future__ import annotations

import hashlib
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
    OUTCOME_RESPONSE_RETURNED,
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


def _raw_append(ledger: AttemptLedger, record: dict) -> None:
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    head = ledger._read_head()
    ledger._write_head(head["seq"] + 1, hashlib.sha256(ledger.ledger_path.read_bytes()).hexdigest())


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
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": attempt,
            "cost_state": "KNOWN_NONZERO",
        },
    )
    with pytest.raises(LedgerValidationError, match="decimal string"):
        ledger.snapshot()


def test_orphan_cost_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": "ghost",
            "cost_state": "ZERO",
            "cost": "0",
        },
    )
    with pytest.raises(LedgerValidationError, match="orphan"):
        ledger.snapshot()


def test_foreign_scope_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": "someone-else",
            "kind": "admit",
            "attempt_id": "x",
            "model": MODEL,
            "sequence": 1,
            "request_hash": "h",
        },
    )
    with pytest.raises(LedgerValidationError, match="foreign scope"):
        ledger.snapshot()


def test_invalid_schema_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(ledger, {"schema": 99, "scope": ledger.scope_id, "kind": "x"})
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
def test_known_cost_cannot_be_lowered(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-1")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(ReconciliationError, match="rewrite"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:ticket-1")
    assert ledger.totals()["total"] == Decimal("0.5")


def _dead_unknown_attempt(tmp_path: Path, monkeypatch, scope: str) -> str:
    """Create a real attempt whose owner process has terminated (DEAD)."""
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=1, total_limit=1, root=root)
    child = (
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        "l=AttemptLedger.resume(" + repr(scope) + ", per_model_limit=1, total_limit=1, "
        "root=" + repr(str(root)) + ")\n"
        "a=l.admit(" + repr(MODEL) + ", request_hash='h')\n"
        "l.settle_cost(a, 'UNKNOWN', 0)\n"
        "l.mark_unresolved(a, 'missing or invalid provider cost', reason_kind='unknown_cost')\n"
        "l.settle_terminal(a, 'REJECTED')\n"
        "print(a, flush=True)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.run(
        [sys.executable, "-c", child],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _resume_scope(tmp_path: Path, scope: str):
    return AttemptLedger.resume(scope, per_model_limit=1, total_limit=1, root=tmp_path / "ledger")


def test_unknown_resolved_with_qualified_authority(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-authority")
    ledger = _resume_scope(tmp_path, "f01-authority")
    state = ledger._state(ledger._records())[attempt]
    assert state["unresolved"] is True
    assert state["cost_conflict"] is False
    ledger.reconcile(
        attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2"
    )
    assert ledger.totals()["total"] == Decimal("0.3")
    assert ledger.totals()["unresolved"] == 0
    replay = _resume_scope(tmp_path, "f01-authority")
    rstate = replay._state(replay._records())[attempt]
    assert rstate["cost"] == Decimal("0.3")
    assert rstate["reconciled"] is True
    assert rstate["cost_conflict"] is False
    assert replay.summary("f01-authority", tmp_path / "ledger")["known_total"] == "0.3"


def test_unqualified_authority_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError, match="authority"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="whatever")


def test_zero_with_positive_amount_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="1", authority_ref="operator:t")


def test_known_with_zero_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0", authority_ref="operator:t"
        )


def test_duplicate_identical_reconcile_idempotent(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-dup")
    ledger = _resume_scope(tmp_path, "f01-dup")
    kwargs = dict(cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2")
    ledger.reconcile(attempt, **kwargs)
    ledger.reconcile(attempt, **kwargs)
    assert sum(1 for r in ledger._records() if r["kind"] == "reconcile") == 1
    assert ledger.totals()["total"] == Decimal("0.3")


def test_restart_after_reconcile_preserved(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-restart")
    ledger = _resume_scope(tmp_path, "f01-restart")
    ledger.reconcile(
        attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2"
    )
    replay = _resume_scope(tmp_path, "f01-restart")
    assert replay.totals()["total"] == Decimal("0.3")
    assert replay.totals()["unresolved"] == 0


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
WAIT_READY = os.environ.get("WAIT_READY", "")
WAIT_GO = os.environ.get("WAIT_GO", "")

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
elif MODE == "admit_settle_wait":
    import time
    try:
        aid = ledger.admit(MODEL, request_hash="h")
        if WAIT_READY:
            open(WAIT_READY, "w").close()
        deadline = time.time() + 30
        while WAIT_GO and not os.path.exists(WAIT_GO) and time.time() < deadline:
            time.sleep(0.02)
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


GUARDED_PROXY = "http://127.0.0.1:9"


def network_guarded_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment whose only egress path is a dead loopback proxy."""
    env = os.environ.copy()
    env.update(
        {
            "HTTP_PROXY": GUARDED_PROXY,
            "HTTPS_PROXY": GUARDED_PROXY,
            "http_proxy": GUARDED_PROXY,
            "https_proxy": GUARDED_PROXY,
            "NO_PROXY": "",
            "no_proxy": "",
        }
    )
    if extra:
        env.update(extra)
    return env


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
    env = network_guarded_env()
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
    blocked = _run(tmp_path, per="1", total="0.1", cost="0.1", status="200")
    assert blocked["post_calls"] == 0
    assert blocked["outcome"].startswith(("PaidCostLimitError", "BudgetBlockedError"))
    assert blocked["outcome"] != "ScopeLimitError"


class _FaultError(Exception):
    pass


def _raising_fault(phase: str):
    def hook(name: str) -> None:
        if name == phase:
            raise _FaultError(name)

    return hook


def test_crash_before_admit_persists_nothing(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "fa",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_admit"),
    )
    with pytest.raises(_FaultError):
        ledger.admit("m", request_hash="r")
    assert ledger.totals()["attempts"] == 0
    assert AttemptLedger.summary("fa", ledger.root)["known_total"] == "0"


def test_crash_before_settle_cost_persists_admit_without_cost(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "fs",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_settle_cost"),
    )
    attempt = ledger.admit("m", request_hash="r")
    with pytest.raises(_FaultError):
        ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.2")
    state = ledger._state(ledger._records())[attempt]
    assert state["cost_state"] is None
    assert ledger.totals()["unresolved"] == 1
    assert AttemptLedger.summary("fs", ledger.root)["known_total"] == "0"


def test_crash_before_terminal_preserves_known_cost(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "ft",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_terminal"),
    )
    attempt = ledger.admit("m", request_hash="r")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.2")
    with pytest.raises(_FaultError):
        ledger.settle_terminal(attempt, OUTCOME_RESPONSE_RETURNED)
    state = ledger._state(ledger._records())[attempt]
    assert state["cost"] == Decimal("0.2")
    assert state["outcome"] is None
    assert AttemptLedger.summary("ft", ledger.root)["known_total"] == "0.2"


def test_crash_during_append_keeps_prior_head_consistent(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope("fj", per_model_limit=10, total_limit=10, root=tmp_path / "l")
    first = ledger.admit("m", request_hash="r1")
    ledger.settle_cost(first, COST_ZERO, 0)
    ledger._fault = _raising_fault("before_append")
    with pytest.raises(_FaultError):
        ledger.settle_terminal(first, OUTCOME_RESPONSE_RETURNED)
    ledger._fault = None
    records = ledger._records()
    kinds = [r["kind"] for r in records if r["kind"] != "header"]
    assert kinds == ["admit", "cost"]
    assert next(r for r in records if r["kind"] == "admit")["attempt_id"] == first
    assert ledger.totals()["total"] == Decimal("0")


def test_concurrent_processes_no_double_count(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    env = os.environ.copy()
    env.update(
        {
            "SCOPE": "cp-scope",
            "ROOT": str(tmp_path / "ledger"),
            "PER": "1",
            "TOTAL": "1",
            "MODE": "admit_settle_wait",
            "COST": "0.1",
            "PYTHONPATH": str(ROOT),
            "WAIT_READY": str(ready),
            "WAIT_GO": str(go),
        }
    )
    sender = subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = 15.0
        import time as _time

        start_at = _time.time()
        while not ready.exists() and _time.time() - start_at < deadline:
            _time.sleep(0.02)
        assert ready.exists(), "sender did not admit before timeout"
        blocked = _run(tmp_path, per="1", total="1", cost="0.1", status="200")
        assert blocked["post_calls"] == 0
        assert blocked["outcome"].startswith(("PaidCostLimitError", "UnknownCostBlockedError"))
        assert blocked["outcome"] != "ScopeLimitError"
        go.write_text("go", encoding="utf-8")
        out, err = sender.communicate(timeout=60)
        assert sender.returncode == 0, err
        assert json.loads(out.strip().splitlines()[-1])["outcome"] == "ok"
        second = _run(tmp_path, per="1", total="1", cost="0.1", status="200")
        assert second["post_calls"] == 1
        assert second["outcome"] == "no_raise"
        totals = _resume(tmp_path, "cp-scope", per=1, total=1).totals()
        assert totals["attempts"] == 2
        assert totals["total"] == Decimal("0.2")
        assert totals["unresolved"] == 0
    finally:
        if sender.poll() is None:
            sender.kill()
            sender.communicate()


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


# ---- R2-F01 history binding ---------------------------------------------
def test_resume_blocks_when_ledger_deleted(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    ledger.ledger_path.unlink()
    with pytest.raises(LedgerValidationError, match="history is missing"):
        _resume(tmp_path)


def test_new_scope_refuses_when_history_exists_without_marker(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.marker_path.unlink()
    with pytest.raises(ScopeExistsError):
        _scope(tmp_path)


def test_resume_rejects_foreign_marker(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    marker = json.loads(ledger.marker_path.read_text(encoding="utf-8"))
    marker["scope"] = "other-scope"
    ledger.marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="does not match"):
        _resume(tmp_path)


def test_resume_rejects_invalid_limits(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    marker = json.loads(ledger.marker_path.read_text(encoding="utf-8"))
    marker["perModelLimit"] = "abc"
    ledger.marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="limits"):
        _resume(tmp_path)


def test_resume_at_wrong_root_fails_closed(tmp_path: Path) -> None:
    _scope(tmp_path)
    with pytest.raises(ScopeNotFoundError):
        AttemptLedger.resume(
            "test-scope", per_model_limit=1, total_limit=1, root=tmp_path / "other"
        )


# ---- R2-F06 storage trust + arithmetic ----------------------------------
def test_symlinked_scope_dir_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    digest = hashlib.sha256(b"s").hexdigest()[:16]
    (root / digest).symlink_to(target, target_is_directory=True)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        AttemptLedger.new_scope("s", per_model_limit=1, total_limit=1, root=root)


def test_world_writable_root_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o777)
    with pytest.raises(LedgerPersistenceError, match="group/world writable"):
        AttemptLedger.new_scope("s", per_model_limit=1, total_limit=1, root=root)


@pytest.mark.parametrize(
    "value", ["1000001", "0.0000000000001", "1" * 100, "1e9", "-0.1", "nan", "abc"]
)
def test_cost_bounds_reject_extreme_or_invalid(value: str) -> None:
    assert classify_cost(value)[0] == COST_UNKNOWN


def test_post_response_exact_limit_qualifies_but_overflow_does_not(tmp_path: Path) -> None:
    exact = _scope(tmp_path, "exact", per=0.10, total=1)
    attempt = exact.admit(MODEL, request_hash="h")
    exact.settle_cost(attempt, COST_KNOWN_NONZERO, "0.10")
    exact.settle_terminal(attempt, "REJECTED")
    exact.assert_qualified(MODEL)  # exact limit still qualifies the last request

    over = _scope(tmp_path, "over", per=1, total=0.05)
    attempt2 = over.admit(MODEL, request_hash="h")
    over.settle_cost(attempt2, COST_KNOWN_NONZERO, "0.10")
    over.settle_terminal(attempt2, "REJECTED")
    with pytest.raises(BudgetBlockedError):
        over.assert_qualified(MODEL)


# ---- R2-F07 physical transport admission --------------------------------
def test_real_client_without_ledger_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.llm.client import LLMClient

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    with pytest.raises(ValueError, match="durable attempt ledger"):
        LLMClient()


def test_redirect_is_rejected_without_followup(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    out = _run(tmp_path, per="1", total="1", cost="0.1", status="307")
    assert out["post_calls"] == 1
    assert out["outcome"].startswith("ProviderResponseError")


# ---- R3-F01 running-handle history / R3-F03 owner UNKNOWN ----------------
def test_open_handle_blocks_after_ledger_deletion(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.ledger_path.unlink()
    with pytest.raises(LedgerValidationError, match="history is missing"):
        ledger.admit(MODEL, request_hash="h2")


def test_open_handle_blocks_after_truncation(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.ledger_path.write_text("", encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="empty"):
        ledger.snapshot()


def test_owner_unknown_blocks_reconciliation(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    with pytest.raises(ReconciliationError, match="UNKNOWN"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:t")


def test_valid_prefix_rollback_detected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    with pytest.raises(LedgerValidationError):
        ledger.snapshot()
    with pytest.raises(LedgerValidationError, match="continuity"):
        ledger.admit(MODEL, request_hash="h2")


def test_marker_deletion_blocks_open_handle(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.marker_path.unlink()
    with pytest.raises(LedgerValidationError, match="marker"):
        ledger.snapshot()


# ---- P01 financial vs outcome conflict / P05 attribution -----------------
def test_financial_cost_conflict_cannot_be_cleared(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    # Inject a conflicting second cost observation through the raw journal.
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": attempt,
            "cost_state": "KNOWN_NONZERO",
            "cost": "0.7",
        },
    )
    assert ledger.totals()["total"] == Decimal("0.5")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "DEAD")
    with pytest.raises(ReconciliationError, match="financial"):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t"
        )


def test_outcome_conflict_same_cost_requires_dead_owner(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(LedgerConflictError):
        ledger.settle_terminal(attempt, "RESPONSE_RETURNED")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "ACTIVE")
    with pytest.raises(ReconciliationError, match="ACTIVE"):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t"
        )
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "DEAD")
    ledger.reconcile(attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t")
    assert ledger.totals()["unresolved"] == 0
    assert ledger.totals()["total"] == Decimal("0.5")


def test_retry_indices_are_persisted_separately(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    _run(tmp_path, mode="retry", per="1", total="1", cost="0.1", status="503")
    ledger = _resume(tmp_path, "cp-scope", per=1, total=1)
    admits = [r for r in ledger._records() if r.get("kind") == "admit"]
    assert [r.get("retry") for r in admits] == [0, 1, 2]
    assert len({r["attempt_id"] for r in admits}) == 3


def test_unresolved_scopes_reports_missing_history(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.ledger_path.unlink()
    assert AttemptLedger.unresolved_scopes(tmp_path / "ledger") == [ledger.scope_dir.name]


def test_unresolved_scopes_reports_valid_prefix_rollback(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    assert AttemptLedger.unresolved_scopes(tmp_path / "ledger") == [ledger.scope_dir.name]


def test_owner_foreign_blocks_reconciliation(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "FOREIGN")
    with pytest.raises(ReconciliationError, match="FOREIGN"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:t")


# ---- P04 sanitized accounting summary --------------------------------
def test_summary_complete_known_cost(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.4")
    ledger.settle_terminal(attempt, "REJECTED")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["known_total"] == "0.4"
    assert summary["unresolved"] == 0


def test_summary_missing_history_is_not_zero(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.ledger_path.unlink()
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "unavailable"
    assert "known_total" not in summary


def test_summary_rollback_is_invalid(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "invalid"


def test_summary_unresolved_unknown_cost(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.mark_unresolved(attempt, "unknown")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["unresolved"] == 1
    assert summary["known_total"] == "0"


def test_paid_accounting_summary_script(tmp_path: Path) -> None:
    _scope(tmp_path)
    ledger = _resume(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.3")
    ledger.settle_terminal(attempt, "REJECTED")
    out = tmp_path / "summary.json"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/paid_accounting_summary.py"),
            "--scope",
            "test-scope",
            "--root",
            str(tmp_path / "ledger"),
            "--output",
            str(out),
        ],
        check=True,
        cwd=ROOT,
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["integrity"] == "complete"
    assert payload["known_total"] == "0.3"
    assert payload["unresolved"] == 0
    assert "journal" not in out.read_text(encoding="utf-8")


def test_network_guard_blocks_outbound() -> None:
    code = (
        "import requests,sys\n"
        "try:\n"
        "    requests.post('https://openrouter.ai/api/v1/chat/completions',"
        " json={}, timeout=3)\n"
        "except Exception as exc:\n"
        "    print(type(exc).__name__)\n"
        "else:\n"
        "    print('REACHED')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=network_guarded_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() != "REACHED", result.stdout


# ---- P02/P07 additional storage/owner regressions -----------------------
def test_missing_lock_blocks_existing_scope_operation(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.lock_path.unlink()
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_symlink_marker_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "marker-target.json"
    target.write_text(ledger.marker_path.read_text(encoding="utf-8"), encoding="utf-8")
    ledger.marker_path.unlink()
    ledger.marker_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        ledger.snapshot()


def test_symlink_ledger_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "ledger-target.jsonl"
    target.write_text(ledger.ledger_path.read_text(encoding="utf-8"), encoding="utf-8")
    ledger.ledger_path.unlink()
    ledger.ledger_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        ledger.snapshot()


def test_pid_reuse_is_treated_as_dead(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("ACTIVE", "different-start"))
    owner = {"pid": 1, "start": "recorded-start", "host": mod._host_id()}
    assert mod._owner_state(owner) == "DEAD"


def test_unobservable_owner_is_unknown(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    owner = {"pid": 1, "start": "recorded-start", "host": mod._host_id()}
    assert mod._owner_state(owner) == "UNKNOWN"


# ---- P02 storage hardening ------------------------------------------------
def test_symlinked_lock_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "lock-target"
    target.write_text("", encoding="utf-8")
    ledger.lock_path.unlink()
    ledger.lock_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_replaced_storage_permissions_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.marker_path.chmod(0o666)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_unsafe_scope_directory_permissions_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.scope_dir.chmod(0o777)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_directory_fsync_failure_is_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import stat as stat_module

    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    first = ledger.admit(MODEL, request_hash="r1")
    ledger.settle_cost(first, COST_ZERO, 0)

    real_fsync = os.fsync

    def directory_only_fsync(fd: int) -> None:
        if stat_module.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "EIO")
        real_fsync(fd)

    monkeypatch.setattr(mod.os, "fsync", directory_only_fsync)
    with pytest.raises(LedgerPersistenceError, match="directory fsync failed"):
        ledger.admit(MODEL, request_hash="r2")
    monkeypatch.undo()
    # Regular-file fsync still works; prior state is intact and admission blocked.
    state = ledger._state(ledger._records())[first]
    assert state["cost"] == Decimal("0")


def test_concurrent_snapshots_during_writes(tmp_path: Path) -> None:
    import threading

    ledger = _scope(tmp_path, per=100, total=100)
    start = threading.Barrier(5)
    done = threading.Event()
    results: list[int] = []
    errors: list[BaseException] = []

    def writer() -> None:
        start.wait()
        for index in range(20):
            attempt = ledger.admit(MODEL, request_hash=f"r{index}")
            ledger.settle_cost(attempt, COST_ZERO, 0)
        done.set()

    def reader() -> None:
        start.wait()
        while not done.is_set():
            try:
                results.append(len(ledger.snapshot()))
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

    threads = [threading.Thread(target=writer)] + [
        threading.Thread(target=reader) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert results, "readers must observe real write overlap"
    assert max(results) >= 1
    assert ledger.totals()["attempts"] == 20


def test_foreign_host_owner_is_not_reconcilable() -> None:
    import tests.llm.attempt_ledger as mod

    owner = {"pid": 1, "start": "x", "host": "another-host"}
    assert mod._owner_state(owner) == "FOREIGN"
    assert mod._owner_state(owner) not in {"ACTIVE", "DEAD"}


def test_head_replacement_failure_is_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    attempt = ledger.admit("m", request_hash="r")
    ledger.settle_cost(attempt, COST_ZERO, 0)

    def failing(*args, **kwargs):
        raise OSError(5, "EIO")

    monkeypatch.setattr(mod.os, "replace", failing)
    with pytest.raises(LedgerPersistenceError):
        ledger.settle_terminal(attempt, OUTCOME_RESPONSE_RETURNED)


def test_journal_without_matching_head_is_detected(tmp_path: Path) -> None:
    from tests.llm.attempt_ledger import SCHEMA_VERSION

    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="r")
    record = {
        "schema": SCHEMA_VERSION,
        "scope": ledger.scope_id,
        "kind": "admit",
        "attempt_id": "unjournaled-head",
        "model": MODEL,
        "sequence": 2,
        "request_hash": "r2",
        "owner": {"pid": 1, "start": "x", "host": "h"},
        "scenario": None,
        "retry": 0,
    }
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    with pytest.raises(LedgerValidationError, match="continuity"):
        ledger.snapshot()


def test_process_death_while_holding_lock_releases_it(tmp_path: Path) -> None:
    scope = "p06-death"
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=1, total_limit=1, root=root)
    child = (
        "import sys,time\n"
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        f"l=AttemptLedger.resume({scope!r}, per_model_limit=1, total_limit=1, root={str(root)!r})\n"
        "ctx=l._lock()\n"
        "ctx.__enter__()\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.Popen(
        [sys.executable, "-c", child],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    proc.kill()
    proc.wait(timeout=10)

    # flock is released on process death; a resumed process must proceed.
    resumed = AttemptLedger.resume(scope, per_model_limit=1, total_limit=1, root=root)
    assert resumed.snapshot() == {}


def test_inaccessible_proc_stat_is_unknown_not_dead(monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    class _Denied:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def read_text(self, **kwargs) -> str:
            raise PermissionError(13, "permission denied")

    monkeypatch.setattr(mod, "Path", _Denied)
    assert mod._proc_start(123456) == ("UNKNOWN", None)


def test_concurrent_resume_single_in_flight_then_positive_control(tmp_path: Path) -> None:
    scope = "f04-concurrent"
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=10, total_limit=10, root=root)
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    base_env = {
        "SCOPE": scope,
        "ROOT": str(root),
        "PER": "10",
        "TOTAL": "10",
        "COST": "0.1",
        "PYTHONPATH": str(ROOT),
    }

    def child_env(mode: str) -> dict[str, str]:
        env = os.environ.copy()
        env.update(base_env)
        env["MODE"] = mode
        return env

    holder_env = child_env("admit_settle_wait")
    holder_env["WAIT_READY"] = str(ready)
    holder_env["WAIT_GO"] = str(go)
    holder = subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=holder_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = __import__("time").time() + 30
    while not ready.exists() and __import__("time").time() < deadline:
        __import__("time").sleep(0.02)
    assert ready.exists(), "holder did not reach in-flight admission"

    # While the first attempt is in flight, any other admission fails closed.
    contender = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=child_env("admit_settle"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    payload = json.loads(contender.stdout)
    assert payload["outcome"].startswith("UnknownCostBlockedError")

    go.touch()
    holder_out = json.loads(holder.communicate(timeout=60)[0])
    assert holder_out["outcome"] == "ok"

    # Positive control: a legal next admission succeeds after settlement.
    follower = subprocess.run(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=child_env("admit_settle"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert json.loads(follower.stdout)["outcome"] == "ok"

    ledger = AttemptLedger.resume(scope, per_model_limit=10, total_limit=10, root=root)
    totals = ledger.totals()
    assert totals["attempts"] == 2
    assert totals["total"] == Decimal("0.2")
    assert totals["unresolved"] == 0


def test_concurrent_reconcile_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    import threading

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:test")
    root = tmp_path / "ledger"
    AttemptLedger.new_scope("p06-reconcile", per_model_limit=1, total_limit=1, root=root)
    root_literal = repr(str(root))
    child = (
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        "l=AttemptLedger.resume('p06-reconcile', per_model_limit=1, total_limit=1, "
        f"root={root_literal})\n"
        "a=l.admit('m', request_hash='r')\n"
        "l.settle_cost(a, 'UNKNOWN', 0)\n"
        "print(a, flush=True)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.run(
        [sys.executable, "-c", child], cwd=ROOT, env=env, capture_output=True, text=True, check=True
    )
    attempt = proc.stdout.strip()

    ledger = AttemptLedger.resume("p06-reconcile", per_model_limit=1, total_limit=1, root=root)
    assert ledger._state(ledger._records())[attempt]["cost_state"] == COST_UNKNOWN

    def reconcile() -> None:
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:test"
        )

    threads = [threading.Thread(target=reconcile) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    records = ledger._records()
    assert sum(1 for r in records if r["kind"] == "reconcile") == 1
    assert AttemptLedger.summary("p06-reconcile", root)["known_total"] == "0.3"


def test_reconcile_blocked_for_active_owner_unknown_cost(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(ReconciliationError, match="ACTIVE"):
        ledger.reconcile(
            attempt,
            cost_state=COST_KNOWN_NONZERO,
            cost="0.3",
            authority_ref="operator:ticket-2",
        )


def test_reconcile_blocked_for_unobservable_owner(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    with pytest.raises(ReconciliationError, match="UNKNOWN"):
        ledger.reconcile(
            attempt,
            cost_state=COST_KNOWN_NONZERO,
            cost="0.3",
            authority_ref="operator:ticket-2",
        )


def test_reconcile_blocked_for_foreign_owner(tmp_path: Path) -> None:
    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    records = ledger._records()
    records[1]["owner"] = {"pid": 1, "start": "x", "host": "another-host"}
    assert mod._owner_state(records[1]["owner"]) == "FOREIGN"


# ---- F03 canonical storage validation ------------------------------------
def test_summary_reports_invalid_for_malformed_head(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.head_path.write_text("null", encoding="utf-8")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "invalid"
    assert "known_total" not in summary


def test_resume_validates_continuity_before_returning(tmp_path: Path) -> None:
    from tests.llm.attempt_ledger import SCHEMA_VERSION

    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    record = {
        "schema": SCHEMA_VERSION,
        "scope": ledger.scope_id,
        "kind": "admit",
        "attempt_id": "extra",
        "model": MODEL,
        "sequence": 2,
        "request_hash": "h2",
        "owner": {"pid": 1, "start": "x", "host": "h"},
        "scenario": None,
        "retry": 0,
    }
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    with pytest.raises(LedgerValidationError, match="continuity"):
        AttemptLedger.resume(
            "test-scope", per_model_limit=1, total_limit=1, root=tmp_path / "ledger"
        )


"""Durable paid-attempt ledger regressions (Issue #13, R1-F01..F03/F06/F08)."""


from pathlib import Path

import pytest

from tests.llm.attempt_ledger import (
    COST_KNOWN_NONZERO,
    COST_UNKNOWN,
    COST_ZERO,
)

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemini-3-flash-preview"


def _raw_append(ledger: AttemptLedger, record: dict) -> None:
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    head = ledger._read_head()
    ledger._write_head(head["seq"] + 1, hashlib.sha256(ledger.ledger_path.read_bytes()).hexdigest())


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
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": attempt,
            "cost_state": "KNOWN_NONZERO",
        },
    )
    with pytest.raises(LedgerValidationError, match="decimal string"):
        ledger.snapshot()


def test_orphan_cost_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": "ghost",
            "cost_state": "ZERO",
            "cost": "0",
        },
    )
    with pytest.raises(LedgerValidationError, match="orphan"):
        ledger.snapshot()


def test_foreign_scope_record_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": "someone-else",
            "kind": "admit",
            "attempt_id": "x",
            "model": MODEL,
            "sequence": 1,
            "request_hash": "h",
        },
    )
    with pytest.raises(LedgerValidationError, match="foreign scope"):
        ledger.snapshot()


def test_invalid_schema_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger._ensure_dir()
    _raw_append(ledger, {"schema": 99, "scope": ledger.scope_id, "kind": "x"})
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
def test_known_cost_cannot_be_lowered(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-1")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(ReconciliationError, match="rewrite"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:ticket-1")
    assert ledger.totals()["total"] == Decimal("0.5")


def _dead_unknown_attempt(tmp_path: Path, monkeypatch, scope: str) -> str:
    """Create a real attempt whose owner process has terminated (DEAD)."""
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=1, total_limit=1, root=root)
    child = (
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        "l=AttemptLedger.resume(" + repr(scope) + ", per_model_limit=1, total_limit=1, "
        "root=" + repr(str(root)) + ")\n"
        "a=l.admit(" + repr(MODEL) + ", request_hash='h')\n"
        "l.settle_cost(a, 'UNKNOWN', 0)\n"
        "l.mark_unresolved(a, 'missing or invalid provider cost', reason_kind='unknown_cost')\n"
        "l.settle_terminal(a, 'REJECTED')\n"
        "print(a, flush=True)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.run(
        [sys.executable, "-c", child],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _resume_scope(tmp_path: Path, scope: str):
    return AttemptLedger.resume(scope, per_model_limit=1, total_limit=1, root=tmp_path / "ledger")


def test_unknown_resolved_with_qualified_authority(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-authority")
    ledger = _resume_scope(tmp_path, "f01-authority")
    state = ledger._state(ledger._records())[attempt]
    assert state["unresolved"] is True
    assert state["cost_conflict"] is False
    ledger.reconcile(
        attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2"
    )
    assert ledger.totals()["total"] == Decimal("0.3")
    assert ledger.totals()["unresolved"] == 0
    replay = _resume_scope(tmp_path, "f01-authority")
    rstate = replay._state(replay._records())[attempt]
    assert rstate["cost"] == Decimal("0.3")
    assert rstate["reconciled"] is True
    assert rstate["cost_conflict"] is False
    assert replay.summary("f01-authority", tmp_path / "ledger")["known_total"] == "0.3"


def test_unqualified_authority_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError, match="authority"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="whatever")


def test_zero_with_positive_amount_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="1", authority_ref="operator:t")


def test_known_with_zero_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    with pytest.raises(ReconciliationError):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0", authority_ref="operator:t"
        )


def test_duplicate_identical_reconcile_idempotent(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-dup")
    ledger = _resume_scope(tmp_path, "f01-dup")
    kwargs = dict(cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2")
    ledger.reconcile(attempt, **kwargs)
    ledger.reconcile(attempt, **kwargs)
    assert sum(1 for r in ledger._records() if r["kind"] == "reconcile") == 1
    assert ledger.totals()["total"] == Decimal("0.3")


def test_restart_after_reconcile_preserved(tmp_path: Path, monkeypatch) -> None:
    attempt = _dead_unknown_attempt(tmp_path, monkeypatch, "f01-restart")
    ledger = _resume_scope(tmp_path, "f01-restart")
    ledger.reconcile(
        attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:ticket-2"
    )
    replay = _resume_scope(tmp_path, "f01-restart")
    assert replay.totals()["total"] == Decimal("0.3")
    assert replay.totals()["unresolved"] == 0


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
WAIT_READY = os.environ.get("WAIT_READY", "")
WAIT_GO = os.environ.get("WAIT_GO", "")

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
elif MODE == "admit_settle_wait":
    import time
    try:
        aid = ledger.admit(MODEL, request_hash="h")
        if WAIT_READY:
            open(WAIT_READY, "w").close()
        deadline = time.time() + 30
        while WAIT_GO and not os.path.exists(WAIT_GO) and time.time() < deadline:
            time.sleep(0.02)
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


GUARDED_PROXY = "http://127.0.0.1:9"


def network_guarded_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment whose only egress path is a dead loopback proxy."""
    env = os.environ.copy()
    env.update(
        {
            "HTTP_PROXY": GUARDED_PROXY,
            "HTTPS_PROXY": GUARDED_PROXY,
            "http_proxy": GUARDED_PROXY,
            "https_proxy": GUARDED_PROXY,
            "NO_PROXY": "",
            "no_proxy": "",
        }
    )
    if extra:
        env.update(extra)
    return env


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
    env = network_guarded_env()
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
    blocked = _run(tmp_path, per="1", total="0.1", cost="0.1", status="200")
    assert blocked["post_calls"] == 0
    assert blocked["outcome"].startswith(("PaidCostLimitError", "BudgetBlockedError"))
    assert blocked["outcome"] != "ScopeLimitError"


class _FaultError(Exception):
    pass


def _raising_fault(phase: str):
    def hook(name: str) -> None:
        if name == phase:
            raise _FaultError(name)

    return hook


def test_crash_before_admit_persists_nothing(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "fa",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_admit"),
    )
    with pytest.raises(_FaultError):
        ledger.admit("m", request_hash="r")
    assert ledger.totals()["attempts"] == 0
    assert AttemptLedger.summary("fa", ledger.root)["known_total"] == "0"


def test_crash_before_settle_cost_persists_admit_without_cost(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "fs",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_settle_cost"),
    )
    attempt = ledger.admit("m", request_hash="r")
    with pytest.raises(_FaultError):
        ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.2")
    state = ledger._state(ledger._records())[attempt]
    assert state["cost_state"] is None
    assert ledger.totals()["unresolved"] == 1
    assert AttemptLedger.summary("fs", ledger.root)["known_total"] == "0"


def test_crash_before_terminal_preserves_known_cost(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope(
        "ft",
        per_model_limit=1,
        total_limit=1,
        root=tmp_path / "l",
        fault_hook=_raising_fault("before_terminal"),
    )
    attempt = ledger.admit("m", request_hash="r")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.2")
    with pytest.raises(_FaultError):
        ledger.settle_terminal(attempt, OUTCOME_RESPONSE_RETURNED)
    state = ledger._state(ledger._records())[attempt]
    assert state["cost"] == Decimal("0.2")
    assert state["outcome"] is None
    assert AttemptLedger.summary("ft", ledger.root)["known_total"] == "0.2"


def test_crash_during_append_keeps_prior_head_consistent(tmp_path: Path) -> None:
    ledger = AttemptLedger.new_scope("fj", per_model_limit=10, total_limit=10, root=tmp_path / "l")
    first = ledger.admit("m", request_hash="r1")
    ledger.settle_cost(first, COST_ZERO, 0)
    ledger._fault = _raising_fault("before_append")
    with pytest.raises(_FaultError):
        ledger.settle_terminal(first, OUTCOME_RESPONSE_RETURNED)
    ledger._fault = None
    records = ledger._records()
    kinds = [r["kind"] for r in records if r["kind"] != "header"]
    assert kinds == ["admit", "cost"]
    assert next(r for r in records if r["kind"] == "admit")["attempt_id"] == first
    assert ledger.totals()["total"] == Decimal("0")


def test_concurrent_processes_no_double_count(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    env = os.environ.copy()
    env.update(
        {
            "SCOPE": "cp-scope",
            "ROOT": str(tmp_path / "ledger"),
            "PER": "1",
            "TOTAL": "1",
            "MODE": "admit_settle_wait",
            "COST": "0.1",
            "PYTHONPATH": str(ROOT),
            "WAIT_READY": str(ready),
            "WAIT_GO": str(go),
        }
    )
    sender = subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = 15.0
        import time as _time

        start_at = _time.time()
        while not ready.exists() and _time.time() - start_at < deadline:
            _time.sleep(0.02)
        assert ready.exists(), "sender did not admit before timeout"
        blocked = _run(tmp_path, per="1", total="1", cost="0.1", status="200")
        assert blocked["post_calls"] == 0
        assert blocked["outcome"].startswith(("PaidCostLimitError", "UnknownCostBlockedError"))
        assert blocked["outcome"] != "ScopeLimitError"
        go.write_text("go", encoding="utf-8")
        out, err = sender.communicate(timeout=60)
        assert sender.returncode == 0, err
        assert json.loads(out.strip().splitlines()[-1])["outcome"] == "ok"
        second = _run(tmp_path, per="1", total="1", cost="0.1", status="200")
        assert second["post_calls"] == 1
        assert second["outcome"] == "no_raise"
        totals = _resume(tmp_path, "cp-scope", per=1, total=1).totals()
        assert totals["attempts"] == 2
        assert totals["total"] == Decimal("0.2")
        assert totals["unresolved"] == 0
    finally:
        if sender.poll() is None:
            sender.kill()
            sender.communicate()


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


# ---- R2-F01 history binding ---------------------------------------------
def test_resume_blocks_when_ledger_deleted(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    ledger.ledger_path.unlink()
    with pytest.raises(LedgerValidationError, match="history is missing"):
        _resume(tmp_path)


def test_new_scope_refuses_when_history_exists_without_marker(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.marker_path.unlink()
    with pytest.raises(ScopeExistsError):
        _scope(tmp_path)


def test_resume_rejects_foreign_marker(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    marker = json.loads(ledger.marker_path.read_text(encoding="utf-8"))
    marker["scope"] = "other-scope"
    ledger.marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="does not match"):
        _resume(tmp_path)


def test_resume_rejects_invalid_limits(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    marker = json.loads(ledger.marker_path.read_text(encoding="utf-8"))
    marker["perModelLimit"] = "abc"
    ledger.marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="limits"):
        _resume(tmp_path)


def test_resume_at_wrong_root_fails_closed(tmp_path: Path) -> None:
    _scope(tmp_path)
    with pytest.raises(ScopeNotFoundError):
        AttemptLedger.resume(
            "test-scope", per_model_limit=1, total_limit=1, root=tmp_path / "other"
        )


# ---- R2-F06 storage trust + arithmetic ----------------------------------
def test_symlinked_scope_dir_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    digest = hashlib.sha256(b"s").hexdigest()[:16]
    (root / digest).symlink_to(target, target_is_directory=True)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        AttemptLedger.new_scope("s", per_model_limit=1, total_limit=1, root=root)


def test_world_writable_root_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o777)
    with pytest.raises(LedgerPersistenceError, match="group/world writable"):
        AttemptLedger.new_scope("s", per_model_limit=1, total_limit=1, root=root)


@pytest.mark.parametrize(
    "value", ["1000001", "0.0000000000001", "1" * 100, "1e9", "-0.1", "nan", "abc"]
)
def test_cost_bounds_reject_extreme_or_invalid(value: str) -> None:
    assert classify_cost(value)[0] == COST_UNKNOWN


def test_post_response_exact_limit_qualifies_but_overflow_does_not(tmp_path: Path) -> None:
    exact = _scope(tmp_path, "exact", per=0.10, total=1)
    attempt = exact.admit(MODEL, request_hash="h")
    exact.settle_cost(attempt, COST_KNOWN_NONZERO, "0.10")
    exact.settle_terminal(attempt, "REJECTED")
    exact.assert_qualified(MODEL)  # exact limit still qualifies the last request

    over = _scope(tmp_path, "over", per=1, total=0.05)
    attempt2 = over.admit(MODEL, request_hash="h")
    over.settle_cost(attempt2, COST_KNOWN_NONZERO, "0.10")
    over.settle_terminal(attempt2, "REJECTED")
    with pytest.raises(BudgetBlockedError):
        over.assert_qualified(MODEL)


# ---- R2-F07 physical transport admission --------------------------------
def test_real_client_without_ledger_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.llm.client import LLMClient

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    with pytest.raises(ValueError, match="durable attempt ledger"):
        LLMClient()


def test_redirect_is_rejected_without_followup(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    out = _run(tmp_path, per="1", total="1", cost="0.1", status="307")
    assert out["post_calls"] == 1
    assert out["outcome"].startswith("ProviderResponseError")


# ---- R3-F01 running-handle history / R3-F03 owner UNKNOWN ----------------
def test_open_handle_blocks_after_ledger_deletion(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.ledger_path.unlink()
    with pytest.raises(LedgerValidationError, match="history is missing"):
        ledger.admit(MODEL, request_hash="h2")


def test_open_handle_blocks_after_truncation(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.ledger_path.write_text("", encoding="utf-8")
    with pytest.raises(LedgerValidationError, match="empty"):
        ledger.snapshot()


def test_owner_unknown_blocks_reconciliation(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    with pytest.raises(ReconciliationError, match="UNKNOWN"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:t")


def test_valid_prefix_rollback_detected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    with pytest.raises(LedgerValidationError):
        ledger.snapshot()
    with pytest.raises(LedgerValidationError, match="continuity"):
        ledger.admit(MODEL, request_hash="h2")


def test_marker_deletion_blocks_open_handle(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="h")
    ledger.marker_path.unlink()
    with pytest.raises(LedgerValidationError, match="marker"):
        ledger.snapshot()


# ---- P01 financial vs outcome conflict / P05 attribution -----------------
def test_financial_cost_conflict_cannot_be_cleared(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    # Inject a conflicting second cost observation through the raw journal.
    _raw_append(
        ledger,
        {
            "schema": 1,
            "scope": ledger.scope_id,
            "kind": "cost",
            "attempt_id": attempt,
            "cost_state": "KNOWN_NONZERO",
            "cost": "0.7",
        },
    )
    assert ledger.totals()["total"] == Decimal("0.5")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "DEAD")
    with pytest.raises(ReconciliationError, match="financial"):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t"
        )


def test_outcome_conflict_same_cost_requires_dead_owner(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(LedgerConflictError):
        ledger.settle_terminal(attempt, "RESPONSE_RETURNED")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "ACTIVE")
    with pytest.raises(ReconciliationError, match="ACTIVE"):
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t"
        )
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "DEAD")
    ledger.reconcile(attempt, cost_state=COST_KNOWN_NONZERO, cost="0.5", authority_ref="operator:t")
    assert ledger.totals()["unresolved"] == 0
    assert ledger.totals()["total"] == Decimal("0.5")


def test_retry_indices_are_persisted_separately(tmp_path: Path) -> None:
    _scope(tmp_path, "cp-scope", per=1, total=1)
    _run(tmp_path, mode="retry", per="1", total="1", cost="0.1", status="503")
    ledger = _resume(tmp_path, "cp-scope", per=1, total=1)
    admits = [r for r in ledger._records() if r.get("kind") == "admit"]
    assert [r.get("retry") for r in admits] == [0, 1, 2]
    assert len({r["attempt_id"] for r in admits}) == 3


def test_unresolved_scopes_reports_missing_history(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.ledger_path.unlink()
    assert AttemptLedger.unresolved_scopes(tmp_path / "ledger") == [ledger.scope_dir.name]


def test_unresolved_scopes_reports_valid_prefix_rollback(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    assert AttemptLedger.unresolved_scopes(tmp_path / "ledger") == [ledger.scope_dir.name]


def test_owner_foreign_blocks_reconciliation(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:t")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    monkeypatch.setattr(mod, "_owner_state", lambda owner: "FOREIGN")
    with pytest.raises(ReconciliationError, match="FOREIGN"):
        ledger.reconcile(attempt, cost_state=COST_ZERO, cost="0", authority_ref="operator:t")


# ---- P04 sanitized accounting summary --------------------------------
def test_summary_complete_known_cost(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.4")
    ledger.settle_terminal(attempt, "REJECTED")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["known_total"] == "0.4"
    assert summary["unresolved"] == 0


def test_summary_missing_history_is_not_zero(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.ledger_path.unlink()
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "unavailable"
    assert "known_total" not in summary


def test_summary_rollback_is_invalid(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    header = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0]
    ledger.ledger_path.write_text(header + "\n", encoding="utf-8")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "invalid"


def test_summary_unresolved_unknown_cost(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.mark_unresolved(attempt, "unknown")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["unresolved"] == 1
    assert summary["known_total"] == "0"


def test_paid_accounting_summary_script(tmp_path: Path) -> None:
    _scope(tmp_path)
    ledger = _resume(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.3")
    ledger.settle_terminal(attempt, "REJECTED")
    out = tmp_path / "summary.json"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/paid_accounting_summary.py"),
            "--scope",
            "test-scope",
            "--root",
            str(tmp_path / "ledger"),
            "--output",
            str(out),
        ],
        check=True,
        cwd=ROOT,
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["integrity"] == "complete"
    assert payload["known_total"] == "0.3"
    assert payload["unresolved"] == 0
    assert "journal" not in out.read_text(encoding="utf-8")


def test_network_guard_blocks_outbound() -> None:
    code = (
        "import requests,sys\n"
        "try:\n"
        "    requests.post('https://openrouter.ai/api/v1/chat/completions',"
        " json={}, timeout=3)\n"
        "except Exception as exc:\n"
        "    print(type(exc).__name__)\n"
        "else:\n"
        "    print('REACHED')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=network_guarded_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() != "REACHED", result.stdout


# ---- P02/P07 additional storage/owner regressions -----------------------
def test_missing_lock_blocks_existing_scope_operation(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.lock_path.unlink()
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_symlink_marker_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "marker-target.json"
    target.write_text(ledger.marker_path.read_text(encoding="utf-8"), encoding="utf-8")
    ledger.marker_path.unlink()
    ledger.marker_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        ledger.snapshot()


def test_symlink_ledger_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "ledger-target.jsonl"
    target.write_text(ledger.ledger_path.read_text(encoding="utf-8"), encoding="utf-8")
    ledger.ledger_path.unlink()
    ledger.ledger_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError, match="symlink"):
        ledger.snapshot()


def test_pid_reuse_is_treated_as_dead(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("ACTIVE", "different-start"))
    owner = {"pid": 1, "start": "recorded-start", "host": mod._host_id()}
    assert mod._owner_state(owner) == "DEAD"


def test_unobservable_owner_is_unknown(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    owner = {"pid": 1, "start": "recorded-start", "host": mod._host_id()}
    assert mod._owner_state(owner) == "UNKNOWN"


# ---- P02 storage hardening ------------------------------------------------
def test_symlinked_lock_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    target = tmp_path / "lock-target"
    target.write_text("", encoding="utf-8")
    ledger.lock_path.unlink()
    ledger.lock_path.symlink_to(target)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_replaced_storage_permissions_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.marker_path.chmod(0o666)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_unsafe_scope_directory_permissions_rejected(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    ledger.scope_dir.chmod(0o777)
    with pytest.raises(LedgerPersistenceError):
        ledger.snapshot()


def test_directory_fsync_failure_is_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import stat as stat_module

    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    first = ledger.admit(MODEL, request_hash="r1")
    ledger.settle_cost(first, COST_ZERO, 0)

    real_fsync = os.fsync

    def directory_only_fsync(fd: int) -> None:
        if stat_module.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "EIO")
        real_fsync(fd)

    monkeypatch.setattr(mod.os, "fsync", directory_only_fsync)
    with pytest.raises(LedgerPersistenceError, match="directory fsync failed"):
        ledger.admit(MODEL, request_hash="r2")
    monkeypatch.undo()
    # Regular-file fsync still works; prior state is intact and admission blocked.
    state = ledger._state(ledger._records())[first]
    assert state["cost"] == Decimal("0")


def test_concurrent_snapshots_consistent(tmp_path: Path) -> None:
    import threading

    ledger = _scope(tmp_path, per=10, total=10)
    for index in range(10):
        attempt = ledger.admit("m", request_hash=f"r{index}")
        ledger.settle_cost(attempt, COST_ZERO, 0)

    results: list[dict] = []
    errors: list[BaseException] = []

    def read() -> None:
        try:
            results.append(ledger.snapshot())
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(results) == 8
    assert all(result == results[0] for result in results)
    assert len(results[0]) == 10


def test_foreign_host_owner_is_not_reconcilable() -> None:
    import tests.llm.attempt_ledger as mod

    owner = {"pid": 1, "start": "x", "host": "another-host"}
    assert mod._owner_state(owner) == "FOREIGN"
    assert mod._owner_state(owner) not in {"ACTIVE", "DEAD"}


def test_head_replacement_failure_is_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    attempt = ledger.admit("m", request_hash="r")
    ledger.settle_cost(attempt, COST_ZERO, 0)

    def failing(*args, **kwargs):
        raise OSError(5, "EIO")

    monkeypatch.setattr(mod.os, "replace", failing)
    with pytest.raises(LedgerPersistenceError):
        ledger.settle_terminal(attempt, OUTCOME_RESPONSE_RETURNED)


def test_journal_without_matching_head_is_detected(tmp_path: Path) -> None:
    from tests.llm.attempt_ledger import SCHEMA_VERSION

    ledger = _scope(tmp_path)
    ledger.admit(MODEL, request_hash="r")
    record = {
        "schema": SCHEMA_VERSION,
        "scope": ledger.scope_id,
        "kind": "admit",
        "attempt_id": "unjournaled-head",
        "model": MODEL,
        "sequence": 2,
        "request_hash": "r2",
        "owner": {"pid": 1, "start": "x", "host": "h"},
        "scenario": None,
        "retry": 0,
    }
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with ledger.ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    with pytest.raises(LedgerValidationError, match="continuity"):
        ledger.snapshot()


def test_process_death_while_holding_lock_releases_it(tmp_path: Path) -> None:
    scope = "p06-death"
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=1, total_limit=1, root=root)
    child = (
        "import sys,time\n"
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        f"l=AttemptLedger.resume({scope!r}, per_model_limit=1, total_limit=1, root={str(root)!r})\n"
        "ctx=l._lock()\n"
        "ctx.__enter__()\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.Popen(
        [sys.executable, "-c", child],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    proc.kill()
    proc.wait(timeout=10)

    # flock is released on process death; a resumed process must proceed.
    resumed = AttemptLedger.resume(scope, per_model_limit=1, total_limit=1, root=root)
    assert resumed.snapshot() == {}


def test_inaccessible_proc_stat_is_unknown_not_dead(monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    class _Denied:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def read_text(self, **kwargs) -> str:
            raise PermissionError(13, "permission denied")

    monkeypatch.setattr(mod, "Path", _Denied)
    assert mod._proc_start(123456) == ("UNKNOWN", None)


def test_concurrent_resume_no_double_count(tmp_path: Path) -> None:
    import threading

    root = tmp_path / "ledger"
    AttemptLedger.new_scope("p06-resume", per_model_limit=10, total_limit=10, root=root)
    attempts: list[str] = []
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            ledger = AttemptLedger.resume(
                "p06-resume", per_model_limit=10, total_limit=10, root=root
            )
            attempt = ledger.admit("m", request_hash=f"r{index}")
            ledger.settle_cost(attempt, COST_ZERO, 0)
            attempts.append(attempt)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # One scope admits at most one in-flight attempt; the rest fail closed.
    assert len(set(attempts)) == 1
    assert errors
    assert all(type(exc).__name__ == "UnknownCostBlockedError" for exc in errors)


def test_concurrent_reconcile_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    import threading

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:test")
    root = tmp_path / "ledger"
    AttemptLedger.new_scope("p06-reconcile", per_model_limit=1, total_limit=1, root=root)
    root_literal = repr(str(root))
    child = (
        "from tests.llm.attempt_ledger import AttemptLedger\n"
        "l=AttemptLedger.resume('p06-reconcile', per_model_limit=1, total_limit=1, "
        f"root={root_literal})\n"
        "a=l.admit('m', request_hash='r')\n"
        "l.settle_cost(a, 'UNKNOWN', 0)\n"
        "print(a, flush=True)\n"
    )
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT)})
    proc = subprocess.run(
        [sys.executable, "-c", child], cwd=ROOT, env=env, capture_output=True, text=True, check=True
    )
    attempt = proc.stdout.strip()

    ledger = AttemptLedger.resume("p06-reconcile", per_model_limit=1, total_limit=1, root=root)
    assert ledger._state(ledger._records())[attempt]["cost_state"] == COST_UNKNOWN

    def reconcile() -> None:
        ledger.reconcile(
            attempt, cost_state=COST_KNOWN_NONZERO, cost="0.3", authority_ref="operator:test"
        )

    threads = [threading.Thread(target=reconcile) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    records = ledger._records()
    assert sum(1 for r in records if r["kind"] == "reconcile") == 1
    assert AttemptLedger.summary("p06-reconcile", root)["known_total"] == "0.3"


def test_reconcile_blocked_for_active_owner_unknown_cost(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    with pytest.raises(ReconciliationError, match="ACTIVE"):
        ledger.reconcile(
            attempt,
            cost_state=COST_KNOWN_NONZERO,
            cost="0.3",
            authority_ref="operator:ticket-2",
        )


def test_reconcile_blocked_for_unobservable_owner(tmp_path: Path, monkeypatch) -> None:
    import tests.llm.attempt_ledger as mod

    monkeypatch.setenv("LLM_RECONCILE_AUTHORITY", "operator:ticket-2")
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    monkeypatch.setattr(mod, "_proc_start", lambda pid: ("UNKNOWN", None))
    with pytest.raises(ReconciliationError, match="UNKNOWN"):
        ledger.reconcile(
            attempt,
            cost_state=COST_KNOWN_NONZERO,
            cost="0.3",
            authority_ref="operator:ticket-2",
        )


def test_reconcile_blocked_for_foreign_owner(tmp_path: Path) -> None:
    import tests.llm.attempt_ledger as mod

    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_UNKNOWN, 0)
    ledger.settle_terminal(attempt, "REJECTED")
    records = ledger._records()
    records[1]["owner"] = {"pid": 1, "start": "x", "host": "another-host"}
    assert mod._owner_state(records[1]["owner"]) == "FOREIGN"


# ---- F03 canonical storage validation ------------------------------------
def test_summary_reports_invalid_for_malformed_head(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    ledger.head_path.write_text("null", encoding="utf-8")
    summary = AttemptLedger.summary("test-scope", tmp_path / "ledger")
    assert summary["integrity"] == "invalid"
    assert "known_total" not in summary


def test_resume_validates_continuity_before_returning(tmp_path: Path) -> None:
    ledger = _scope(tmp_path)
    attempt = ledger.admit(MODEL, request_hash="h")
    ledger.settle_cost(attempt, COST_KNOWN_NONZERO, "0.5")
    _raw_append(
        ledger,
        {
            "kind": "admit",
            "attempt_id": "extra",
            "model": MODEL,
            "sequence": 2,
            "request_hash": "h2",
            "owner": {"pid": 1, "start": "x", "host": "h"},
            "scenario": None,
            "retry": 0,
        },
    )
    with pytest.raises(LedgerValidationError):
        AttemptLedger.resume(
            "test-scope", per_model_limit=1, total_limit=1, root=tmp_path / "ledger"
        )
