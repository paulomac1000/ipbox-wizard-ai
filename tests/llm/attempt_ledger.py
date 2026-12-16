"""Durable paid-attempt ledger and cross-process budget admission (Issue #13).

Canonical owner of two coupled concerns:

* a durable **physical attempt identity** for every paid transport call, created
  before the request can be sent; and
* **budget admission** that every process sharing a budget scope reads from the
  same durable ledger instead of process-local memory or file mtimes.

Storage is a per-scope append-only JSONL file guarded by an exclusive ``flock``
for each read-modify-append transaction. A scope exists only after an explicit
``new_scope`` marker is written; a process never invents a scope implicitly, so a
retry/resume cannot silently reset a budget. Cost is stored and compared as
``Decimal`` to keep budget boundaries exact.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

try:  # pragma: no cover - platform guard
    import fcntl
except ImportError:  # pragma: no cover - Windows without WSL is unsupported
    fcntl = None  # type: ignore[assignment]

SCHEMA_VERSION = 1
SCOPE_ENV = "LLM_BUDGET_SCOPE_ID"
LEDGER_ROOT_ENV = "LLM_ATTEMPT_LEDGER_ROOT"

COST_ZERO = "ZERO"
COST_KNOWN_NONZERO = "KNOWN_NONZERO"
COST_UNKNOWN = "UNKNOWN"
_COST_STATES = frozenset({COST_ZERO, COST_KNOWN_NONZERO, COST_UNKNOWN})

OUTCOME_REJECTED = "REJECTED"
OUTCOME_NOT_SENT = "NOT_SENT"
OUTCOME_RESPONSE_RETURNED = "RESPONSE_RETURNED"
_OUTCOMES = frozenset({OUTCOME_REJECTED, OUTCOME_NOT_SENT, OUTCOME_RESPONSE_RETURNED})

_KINDS = frozenset({"admit", "cost", "terminal", "unresolved", "reconcile"})
_MAX_COST = Decimal("1000000")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_AUTHORITY_RE = re.compile(r"^operator:[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

FaultHook = Callable[[str], None]


class LedgerError(RuntimeError):
    """Base class for durable-ledger failures."""


class LedgerPersistenceError(LedgerError):
    """A durable read/write failed; the caller must not send the request."""


class LedgerValidationError(LedgerError):
    """A persisted or supplied record violates the canonical ledger contract."""


class ScopeIdentityError(LedgerError):
    """The budget scope identity is missing or malformed."""


class ScopeNotFoundError(LedgerError):
    """Resume was requested for a scope that has no durable marker."""


class ScopeExistsError(LedgerError):
    """A new scope was requested for an identifier that already exists."""


class ScopeLimitError(LedgerError):
    """Resume tried to raise the persisted limits of an existing scope."""


class BudgetBlockedError(LedgerError):
    """The budget scope already reached its configured limit."""


class UnknownCostBlockedError(LedgerError):
    """An unresolved/unknown-cost attempt blocks further requests in the scope."""


class LedgerConflictError(LedgerError):
    """A conflicting settlement was supplied for an already-terminal attempt."""


class ReconciliationError(LedgerError):
    """A reconciliation is unauthorized or would rewrite known cost."""


def _decimal(value: object) -> Decimal | None:
    """Return a canonical non-negative finite Decimal, or ``None`` if invalid."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        number = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
    else:
        return None
    if not number.is_finite() or number < 0 or number > _MAX_COST:
        return None
    return number


def classify_cost(value: object) -> tuple[str, Decimal]:
    """Classify a wire ``usage.cost`` value into a cost state and Decimal amount."""
    number = _decimal(value)
    if number is None:
        return COST_UNKNOWN, Decimal(0)
    if number == 0:
        return COST_ZERO, Decimal(0)
    return COST_KNOWN_NONZERO, number


def _canonical_cost(number: Decimal) -> str:
    return format(number, "f")


def request_identity(payload: dict[str, Any]) -> str:
    """Return a bounded, non-reversible identity of the outbound payload."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _default_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "ipbox-wizard-ai" / "paid-attempts"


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
    """Return the canonical, explicit budget scope id (no implicit fallback)."""
    if value is None:
        value = os.environ.get(SCOPE_ENV)
    if value is None or not value.strip():
        raise ScopeIdentityError(f"paid runs require an explicit budget scope; set {SCOPE_ENV}")
    scope = value.strip()
    if not _SCOPE_RE.match(scope):
        raise ScopeIdentityError(f"{SCOPE_ENV} contains unsupported characters")
    return scope


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = path.read_bytes()
    except OSError as exc:  # pragma: no cover
        raise LedgerPersistenceError(f"cannot read ledger: {exc}") from exc
    if raw and not raw.endswith(b"\n"):
        raise LedgerPersistenceError(f"torn ledger append in {path}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerPersistenceError(f"ledger is not valid UTF-8: {exc}") from exc
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerPersistenceError(f"corrupt ledger record in {path}: {exc}") from exc
        if not isinstance(record, dict):
            raise LedgerValidationError("malformed ledger record")
        records.append(record)
    return records


def _require_str(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise LedgerValidationError(f"ledger field {key!r} must be a non-empty string")
    return value


def _require_cost(record: dict[str, Any]) -> tuple[str, Decimal]:
    state = record.get("cost_state")
    if state not in _COST_STATES:
        raise LedgerValidationError("ledger cost record has invalid cost_state")
    raw = record.get("cost")
    if not isinstance(raw, str):
        raise LedgerValidationError("ledger cost must be stored as a decimal string")
    amount = _decimal(raw)
    if amount is None:
        raise LedgerValidationError("ledger cost record has an invalid amount")
    if state == COST_ZERO and amount != 0:
        raise LedgerValidationError("ZERO cost must have amount 0")
    if state == COST_KNOWN_NONZERO and amount <= 0:
        raise LedgerValidationError("KNOWN_NONZERO cost must be positive")
    if state == COST_UNKNOWN and amount != 0:
        raise LedgerValidationError("UNKNOWN cost must not carry an amount")
    return state, amount


class AttemptLedger:
    """One durable ledger for a single, explicitly created budget scope."""

    def __init__(
        self,
        scope_id: str,
        root: str | Path | None = None,
        *,
        fault_hook: FaultHook | None = None,
    ) -> None:
        self.scope_id = resolve_scope_id(scope_id)
        self.root = resolve_ledger_root(root)
        digest = hashlib.sha256(self.scope_id.encode("utf-8")).hexdigest()[:16]
        self.scope_dir = self.root / digest
        self.ledger_path = self.scope_dir / "ledger.jsonl"
        self.marker_path = self.scope_dir / "scope.json"
        self.lock_path = self.scope_dir / "ledger.lock"
        self._fault = fault_hook
        self._limits: tuple[Decimal, Decimal] | None = None

    @classmethod
    def new_scope(
        cls,
        scope_id: str,
        *,
        per_model_limit: Decimal | float | str,
        total_limit: Decimal | float | str,
        root: str | Path | None = None,
        fault_hook: FaultHook | None = None,
    ) -> AttemptLedger:
        ledger = cls(scope_id, root, fault_hook=fault_hook)
        per_model = _decimal(per_model_limit)
        total = _decimal(total_limit)
        if per_model is None or per_model <= 0 or total is None or total <= 0:
            raise LedgerValidationError("scope limits must be finite positive numbers")
        ledger._ensure_dir()
        with ledger._lock():
            if ledger.marker_path.exists():
                raise ScopeExistsError(f"budget scope already exists: {ledger.scope_id}")
            ledger._write_marker(
                {
                    "schema": SCHEMA_VERSION,
                    "scope": ledger.scope_id,
                    "perModelLimit": _canonical_cost(per_model),
                    "totalLimit": _canonical_cost(total),
                }
            )
            ledger._limits = (per_model, total)
        return ledger

    @classmethod
    def resume(
        cls,
        scope_id: str,
        *,
        per_model_limit: Decimal | float | str,
        total_limit: Decimal | float | str,
        root: str | Path | None = None,
        fault_hook: FaultHook | None = None,
    ) -> AttemptLedger:
        ledger = cls(scope_id, root, fault_hook=fault_hook)
        per_model = _decimal(per_model_limit)
        total = _decimal(total_limit)
        if per_model is None or per_model <= 0 or total is None or total <= 0:
            raise LedgerValidationError("scope limits must be finite positive numbers")
        if not ledger.marker_path.exists():
            raise ScopeNotFoundError(
                f"budget scope {ledger.scope_id!r} has no durable history; "
                "create a new authorized scope instead of resuming"
            )
        marker = ledger._read_marker()
        stored_per_model = _decimal(marker["perModelLimit"])
        stored_total = _decimal(marker["totalLimit"])
        if stored_per_model is None or stored_total is None:
            raise LedgerValidationError("scope marker limits are invalid")
        if per_model > stored_per_model or total > stored_total:
            raise ScopeLimitError(
                "resume may not raise persisted budget limits; start a new scope "
                "for a new authorization"
            )
        ledger._limits = (per_model, total)
        return ledger

    @classmethod
    def from_environment(
        cls,
        *,
        per_model_limit: Decimal | float | str,
        total_limit: Decimal | float | str,
        root: str | Path | None = None,
        fault_hook: FaultHook | None = None,
    ) -> AttemptLedger:
        return cls.resume(
            resolve_scope_id(None),
            per_model_limit=per_model_limit,
            total_limit=total_limit,
            root=root,
            fault_hook=fault_hook,
        )

    def _ensure_dir(self) -> None:
        try:
            self.scope_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover
            raise LedgerPersistenceError(f"cannot create ledger scope directory: {exc}") from exc

    @contextmanager
    def _lock(self):
        if fcntl is None:  # pragma: no cover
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

    def _fsync_dir(self) -> None:
        try:
            dir_fd = os.open(self.scope_dir, os.O_RDONLY)
        except OSError:  # pragma: no cover
            return
        try:
            os.fsync(dir_fd)
        except OSError:  # pragma: no cover
            pass
        finally:
            os.close(dir_fd)

    def _write_marker(self, marker: dict[str, Any]) -> None:
        tmp = self.marker_path.with_suffix(".json.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump(marker, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.marker_path)
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot persist scope marker: {exc}") from exc
        self._fsync_dir()

    def _read_marker(self) -> dict[str, Any]:
        try:
            raw = self.marker_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot read scope marker: {exc}") from exc
        try:
            marker = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LedgerValidationError(f"scope marker is not valid JSON: {exc}") from exc
        if not isinstance(marker, dict) or marker.get("schema") != SCHEMA_VERSION:
            raise LedgerValidationError("scope marker has an unsupported schema")
        _require_str(marker, "scope")
        _require_str(marker, "perModelLimit")
        _require_str(marker, "totalLimit")
        return marker

    def _append(self, record: dict[str, Any]) -> None:
        if self._fault is not None:
            self._fault("before_append")
        full = {"schema": SCHEMA_VERSION, "scope": self.scope_id, **record}
        line = json.dumps(full, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        try:
            with self.ledger_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot persist ledger record: {exc}") from exc
        self._fsync_dir()

    def _records(self) -> list[dict[str, Any]]:
        return _read_records(self.ledger_path)

    def _state(self, records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        attempts: dict[str, dict[str, Any]] = {}
        for record in records:
            if record.get("schema") != SCHEMA_VERSION:
                raise LedgerValidationError("ledger record has an unsupported schema")
            if record.get("scope") != self.scope_id:
                raise LedgerValidationError("ledger record belongs to a foreign scope")
            kind = record.get("kind")
            if kind not in _KINDS:
                raise LedgerValidationError(f"unknown ledger record kind: {kind!r}")
            attempt_id = _require_str(record, "attempt_id")
            if kind == "admit":
                if attempt_id in attempts:
                    raise LedgerValidationError(f"duplicate admission for {attempt_id}")
                attempts[attempt_id] = {
                    "model": _require_str(record, "model"),
                    "cost_state": None,
                    "cost": Decimal(0),
                    "outcome": None,
                    "unresolved": False,
                }
                continue
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerValidationError(f"orphan {kind} record for {attempt_id}")
            if kind == "cost":
                cost_state, amount = _require_cost(record)
                if state["cost_state"] is not None:
                    if state["cost_state"] != cost_state or state["cost"] != amount:
                        state["unresolved"] = True
                    continue
                state["cost_state"] = cost_state
                state["cost"] = amount
            elif kind == "terminal":
                outcome = record.get("outcome")
                if outcome not in _OUTCOMES:
                    raise LedgerValidationError("terminal record has invalid outcome")
                if state["cost_state"] is None:
                    raise LedgerValidationError("terminal record precedes cost settlement")
                if state["outcome"] is not None and state["outcome"] != outcome:
                    state["unresolved"] = True
                state["outcome"] = outcome
            elif kind == "unresolved":
                state["unresolved"] = True
            elif kind == "reconcile":
                cost_state, amount = _require_cost(record)
                if cost_state == COST_UNKNOWN:
                    raise LedgerValidationError("reconcile must resolve to a known cost state")
                state["cost_state"] = cost_state
                state["cost"] = amount
                state["unresolved"] = False
        return attempts

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return self._state(self._records())

    def totals(self) -> dict[str, Any]:
        attempts = self.snapshot()
        per_model: dict[str, Decimal] = {}
        total = Decimal(0)
        unresolved = 0
        for state in attempts.values():
            if state["unresolved"] or state["cost_state"] in (None, COST_UNKNOWN):
                unresolved += 1
                continue
            total += state["cost"]
            model = state["model"] or "unknown"
            per_model[model] = per_model.get(model, Decimal(0)) + state["cost"]
        if total > _MAX_COST or any(value > _MAX_COST for value in per_model.values()):
            raise LedgerValidationError("ledger aggregate cost overflow")
        return {
            "scope": self.scope_id,
            "per_model": per_model,
            "total": total,
            "unresolved": unresolved,
            "attempts": len(attempts),
        }

    def _limits_or_raise(self) -> tuple[Decimal, Decimal]:
        if self._limits is None:
            marker = self._read_marker()
            per_model = _decimal(marker["perModelLimit"])
            total = _decimal(marker["totalLimit"])
            if per_model is None or total is None:
                raise LedgerValidationError("scope marker limits are invalid")
            self._limits = (per_model, total)
        return self._limits

    def _evaluate(self, attempts: dict[str, dict[str, Any]], model: str) -> None:
        per_model_limit, total_limit = self._limits_or_raise()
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
        model_cost = Decimal(0)
        total_cost = Decimal(0)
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

    def check_budget(self, model: str) -> None:
        with self._lock():
            self._evaluate(self._state(self._records()), model)

    def assert_qualified(self, model: str) -> None:
        attempts = self.snapshot()
        per_model_limit, total_limit = self._limits_or_raise()
        if any(
            state["unresolved"] or state["cost_state"] in (None, COST_UNKNOWN)
            for state in attempts.values()
        ):
            raise UnknownCostBlockedError(
                f"paid cost for scope {self.scope_id} could not be fully accounted"
            )
        model_cost = Decimal(0)
        total_cost = Decimal(0)
        for state in attempts.values():
            total_cost += state["cost"]
            if state["model"] == model:
                model_cost += state["cost"]
        if model_cost > per_model_limit:
            raise BudgetBlockedError(f"{model} paid ${model_cost:.6f} > per_model_limit")
        if total_cost > total_limit:
            raise BudgetBlockedError(f"total paid ${total_cost:.6f} > total_limit")

    @staticmethod
    def unresolved_scopes(root: str | Path | None = None) -> list[str]:
        base = resolve_ledger_root(root)
        if not base.exists():
            return []
        found: list[str] = []
        for scope_dir in sorted(base.iterdir()):
            if not scope_dir.is_dir():
                continue
            ledger_path = scope_dir / "ledger.jsonl"
            marker_path = scope_dir / "scope.json"
            if not ledger_path.exists() or not marker_path.exists():
                continue
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                state = AttemptLedger(marker["scope"], base)._state(_read_records(ledger_path))
            except (OSError, ValueError, KeyError, LedgerValidationError):
                found.append(scope_dir.name)
                continue
            if any(
                item["unresolved"] or item["cost_state"] in (None, COST_UNKNOWN)
                for item in state.values()
            ):
                found.append(scope_dir.name)
        return found

    def admit(self, model: str, *, request_hash: str) -> str:
        if not isinstance(model, str) or not model.strip():
            raise LedgerValidationError("model must be a non-empty string")
        with self._lock():
            self._evaluate(self._state(self._records()), model)
            if self._fault is not None:
                self._fault("before_admit")
            attempt_id = uuid.uuid4().hex
            sequence = sum(1 for record in self._records() if record["kind"] == "admit") + 1
            self._append(
                {
                    "kind": "admit",
                    "attempt_id": attempt_id,
                    "model": model,
                    "sequence": sequence,
                    "request_hash": request_hash,
                }
            )
            if self._fault is not None:
                self._fault("after_admit")
            return attempt_id

    def settle_cost(self, attempt_id: str, cost_state: str, cost: object) -> None:
        amount = _decimal(cost)
        if cost_state not in _COST_STATES or amount is None:
            raise LedgerValidationError("settle_cost requires a valid cost state and amount")
        if cost_state == COST_ZERO and amount != 0:
            raise LedgerValidationError("ZERO cost must have amount 0")
        if cost_state == COST_KNOWN_NONZERO and amount <= 0:
            raise LedgerValidationError("KNOWN_NONZERO cost must be positive")
        if cost_state == COST_UNKNOWN and amount != 0:
            raise LedgerValidationError("UNKNOWN cost must not carry an amount")
        with self._lock():
            attempts = self._state(self._records())
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerValidationError(f"unknown attempt_id: {attempt_id}")
            if state["cost_state"] is not None:
                if state["cost_state"] == cost_state and state["cost"] == amount:
                    return
                self._append(
                    {
                        "kind": "unresolved",
                        "attempt_id": attempt_id,
                        "reason": "conflicting cost settlement",
                    }
                )
                raise LedgerConflictError(f"conflicting cost settlement for {attempt_id}")
            if self._fault is not None:
                self._fault("before_settle_cost")
            self._append(
                {
                    "kind": "cost",
                    "attempt_id": attempt_id,
                    "cost_state": cost_state,
                    "cost": _canonical_cost(amount),
                }
            )
            if self._fault is not None:
                self._fault("after_settle_cost")

    def settle_terminal(self, attempt_id: str, outcome: str) -> None:
        if outcome not in _OUTCOMES:
            raise LedgerValidationError(f"invalid terminal outcome: {outcome}")
        with self._lock():
            attempts = self._state(self._records())
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerValidationError(f"unknown attempt_id: {attempt_id}")
            if state["cost_state"] is None:
                raise LedgerValidationError("cannot settle terminal outcome before cost")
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
                raise LedgerConflictError(f"conflicting terminal outcome for {attempt_id}")
            if self._fault is not None:
                self._fault("before_terminal")
            self._append({"kind": "terminal", "attempt_id": attempt_id, "outcome": outcome})

    def mark_unresolved(self, attempt_id: str, reason: str) -> None:
        with self._lock():
            if attempt_id not in self._state(self._records()):
                raise LedgerValidationError(f"unknown attempt_id: {attempt_id}")
            self._append({"kind": "unresolved", "attempt_id": attempt_id, "reason": reason[:200]})

    def reconcile(
        self,
        attempt_id: str,
        *,
        cost_state: str,
        cost: object,
        authority_ref: str,
    ) -> None:
        if not isinstance(authority_ref, str) or not _AUTHORITY_RE.match(authority_ref):
            raise ReconciliationError(
                "reconcile requires a qualified authority reference (operator:<token>)"
            )
        amount = _decimal(cost)
        if cost_state not in (COST_ZERO, COST_KNOWN_NONZERO) or amount is None:
            raise ReconciliationError("reconcile requires a valid known cost")
        if cost_state == COST_ZERO and amount != 0:
            raise ReconciliationError("ZERO reconcile must have amount 0")
        if cost_state == COST_KNOWN_NONZERO and amount <= 0:
            raise ReconciliationError("KNOWN_NONZERO reconcile must be positive")
        with self._lock():
            attempts = self._state(self._records())
            state = attempts.get(attempt_id)
            if state is None:
                raise ReconciliationError(f"unknown attempt_id: {attempt_id}")
            if state["cost_state"] is None:
                raise ReconciliationError("cannot reconcile an in-flight attempt")
            already_known = (
                state["cost_state"] in (COST_ZERO, COST_KNOWN_NONZERO) and not state["unresolved"]
            )
            if already_known:
                if state["cost_state"] == cost_state and state["cost"] == amount:
                    return
                raise ReconciliationError(
                    "reconcile may not rewrite an already accounted known cost"
                )
            self._append(
                {
                    "kind": "reconcile",
                    "attempt_id": attempt_id,
                    "cost_state": cost_state,
                    "cost": _canonical_cost(amount),
                    "authority_ref": authority_ref,
                }
            )

    def require_not_blocked(self) -> None:
        if self.totals()["unresolved"]:
            raise UnknownCostBlockedError(f"unresolved paid attempt(s) block scope {self.scope_id}")


__all__ = [
    "COST_KNOWN_NONZERO",
    "COST_UNKNOWN",
    "COST_ZERO",
    "LEDGER_ROOT_ENV",
    "OUTCOME_NOT_SENT",
    "OUTCOME_REJECTED",
    "OUTCOME_RESPONSE_RETURNED",
    "SCOPE_ENV",
    "AttemptLedger",
    "BudgetBlockedError",
    "LedgerConflictError",
    "LedgerError",
    "LedgerPersistenceError",
    "LedgerValidationError",
    "ReconciliationError",
    "ScopeExistsError",
    "ScopeIdentityError",
    "ScopeLimitError",
    "ScopeNotFoundError",
    "UnknownCostBlockedError",
    "classify_cost",
    "request_identity",
    "resolve_ledger_root",
    "resolve_scope_id",
]
