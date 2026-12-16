"""Durable paid-attempt ledger and cross-process budget admission (Issue #13).

This module is the canonical owner of two coupled concerns:

* a durable **physical attempt identity** for every paid transport call, created
  before the request can be sent; and
* **budget admission** that every process sharing a budget scope reads from the
  same durable ledger instead of process-local memory or file mtimes.

Storage is a per-scope append-only JSONL file guarded by an exclusive ``flock``
for each read-modify-append transaction. A scope directory is ``0700``; the
ledger is operational state and must never be committed or packaged.

Cost states are independent of execution outcomes:

* ``ZERO``          - the attempt is proven to have cost nothing;
* ``KNOWN_NONZERO`` - a finite positive cost was observed;
* ``UNKNOWN``       - cost is missing, malformed, or ambiguous; it blocks the
  scope until an explicit reconciliation is recorded.

Exactly-once logical accounting is guaranteed per ``attempt_id``: repeating an
identical settlement is idempotent, while a conflicting settlement is recorded as
unresolved and blocks the scope instead of silently double counting.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:  # pragma: no cover - platform guard
    import fcntl
except ImportError:  # pragma: no cover - Windows without WSL is unsupported
    fcntl = None  # type: ignore[assignment]

SCOPE_ENV = "LLM_BUDGET_SCOPE_ID"
LEDGER_ROOT_ENV = "LLM_ATTEMPT_LEDGER_ROOT"

COST_ZERO = "ZERO"
COST_KNOWN_NONZERO = "KNOWN_NONZERO"
COST_UNKNOWN = "UNKNOWN"
_COST_STATES = frozenset({COST_ZERO, COST_KNOWN_NONZERO, COST_UNKNOWN})


class LedgerError(RuntimeError):
    """Base class for durable-ledger failures."""


class LedgerPersistenceError(LedgerError):
    """A durable write failed; the caller must not send the request."""


class BudgetBlockedError(LedgerError):
    """The budget scope already reached its configured limit."""


class UnknownCostBlockedError(LedgerError):
    """An unresolved/unknown-cost attempt blocks further requests in the scope."""


class LedgerConflictError(LedgerError):
    """A conflicting settlement was supplied for an already-terminal attempt."""


def _finite_nonnegative(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def classify_cost(value: object) -> tuple[str, float]:
    """Classify a wire ``usage.cost`` value into a cost state and amount.

    Accepted wire types are JSON numbers (int/float). ``None``, booleans,
    strings, NaN/Infinity, negatives and other shapes are ``UNKNOWN``.
    """
    number = _finite_nonnegative(value)
    if number is None:
        return COST_UNKNOWN, 0.0
    if number == 0:
        return COST_ZERO, 0.0
    return COST_KNOWN_NONZERO, number


def request_identity(payload: dict[str, Any]) -> str:
    """Return a bounded, non-reversible identity of the outbound payload."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _default_root() -> Path:
    getuid = getattr(os, "getuid", None)
    scope = str(getuid()) if callable(getuid) else "user"
    return Path(tempfile.gettempdir()) / f"ipbox_llm_attempts_{scope}"


def resolve_ledger_root(value: str | Path | None) -> Path:
    if value is None:
        raw = os.environ.get(LEDGER_ROOT_ENV)
        candidate = Path(raw) if raw else _default_root()
    else:
        candidate = Path(value)
    if not str(candidate).strip():
        raise LedgerPersistenceError(f"{LEDGER_ROOT_ENV} must not be empty")
    return candidate.expanduser().resolve(strict=False)


def resolve_scope_id(value: str | None) -> str:
    """Return the canonical budget scope id.

    Durable cross-process accounting requires an explicit scope. Without one the
    ledger uses a per-process scope so single-process behaviour is unchanged and
    two unrelated runs never share (and silently reset) a durable budget.
    """
    if value is None:
        value = os.environ.get(SCOPE_ENV)
    if value is not None:
        if not value.strip():
            raise LedgerPersistenceError(f"{SCOPE_ENV} must not be empty")
        return value.strip()
    # No explicit durable scope: isolate this client instance so single-process
    # behaviour never leaks into an unrelated run. Durable cross-process
    # accounting requires an explicit LLM_BUDGET_SCOPE_ID.
    return f"local-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise LedgerPersistenceError(f"corrupt ledger record in {path}: {exc}") from exc
                if not isinstance(record, dict) or not isinstance(record.get("kind"), str):
                    raise LedgerPersistenceError("malformed ledger record")
                records.append(record)
    except OSError as exc:  # pragma: no cover - filesystem failure path
        raise LedgerPersistenceError(f"cannot read ledger: {exc}") from exc
    return records


class AttemptLedger:
    """One durable ledger for a single budget scope."""

    def __init__(self, scope_id: str, root: str | Path | None = None) -> None:
        self.scope_id = resolve_scope_id(scope_id)
        self.root = resolve_ledger_root(root)
        digest = hashlib.sha256(self.scope_id.encode("utf-8")).hexdigest()[:16]
        self.scope_dir = self.root / digest
        self.ledger_path = self.scope_dir / "ledger.jsonl"
        self.lock_path = self.scope_dir / "ledger.lock"

    @classmethod
    def from_environment(cls, *, root: str | Path | None = None) -> AttemptLedger:
        return cls(resolve_scope_id(None), root=root)

    # -- storage -----------------------------------------------------------
    def _ensure_dir(self) -> None:
        try:
            self.scope_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover - filesystem failure path
            raise LedgerPersistenceError(f"cannot create ledger scope directory: {exc}") from exc

    @contextmanager
    def _locked(self):
        if fcntl is None:  # pragma: no cover - platform guard
            raise LedgerPersistenceError("durable ledger requires POSIX flock support")
        self._ensure_dir()
        try:
            handle = self.lock_path.open("a+", encoding="utf-8")
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot open ledger lock: {exc}") from exc
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        try:
            with self.ledger_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot persist ledger record: {exc}") from exc
        try:
            dir_fd = os.open(self.scope_dir, os.O_RDONLY)
        except OSError:  # pragma: no cover - best effort directory durability
            return
        try:
            os.fsync(dir_fd)
        except OSError:  # pragma: no cover - platform dependent
            pass
        finally:
            os.close(dir_fd)

    def _records(self) -> list[dict[str, Any]]:
        return _read_records(self.ledger_path)

    # -- state -------------------------------------------------------------
    @staticmethod
    def _state(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        attempts: dict[str, dict[str, Any]] = {}
        for record in records:
            kind = record["kind"]
            attempt_id = record.get("attempt_id")
            if not isinstance(attempt_id, str):
                raise LedgerPersistenceError("ledger record has no attempt_id")
            state = attempts.setdefault(
                attempt_id,
                {
                    "model": None,
                    "cost_state": None,
                    "cost": 0.0,
                    "outcome": None,
                    "unresolved": False,
                },
            )
            if kind == "admit":
                state["model"] = record.get("model")
            elif kind == "cost":
                cost_state = record.get("cost_state")
                if cost_state not in _COST_STATES:
                    raise LedgerPersistenceError("ledger cost record has invalid cost_state")
                if state["cost_state"] is not None and state["cost_state"] != cost_state:
                    state["unresolved"] = True
                state["cost_state"] = cost_state
                state["cost"] = float(record.get("cost") or 0.0)
            elif kind == "terminal":
                outcome = record.get("outcome")
                if state["outcome"] is not None and state["outcome"] != outcome:
                    state["unresolved"] = True
                state["outcome"] = outcome
            elif kind == "unresolved":
                state["unresolved"] = True
            elif kind == "reconcile":
                cost_state = record.get("cost_state")
                if cost_state not in (COST_ZERO, COST_KNOWN_NONZERO):
                    raise LedgerPersistenceError("reconcile must resolve to a known cost state")
                state["cost_state"] = cost_state
                state["cost"] = float(record.get("cost") or 0.0)
                state["unresolved"] = False
            else:  # pragma: no cover - forward compatible guard
                raise LedgerPersistenceError(f"unknown ledger record kind: {kind}")
        return attempts

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return self._state(self._records())

    def totals(self) -> dict[str, Any]:
        attempts = self.snapshot()
        per_model: dict[str, float] = {}
        total = 0.0
        unresolved = 0
        for state in attempts.values():
            if state["unresolved"] or state["cost_state"] in (None, COST_UNKNOWN):
                unresolved += 1
                continue
            total += state["cost"]
            model = state["model"] or "unknown"
            per_model[model] = per_model.get(model, 0.0) + state["cost"]
        return {
            "scope": self.scope_id,
            "per_model": per_model,
            "total": total,
            "unresolved": unresolved,
            "attempts": len(attempts),
        }

    # -- public API --------------------------------------------------------
    def _evaluate(
        self,
        attempts: dict[str, dict[str, Any]],
        model: str,
        per_model_limit: float,
        total_limit: float,
    ) -> None:
        unresolved = [
            attempt_id
            for attempt_id, state in attempts.items()
            if state["unresolved"] or state["cost_state"] in (None, COST_UNKNOWN)
        ]
        if unresolved:
            raise UnknownCostBlockedError(
                f"unresolved paid attempt(s) block scope {self.scope_id}: "
                + ", ".join(sorted(unresolved)[:5])
            )
        model_cost = 0.0
        total_cost = 0.0
        for state in attempts.values():
            total_cost += state["cost"]
            if state["model"] == model:
                model_cost += state["cost"]
        if model_cost >= per_model_limit:
            raise BudgetBlockedError(
                f"paid cost limit reached for {model}: ${model_cost:.6f} / ${per_model_limit:.6f}"
            )
        if total_cost >= total_limit:
            raise BudgetBlockedError(
                f"total paid cost limit reached: ${total_cost:.6f} / ${total_limit:.6f}"
            )

    def check_budget(self, model: str, *, per_model_limit: float, total_limit: float) -> None:
        """Read-only budget/unresolved check (used by the recording orchestrator)."""
        with self._locked():
            self._evaluate(self._state(self._records()), model, per_model_limit, total_limit)

    @staticmethod
    def unresolved_scopes(root: str | Path | None = None) -> list[str]:
        """Return scope directory names under ``root`` that still hold unresolved attempts."""
        base = resolve_ledger_root(root)
        if not base.exists():
            return []
        found: list[str] = []
        for scope_dir in sorted(base.iterdir()):
            if not scope_dir.is_dir():
                continue
            ledger_path = scope_dir / "ledger.jsonl"
            if not ledger_path.exists():
                continue
            try:
                state = AttemptLedger._state(_read_records(ledger_path))
            except LedgerPersistenceError:
                found.append(scope_dir.name)
                continue
            if any(
                item["unresolved"] or item["cost_state"] in (None, COST_UNKNOWN)
                for item in state.values()
            ):
                found.append(scope_dir.name)
        return found

    def admit(
        self,
        model: str,
        *,
        per_model_limit: float,
        total_limit: float,
        request_hash: str,
    ) -> str:
        """Check budget and durably admit one physical attempt before sending.

        Admission and the pre-send record happen in one locked transaction so two
        processes cannot both observe headroom and both send.
        """
        with self._locked():
            attempts = self._state(self._records())
            self._evaluate(attempts, model, per_model_limit, total_limit)
            attempt_id = uuid.uuid4().hex
            sequence = sum(1 for r in self._records() if r["kind"] == "admit") + 1
            self._append(
                {
                    "kind": "admit",
                    "attempt_id": attempt_id,
                    "scope": self.scope_id,
                    "model": model,
                    "sequence": sequence,
                    "request_hash": request_hash,
                }
            )
            return attempt_id

    def settle_cost(self, attempt_id: str, cost_state: str, cost: float) -> None:
        if cost_state not in _COST_STATES:
            raise LedgerError(f"invalid cost_state: {cost_state}")
        with self._locked():
            attempts = self._state(self._records())
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerError(f"unknown attempt_id: {attempt_id}")
            if state["cost_state"] is not None:
                if state["cost_state"] == cost_state and math.isclose(state["cost"], cost):
                    return
                self._append(
                    {
                        "kind": "unresolved",
                        "attempt_id": attempt_id,
                        "reason": "conflicting cost settlement",
                    }
                )
                raise LedgerConflictError(
                    f"conflicting cost settlement for {attempt_id}: "
                    f"{state['cost_state']}/${state['cost']} vs {cost_state}/${cost}"
                )
            self._append(
                {"kind": "cost", "attempt_id": attempt_id, "cost_state": cost_state, "cost": cost}
            )

    def settle_terminal(self, attempt_id: str, outcome: str) -> None:
        with self._locked():
            attempts = self._state(self._records())
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerError(f"unknown attempt_id: {attempt_id}")
            if state["outcome"] is not None:
                if state["outcome"] == outcome:
                    return
                self._append(
                    {
                        "kind": "unresolved",
                        "attempt_id": attempt_id,
                        "reason": "conflicting terminal outcome",
                    }
                )
                raise LedgerConflictError(
                    f"conflicting terminal outcome for {attempt_id}: "
                    f"{state['outcome']} vs {outcome}"
                )
            self._append({"kind": "terminal", "attempt_id": attempt_id, "outcome": outcome})

    def mark_unresolved(self, attempt_id: str, reason: str) -> None:
        with self._locked():
            self._append({"kind": "unresolved", "attempt_id": attempt_id, "reason": reason})

    def reconcile(
        self, attempt_id: str, *, cost_state: str, cost: float, authority_ref: str
    ) -> None:
        """Resolve an unresolved attempt with authoritative observed cost."""
        if cost_state not in (COST_ZERO, COST_KNOWN_NONZERO):
            raise LedgerError("reconcile must supply a known cost state")
        if not authority_ref.strip():
            raise LedgerError("reconcile requires an authority reference")
        with self._locked():
            attempts = self._state(self._records())
            if attempt_id not in attempts:
                raise LedgerError(f"unknown attempt_id: {attempt_id}")
            self._append(
                {
                    "kind": "reconcile",
                    "attempt_id": attempt_id,
                    "cost_state": cost_state,
                    "cost": cost,
                    "authority_ref": authority_ref,
                }
            )

    def require_not_blocked(self) -> None:
        totals = self.totals()
        if totals["unresolved"]:
            raise UnknownCostBlockedError(f"unresolved paid attempt(s) block scope {self.scope_id}")


__all__ = [
    "COST_KNOWN_NONZERO",
    "COST_UNKNOWN",
    "COST_ZERO",
    "LEDGER_ROOT_ENV",
    "SCOPE_ENV",
    "AttemptLedger",
    "BudgetBlockedError",
    "LedgerConflictError",
    "LedgerError",
    "LedgerPersistenceError",
    "UnknownCostBlockedError",
    "classify_cost",
    "request_identity",
    "resolve_ledger_root",
    "resolve_scope_id",
]
