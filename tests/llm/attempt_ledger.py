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

import errno
import hashlib
import json
import os
import re
import socket
import stat as stat_module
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
# Single shared contract: every reason_kind a write path may persist and every
# value replay accepts. Diagnostic text never carries transition authority.
_UNRESOLVED_REASON_KINDS = frozenset(
    {"generic", "unknown_cost", "ambiguous_transport", "cost_conflict", "outcome_conflict"}
)
_NON_CONFLICT_REASON_KINDS = _UNRESOLVED_REASON_KINDS - {"cost_conflict", "outcome_conflict"}
_MAX_COST = Decimal("1000000")
_MAX_COST_STR = 64
_MAX_SCALE = 12
_MAX_EXPONENT = 6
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
        if not text or len(text) > _MAX_COST_STR:
            return None
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
    else:
        return None
    if not number.is_finite() or number < 0 or number > _MAX_COST:
        return None
    tup = number.as_tuple()
    exponent = tup.exponent
    if not isinstance(exponent, int) or exponent < -_MAX_SCALE or exponent > _MAX_EXPONENT:
        return None
    if len(tup.digits) > 24:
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


def _host_id() -> str:
    return hashlib.sha256(socket.gethostname().encode("utf-8")).hexdigest()[:16]


def _procfs_available() -> bool:
    return Path("/proc/self/stat").exists()


def _pid_namespace() -> str | None:
    """Return the observer's PID-namespace identity (Linux ns inode)."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _proc_start(pid: int) -> tuple[str, str | None]:
    """Return (state, starttime); state is ACTIVE, DEAD or UNKNOWN.

    A missing /proc/<pid>/stat proves death only when procfs itself is readable.
    Without procfs the observation is UNKNOWN, never abandonment.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return ("DEAD" if _procfs_available() else "UNKNOWN"), None
    except PermissionError:
        return "UNKNOWN", None
    except OSError:
        return "UNKNOWN", None
    try:
        return "ACTIVE", raw[raw.rindex(")") + 2 :].split()[19]
    except (ValueError, IndexError):
        return "UNKNOWN", None


def _marker_lock_id(marker: dict[str, Any]) -> str:
    """Return the required lock authority identity from a scope marker."""
    lock_id = marker.get("lockId")
    if not isinstance(lock_id, str) or not lock_id:
        raise LedgerValidationError(
            "scope marker has no required lock authority identity; legacy history "
            "without lockId is unsupported and is never migrated implicitly"
        )
    return lock_id


def _owner_record() -> dict[str, Any]:
    pid = os.getpid()
    _state, start = _proc_start(pid)
    return {
        "pid": pid,
        "start": start or "",
        "host": _host_id(),
        "ns": _pid_namespace(),
    }


def _owner_state(owner: object) -> str:
    """Classify an attempt owner: ACTIVE, DEAD, UNKNOWN or FOREIGN.

    Only DEAD is proof of abandonment, and only inside a comparable process
    view: the recorded owner must carry the observer's PID namespace, and
    procfs must be readable. Legacy records without a namespace, foreign
    hosts, foreign namespaces and unobservable procfs are UNKNOWN/FOREIGN and
    never authorize recovery.
    """
    if not isinstance(owner, dict):
        return "UNKNOWN"
    if owner.get("host") != _host_id():
        return "FOREIGN"
    recorded_ns = owner.get("ns")
    if not isinstance(recorded_ns, str) or not recorded_ns:
        # Legacy owner record without process-view identity: no comparable
        # namespace proof, therefore never DEAD by absence of the PID.
        return "UNKNOWN"
    current_ns = _pid_namespace()
    if current_ns is None or recorded_ns != current_ns:
        # The observer cannot see the owner's namespace: absence of a PID
        # entry proves nothing about that foreign view.
        return "FOREIGN"
    pid = owner.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return "UNKNOWN"
    state, start = _proc_start(pid)
    if state == "DEAD":
        return "DEAD"
    if state != "ACTIVE" or start is None:
        return "UNKNOWN"
    recorded = owner.get("start")
    if not isinstance(recorded, str) or not recorded:
        return "UNKNOWN"
    return "ACTIVE" if start == recorded else "DEAD"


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
        self.head_path = self.scope_dir / "head.json"
        self.lock_path = self.scope_dir / "ledger.lock"
        self._fault = fault_hook
        self._limits: tuple[Decimal, Decimal] | None = None
        self._ledger_id: str | None = None
        # Authority lock identity bound to the scope marker. A replaced lock
        # file (even a valid-looking regular file) cannot become a second
        # authority for the same scope.
        self._lock_id: str | None = None
        self._persisted_limits: tuple[Decimal, Decimal] | None = None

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
        ledger._lock_id = uuid.uuid4().hex
        with ledger._lock(create=True):
            if ledger.marker_path.exists() or ledger.ledger_path.exists():
                raise ScopeExistsError(f"budget scope already exists: {ledger.scope_id}")
            ledger._validate_storage()
            try:
                with ledger.lock_path.open("w", encoding="utf-8") as handle:
                    handle.write(ledger._lock_id + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise LedgerPersistenceError(f"cannot persist lock identity: {exc}") from exc
            ledger_id = uuid.uuid4().hex
            try:
                with ledger.ledger_path.open("x", encoding="utf-8") as handle:
                    header = {
                        "schema": SCHEMA_VERSION,
                        "scope": ledger.scope_id,
                        "kind": "header",
                        "ledgerId": ledger_id,
                        "attempt_id": "header",
                    }
                    handle.write(json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise LedgerPersistenceError(f"cannot persist ledger header: {exc}") from exc
            ledger._write_marker(
                {
                    "schema": SCHEMA_VERSION,
                    "scope": ledger.scope_id,
                    "ledgerId": ledger_id,
                    "lockId": ledger._lock_id,
                    "perModelLimit": _canonical_cost(per_model),
                    "totalLimit": _canonical_cost(total),
                }
            )
            ledger._write_head(0, hashlib.sha256(ledger.ledger_path.read_bytes()).hexdigest())
            ledger._limits = (per_model, total)
            ledger._persisted_limits = (per_model, total)
            ledger._ledger_id = ledger_id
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
        ledger._validate_storage()
        marker = ledger._read_marker()
        if marker["scope"] != ledger.scope_id:
            raise LedgerValidationError("scope marker identity does not match the scope")
        ledger_id = marker.get("ledgerId")
        if not isinstance(ledger_id, str) or not ledger_id:
            raise LedgerValidationError("scope marker has no ledger identity")
        ledger._lock_id = _marker_lock_id(marker)
        if not ledger.ledger_path.exists():
            raise LedgerValidationError(
                "ledger history is missing for an existing scope; "
                "refusing to treat it as zero spend"
            )
        if not ledger.lock_path.exists():
            raise LedgerValidationError("scope lock identity is missing")
        if not ledger.head_path.exists():
            raise LedgerValidationError("ledger continuity head is missing")
        # Journal/head continuity is read under the scope lock so a concurrent
        # writer can never present a torn history to a resuming process.
        with ledger._lock():
            records = _read_records(ledger.ledger_path)
            header = records[0] if records else None
            if (
                not isinstance(header, dict)
                or header.get("kind") != "header"
                or header.get("ledgerId") != ledger_id
                or header.get("scope") != ledger.scope_id
                or header.get("schema") != SCHEMA_VERSION
            ):
                raise LedgerValidationError(
                    "ledger history does not match the scope marker; refusing to resume"
                )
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
            ledger._persisted_limits = (stored_per_model, stored_total)
            ledger._ledger_id = ledger_id
            # A successful RESUME must already carry validated continuity: head
            # sequence/digest and every persisted record transition are checked
            # here, never lazily on first use.
            head = ledger._read_head()
            actual = hashlib.sha256(ledger.ledger_path.read_bytes()).hexdigest()
            if head["digest"] != actual or head["seq"] != len(records) - 1:
                raise LedgerValidationError("ledger history continuity violated")
            ledger._state(records)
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

    @staticmethod
    def _check_owned_private(path: Path, *, directory: bool) -> None:
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot inspect ledger storage: {exc}") from exc
        if stat_module.S_ISLNK(info.st_mode):
            raise LedgerPersistenceError(f"ledger storage must not be a symlink: {path}")
        if directory and not stat_module.S_ISDIR(info.st_mode):
            raise LedgerPersistenceError(f"ledger storage must be a directory: {path}")
        if not directory and not stat_module.S_ISREG(info.st_mode):
            raise LedgerPersistenceError(f"ledger storage must be a regular file: {path}")
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise LedgerPersistenceError(
                f"ledger storage must be owned by the current user: {path}"
            )
        if info.st_mode & 0o022:
            raise LedgerPersistenceError(f"ledger storage must not be group/world writable: {path}")

    def _check_ancestors(self) -> None:
        """Reject an authority directory reachable through unsafe ancestors.

        Every existing ancestor must be a directory that cannot be freely
        modified by other users: group/world-writable ancestors are accepted
        only when sticky (e.g. /tmp, where our own entries cannot be replaced
        by others). Trusted-operator manipulation of the whole filesystem is
        outside the supported threat model.
        """
        for parent in self.scope_dir.parents:
            try:
                info = os.lstat(parent)
            except OSError:
                continue
            if not stat_module.S_ISDIR(info.st_mode):
                raise LedgerPersistenceError(f"ledger ancestor is not a directory: {parent}")
            if info.st_mode & 0o022 and not (info.st_mode & stat_module.S_ISVTX):
                raise LedgerPersistenceError(
                    f"ledger storage ancestor is group/world writable without sticky bit: {parent}"
                )

    def _validate_storage(self) -> None:
        self._check_ancestors()
        if self.root.exists():
            self._check_owned_private(self.root, directory=True)
        self._check_owned_private(self.scope_dir, directory=True)
        for path in (self.marker_path, self.ledger_path, self.head_path, self.lock_path):
            if path.exists() or path.is_symlink():
                self._check_owned_private(path, directory=False)

    def _ensure_dir(self) -> None:
        try:
            self.scope_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover
            raise LedgerPersistenceError(f"cannot create ledger scope directory: {exc}") from exc

    @contextmanager
    def _lock(self, *, create: bool = False):
        if fcntl is None:  # pragma: no cover
            raise LedgerPersistenceError("durable ledger requires POSIX flock support")
        self._ensure_dir()
        self._validate_storage()
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot open ledger lock: {exc}") from exc
        try:
            opened = os.fstat(fd)
            on_disk = os.lstat(self.lock_path)
            if (opened.st_dev, opened.st_ino) != (on_disk.st_dev, on_disk.st_ino):
                raise LedgerPersistenceError(
                    "ledger lock identity changed while opening; refusing to serialize on it"
                )
            handle = os.fdopen(fd, "a+", encoding="utf-8")
        except OSError as exc:
            os.close(fd)
            raise LedgerPersistenceError(f"cannot open ledger lock: {exc}") from exc
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            # The lock file may have been replaced while waiting for the
            # previous holder; the held description must still be the current
            # authority file.
            opened = os.fstat(handle.fileno())
            on_disk = os.lstat(self.lock_path)
            if (opened.st_dev, opened.st_ino) != (on_disk.st_dev, on_disk.st_ino):
                raise LedgerPersistenceError("ledger lock identity changed while waiting for flock")
            if self._lock_id is not None and not create:
                handle.seek(0)
                observed = handle.read().strip()
                if observed != self._lock_id:
                    raise LedgerPersistenceError(
                        "ledger lock authority identity mismatch; "
                        "a replaced lock file cannot authorize this scope"
                    )
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _fsync_dir(self) -> None:
        try:
            dir_fd = os.open(self.scope_dir, os.O_RDONLY)
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot open ledger scope directory: {exc}") from exc
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno not in {errno.EINVAL, errno.ENOTSUP}:
                raise LedgerPersistenceError(f"directory fsync failed: {exc}") from exc
        finally:
            os.close(dir_fd)

    def _write_head(self, seq: int, digest: str) -> None:
        tmp = self.head_path.with_suffix(".json.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump({"schema": SCHEMA_VERSION, "seq": seq, "digest": digest}, handle)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.head_path)
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot persist ledger head: {exc}") from exc
        self._fsync_dir()

    def _read_head(self) -> dict[str, Any]:
        try:
            head = json.loads(self.head_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise LedgerValidationError(f"ledger head is missing: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LedgerValidationError(f"ledger head is invalid: {exc}") from exc
        if (
            not isinstance(head, dict)
            or head.get("schema") != SCHEMA_VERSION
            or not isinstance(head.get("seq"), int)
            or not isinstance(head.get("digest"), str)
        ):
            raise LedgerValidationError("ledger head has an invalid shape")
        return head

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
        _require_str(marker, "ledgerId")
        _require_str(marker, "perModelLimit")
        _require_str(marker, "totalLimit")
        return marker

    def _append(self, record: dict[str, Any]) -> None:
        if self._fault is not None:
            self._fault("before_append")
        full = {"schema": SCHEMA_VERSION, "scope": self.scope_id, **record}
        line = json.dumps(full, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        try:
            fd = os.open(self.ledger_path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError as exc:
            raise LedgerPersistenceError("refusing to recreate a missing journal") from exc
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot open ledger journal: {exc}") from exc
        try:
            opened = os.fstat(fd)
            on_disk = os.lstat(self.ledger_path)
            if (opened.st_dev, opened.st_ino) != (on_disk.st_dev, on_disk.st_ino):
                raise LedgerPersistenceError(
                    "ledger journal identity changed while opening; refusing to append"
                )
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise LedgerPersistenceError(f"cannot persist ledger record: {exc}") from exc
        head = self._read_head()
        self._write_head(head["seq"] + 1, hashlib.sha256(self.ledger_path.read_bytes()).hexdigest())
        self._fsync_dir()

    def _records(self) -> list[dict[str, Any]]:
        self._validate_storage()
        if not self.marker_path.exists():
            raise LedgerValidationError("scope marker is missing for the running handle")
        marker = self._read_marker()
        if marker["scope"] != self.scope_id or marker.get("ledgerId") != self._ledger_id:
            raise LedgerValidationError("scope marker identity changed under the running handle")
        if _marker_lock_id(marker) != self._lock_id:
            raise LedgerValidationError(
                "scope marker lock identity changed under the running handle"
            )
        if self._persisted_limits is not None:
            persisted = (
                _decimal(marker["perModelLimit"]),
                _decimal(marker["totalLimit"]),
            )
            if persisted != self._persisted_limits:
                raise LedgerValidationError(
                    "scope marker persisted limits changed under the running handle"
                )
        if not self.ledger_path.exists():
            raise LedgerValidationError("ledger history is missing for an existing scope")
        records = _read_records(self.ledger_path)
        if not records:
            raise LedgerValidationError("ledger history is empty for an existing scope")
        header = records[0]
        if (
            not isinstance(header, dict)
            or header.get("kind") != "header"
            or header.get("ledgerId") != self._ledger_id
            or header.get("scope") != self.scope_id
            or header.get("schema") != SCHEMA_VERSION
        ):
            raise LedgerValidationError("ledger header does not match the scope marker")
        head = self._read_head()
        actual = hashlib.sha256(self.ledger_path.read_bytes()).hexdigest()
        if head["digest"] != actual or head["seq"] != len(records) - 1:
            raise LedgerValidationError("ledger history continuity violated")
        return records

    def _state(self, records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        attempts: dict[str, dict[str, Any]] = {}
        for record in records:
            if record.get("schema") != SCHEMA_VERSION:
                raise LedgerValidationError("ledger record has an unsupported schema")
            if record.get("scope") != self.scope_id:
                raise LedgerValidationError("ledger record belongs to a foreign scope")
            kind = record.get("kind")
            if kind == "header":
                if self._ledger_id is not None and record.get("ledgerId") != self._ledger_id:
                    raise LedgerValidationError("ledger header identity does not match the marker")
                continue
            if kind not in _KINDS:
                raise LedgerValidationError(f"unknown ledger record kind: {kind!r}")
            attempt_id = _require_str(record, "attempt_id")
            if kind == "admit":
                if attempt_id in attempts:
                    raise LedgerValidationError(f"duplicate admission for {attempt_id}")
                owner = record.get("owner")
                attempts[attempt_id] = {
                    "model": _require_str(record, "model"),
                    "cost_state": None,
                    "cost": Decimal(0),
                    "outcome": None,
                    "unresolved": False,
                    "cost_conflict": False,
                    "outcome_conflict": False,
                    "reconciled": False,
                    "owner": owner if isinstance(owner, dict) else None,
                }
                continue
            state = attempts.get(attempt_id)
            if state is None:
                raise LedgerValidationError(f"orphan {kind} record for {attempt_id}")
            if kind == "cost":
                cost_state, amount = _require_cost(record)
                if state["reconciled"]:
                    continue
                if state["cost_state"] is not None:
                    if state["cost_state"] != cost_state or state["cost"] != amount:
                        state["cost_conflict"] = True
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
                    state["outcome_conflict"] = True
                    state["unresolved"] = True
                state["outcome"] = outcome
            elif kind == "unresolved":
                state["unresolved"] = True
                reason = str(record.get("reason") or "")
                reason_kind = record.get("reason_kind")
                if reason_kind is None:
                    # Legacy records carried no typed cause. Only the exact
                    # conflict phrases written by this schema's conflict
                    # branches are financial/outcome conflicts; ordinary
                    # unknown-cost diagnostics must never gain conflict force.
                    if reason.startswith("conflicting cost settlement"):
                        reason_kind = "cost_conflict"
                    elif reason.startswith("conflicting terminal outcome"):
                        reason_kind = "outcome_conflict"
                    else:
                        reason_kind = "generic"
                if reason_kind not in _UNRESOLVED_REASON_KINDS:
                    raise LedgerValidationError("unresolved record has an unsupported reason_kind")
                if reason_kind == "cost_conflict":
                    state["cost_conflict"] = True
                elif reason_kind == "outcome_conflict":
                    state["outcome_conflict"] = True
            elif kind == "reconcile":
                cost_state, amount = _require_cost(record)
                if cost_state == COST_UNKNOWN:
                    raise LedgerValidationError("reconcile must resolve to a known cost state")
                authority = record.get("authority_ref")
                if not isinstance(authority, str) or not _AUTHORITY_RE.match(authority):
                    raise LedgerValidationError("persisted reconcile has an invalid authority")
                if state["cost_conflict"]:
                    raise LedgerValidationError(
                        "persisted reconcile may not clear a financial cost conflict"
                    )
                if state["cost_state"] in (COST_ZERO, COST_KNOWN_NONZERO):
                    if state["cost_state"] == cost_state and state["cost"] == amount:
                        state["reconciled"] = True
                        state["outcome_conflict"] = False
                        state["unresolved"] = False
                        continue
                    # Replay must enforce the same known-cost immutability as the
                    # write API; a persisted record may not rewrite known spend.
                    raise LedgerValidationError(
                        "persisted reconcile would rewrite an already known cost"
                    )
                state["cost_state"] = cost_state
                state["cost"] = amount
                state["unresolved"] = False
                state["reconciled"] = True
        return attempts

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock():
            return self._state(self._records())

    def totals(self) -> dict[str, Any]:
        attempts = self.snapshot()
        per_model: dict[str, Decimal] = {}
        total = Decimal(0)
        unresolved = 0
        for state in attempts.values():
            if state["cost_state"] in (None, COST_UNKNOWN):
                unresolved += 1
                continue
            total += state["cost"]
            model = state["model"] or "unknown"
            per_model[model] = per_model.get(model, Decimal(0)) + state["cost"]
            if state["unresolved"]:
                unresolved += 1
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
        unsettled = [
            attempt_id for attempt_id, state in attempts.items() if state["cost_state"] is None
        ]
        unresolved = [
            attempt_id
            for attempt_id, state in attempts.items()
            if state["cost_state"] == COST_UNKNOWN or state["unresolved"]
        ]
        if unsettled or unresolved:
            active = [
                item for item in unsettled if _owner_state(attempts[item].get("owner")) == "ACTIVE"
            ]
            abandoned = [
                item for item in unsettled if _owner_state(attempts[item].get("owner")) == "DEAD"
            ]
            raise UnknownCostBlockedError(
                f"unsettled/unresolved attempt(s) block scope {self.scope_id}: "
                f"active={sorted(active)[:3]} abandoned={sorted(abandoned)[:3]} "
                f"unresolved={sorted(unresolved)[:3]}"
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
            head_path = scope_dir / "head.json"
            if not (ledger_path.exists() and marker_path.exists() and head_path.exists()):
                found.append(scope_dir.name)
                continue
            try:
                raw_marker = json.loads(marker_path.read_text(encoding="utf-8"))
                if (
                    not isinstance(raw_marker, dict)
                    or not isinstance(raw_marker.get("scope"), str)
                    or not raw_marker.get("scope")
                ):
                    found.append(scope_dir.name)
                    continue
                ledger = AttemptLedger(raw_marker["scope"], base)
                if ledger.scope_dir != scope_dir:
                    # The marker identity does not map to this directory: never
                    # read one scope's history under another scope's lock.
                    found.append(scope_dir.name)
                    continue
                ledger._lock_id = _marker_lock_id(raw_marker)
                ledger._ledger_id = raw_marker.get("ledgerId")
                with ledger._lock():
                    marker = json.loads(marker_path.read_text(encoding="utf-8"))
                    if _marker_lock_id(marker) != ledger._lock_id:
                        found.append(scope_dir.name)
                        continue
                    records = _read_records(ledger_path)
                    header = records[0] if records else None
                    if (
                        not isinstance(header, dict)
                        or header.get("kind") != "header"
                        or header.get("ledgerId") != marker.get("ledgerId")
                        or header.get("scope") != ledger.scope_id
                    ):
                        found.append(scope_dir.name)
                        continue
                    head = ledger._read_head()
                    digest = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
                    if head["digest"] != digest or head["seq"] != len(records) - 1:
                        found.append(scope_dir.name)
                        continue
                    ledger._ledger_id = marker.get("ledgerId")
                    state = ledger._state(records)
            except (OSError, ValueError, KeyError, TypeError, LedgerError):
                found.append(scope_dir.name)
                continue
            if any(
                item["unresolved"] or item["cost_state"] in (None, COST_UNKNOWN)
                for item in state.values()
            ):
                found.append(scope_dir.name)
        return found

    @classmethod
    def summary(cls, scope_id: str, root: str | Path | None = None) -> dict[str, Any]:
        """Return a sanitized, integrity-aware accounting summary.

        Missing history is ``unavailable`` and corrupt/rolled-back history is
        ``invalid``; neither is reported as zero spend.
        """
        try:
            ledger = cls(scope_id, root)
        except LedgerError as exc:
            return {"scope": scope_id, "integrity": "invalid", "reason": type(exc).__name__}
        try:
            if not (
                ledger.marker_path.exists()
                and ledger.ledger_path.exists()
                and ledger.head_path.exists()
                and ledger.lock_path.exists()
            ):
                return {"scope": scope_id, "integrity": "unavailable"}
            marker = ledger._read_marker()
            ledger._lock_id = _marker_lock_id(marker)
            ledger._ledger_id = marker.get("ledgerId")
            with ledger._lock():
                ledger._validate_storage()
                records = _read_records(ledger.ledger_path)
                marker = ledger._read_marker()
                if _marker_lock_id(marker) != ledger._lock_id:
                    return {"scope": scope_id, "integrity": "invalid"}
                header = records[0] if records else None
                if (
                    not isinstance(header, dict)
                    or header.get("kind") != "header"
                    or header.get("ledgerId") != marker.get("ledgerId")
                    or header.get("scope") != ledger.scope_id
                    or marker.get("scope") != ledger.scope_id
                ):
                    return {"scope": scope_id, "integrity": "invalid"}
                head = ledger._read_head()
                digest = hashlib.sha256(ledger.ledger_path.read_bytes()).hexdigest()
                if head["digest"] != digest or head["seq"] != len(records) - 1:
                    return {"scope": scope_id, "integrity": "invalid"}
                ledger._ledger_id = marker.get("ledgerId")
                attempts = ledger._state(records)
        except (OSError, ValueError, KeyError, LedgerError) as exc:
            return {"scope": scope_id, "integrity": "invalid", "reason": type(exc).__name__}
        total = Decimal(0)
        per_model: dict[str, Decimal] = {}
        unresolved = 0
        incomplete_outcomes = 0
        for state in attempts.values():
            if state["cost_state"] in (None, COST_UNKNOWN):
                unresolved += 1
                continue
            total += state["cost"]
            model = state["model"] or "unknown"
            per_model[model] = per_model.get(model, Decimal(0)) + state["cost"]
            if state["unresolved"]:
                unresolved += 1
            if state["outcome"] is None:
                incomplete_outcomes += 1
        return {
            "scope": scope_id,
            "integrity": "complete",
            "known_total": str(total),
            "per_model": {key: str(value) for key, value in per_model.items()},
            "unresolved": unresolved,
            # Financially settled attempts whose terminal outcome was never
            # settled: known spend is preserved, outcome completeness is not.
            "incomplete_outcomes": incomplete_outcomes,
            "attempts": len(attempts),
        }

    def admit(
        self,
        model: str,
        *,
        request_hash: str,
        scenario_id: str | None = None,
        retry_index: int = 0,
    ) -> str:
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
                    "owner": _owner_record(),
                    "scenario": scenario_id if isinstance(scenario_id, str) else None,
                    "retry": int(retry_index),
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
                        "reason_kind": "cost_conflict",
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
                        "reason_kind": "outcome_conflict",
                    }
                )
                raise LedgerConflictError(f"conflicting terminal outcome for {attempt_id}")
            if self._fault is not None:
                self._fault("before_terminal")
            self._append({"kind": "terminal", "attempt_id": attempt_id, "outcome": outcome})

    def mark_unresolved(
        self,
        attempt_id: str,
        reason: str,
        *,
        reason_kind: str = "generic",
    ) -> None:
        if reason_kind not in _NON_CONFLICT_REASON_KINDS:
            raise LedgerValidationError("unsupported unresolved reason_kind")
        with self._lock():
            if attempt_id not in self._state(self._records()):
                raise LedgerValidationError(f"unknown attempt_id: {attempt_id}")
            self._append(
                {
                    "kind": "unresolved",
                    "attempt_id": attempt_id,
                    "reason": reason[:200],
                    "reason_kind": reason_kind,
                }
            )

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
        if os.environ.get("LLM_RECONCILE_AUTHORITY") != authority_ref:
            raise ReconciliationError(
                "reconcile requires the operator authority environment value to match"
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
            owner_state = _owner_state(state.get("owner"))
            if state["cost_state"] in (COST_ZERO, COST_KNOWN_NONZERO):
                if state["cost_conflict"]:
                    raise ReconciliationError(
                        "a financial cost conflict requires documented operator review"
                    )
                # Known cost is immutable regardless of an outcome conflict.
                if state["cost_state"] == cost_state and state["cost"] == amount:
                    if state["outcome_conflict"]:
                        if owner_state != "DEAD":
                            raise ReconciliationError(
                                f"cannot resolve an outcome conflict while owner is {owner_state}"
                            )
                        # A qualified same-cost resolution may clear an unrelated
                        # outcome conflict without altering the observed charge.
                        self._append(
                            {
                                "kind": "reconcile",
                                "attempt_id": attempt_id,
                                "cost_state": cost_state,
                                "cost": _canonical_cost(amount),
                                "authority_ref": authority_ref,
                            }
                        )
                    return
                raise ReconciliationError(
                    "reconcile may not rewrite an already accounted known cost"
                )
            # A financial cost conflict can never be reconciled through any
            # cost_state branch; replay enforces the same guard.
            if state["cost_conflict"]:
                raise ReconciliationError(
                    "a financial cost conflict requires documented operator review"
                )
            # Any reconcile that changes accounting state mutates an abandoned
            # attempt and therefore requires a qualified DEAD owner. An
            # idempotent same-known-cost no-op (handled above) stays read-only
            # and safe regardless of owner liveness; a terminal outcome alone
            # never substitutes for owner authority.
            if owner_state != "DEAD":
                raise ReconciliationError(
                    f"cannot reconcile an attempt whose owner is {owner_state}"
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
