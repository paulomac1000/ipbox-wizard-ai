"""Transactional cassette generation publication (#14).

The accepted collection under the cassette root is published as one logical
unit with an explicit generation identity. A candidate is always staged
outside the accepted root, validated with the canonical validators, and
promoted through a recoverable commit protocol whose single commit point is
an atomic replace of the ``_generation.yaml`` marker file.

Guarantees (bounded, documented in docs/testing.md):

- application exceptions, write/rename failures, process interruption,
  stale/concurrent cooperating writers and readers on one local filesystem;
- readers never report a mixed generation as accepted: the marker binds a
  content digest and collection readers verify it;
- interrupted promotions are recovered from the persisted journal without
  guessing the commit outcome.

Not promised: protection against arbitrary trusted-operator filesystem
manipulation, power-loss durability, or distributed filesystem semantics.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml

GENERATION_SCHEMA: Final = "generation/v1"
GENERATION_MARKER_NAME: Final = "_generation.yaml"
JOURNAL_SCHEMA: Final = "publication-journal/1"
RECEIPT_SCHEMA: Final = "promotion-receipt/1"
PUBLICATION_KINDS: Final = ("ADOPT", "FIRST", "SINGLE_MODEL", "WHOLE_MATRIX")
LOCK_TIMEOUT_SECONDS: Final = 60.0
ALLOWED_ROOT_EXTRAS: Final = frozenset({GENERATION_MARKER_NAME, ".gitkeep"})

# Canonical relative path of the accepted collection inside a checkout. Used
# only for diagnostics and rollback guidance; storage roots come from
# scripts.vcr_paths.resolve_cassette_root.
DEFAULT_CASSETTES_RELATIVE: Final = Path("tests/llm/vcr/cassettes")


class GenerationError(RuntimeError):
    """Base class for typed publication/generation failures."""


class GenerationInvalidError(GenerationError):
    """The accepted root is present but not one identifiable generation."""


class StaleBaseError(GenerationError):
    """The accepted generation changed between validation and promotion."""


class CandidateChangedError(GenerationError):
    """Candidate bytes changed after validation (TOCTOU substitution)."""


class RecoveryRequiredError(GenerationError):
    """Persisted state cannot be qualified without operator recovery."""


class LockUnavailableError(GenerationError):
    """The cooperating-writer lock could not be acquired in time."""


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GenerationInfo:
    generation_id: str
    collection_digest: str
    base_generation_id: str | None
    complete: bool
    publication_kind: str
    published_at: str
    engine_source_hash: str
    models: tuple[str, ...]
    required_scenarios: int
    op_id: str


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def generation_id_for(
    *,
    collection_digest: str,
    base_generation_id: str | None,
    complete: bool,
    publication_kind: str,
    engine_source_hash: str,
    models: tuple[str, ...],
    required_scenarios: int,
) -> str:
    """Return the stable generation identity (timestamps excluded)."""
    payload = {
        "schema": GENERATION_SCHEMA,
        "collection_digest": collection_digest,
        "base_generation_id": base_generation_id,
        "complete": complete,
        "publication_kind": publication_kind,
        "engine_source_hash": engine_source_hash,
        "models": list(models),
        "required_scenarios": required_scenarios,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def material_entries(root: Path) -> list[Path]:
    """Return every material ``*.yaml`` file under the cassette root.

    The generation marker itself is root-level and excluded. Orphan and
    unexpected entries are deliberately included: the digest must cover every
    material byte in the root, not only the expected inventory.
    """
    if not root.is_dir():
        return []
    entries: list[Path] = []
    for child in sorted(root.iterdir()):
        if child.is_symlink() and child.is_dir():
            raise GenerationInvalidError(
                f"symlinked cassette-root directory is not supported: {child}"
            )
        if child.is_dir():
            entries.extend(sorted(child.glob("*.yaml")))
        elif child.is_file() and child.name not in ALLOWED_ROOT_EXTRAS:
            raise GenerationInvalidError(
                f"unexpected cassette root entry {child.name!r}; "
                "remove it or run recovery before publication"
            )
    return entries


def compute_collection_digest(root: Path) -> str:
    """Bind every material file (including orphans) plus its relative path."""
    digest = hashlib.sha256()
    for path in material_entries(root):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Marker read/verify
# ---------------------------------------------------------------------------


def marker_path(root: Path) -> Path:
    return root / GENERATION_MARKER_NAME


def read_generation(root: Path) -> GenerationInfo | None:
    """Return the accepted generation, or ``None`` for an explicit empty root.

    A root that contains material files without a valid marker is a typed
    invalid state (mid-promotion corruption or manual tampering) — never
    silently treated as "no collection yet".
    """
    if not root.is_dir():
        return None
    has_material = any(child.is_dir() and any(child.glob("*.yaml")) for child in root.iterdir())
    path = marker_path(root)
    if not path.exists():
        if has_material:
            raise GenerationInvalidError(
                f"cassette root {root} contains cassettes but no {GENERATION_MARKER_NAME}; "
                "run scripts/vcr_publication.py recover — this is never treated as "
                "'no matrix committed yet'"
            )
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise GenerationInvalidError(f"unreadable generation marker in {root}: {exc}") from exc
    if not isinstance(data, dict):
        raise GenerationInvalidError(f"generation marker in {root} must be a mapping")
    expected = {
        "schema",
        "generation_id",
        "collection_digest",
        "base_generation_id",
        "complete",
        "publication_kind",
        "published_at",
        "engine_source_hash",
        "models",
        "required_scenarios",
        "op_id",
    }
    missing = sorted(expected - set(data))
    extra = sorted(set(data) - expected)
    if missing or extra:
        raise GenerationInvalidError(
            f"generation marker fields mismatch; missing={missing}, extra={extra}"
        )
    if data["schema"] != GENERATION_SCHEMA:
        raise GenerationInvalidError(
            f"generation schema must equal {GENERATION_SCHEMA!r}, got {data['schema']!r}"
        )
    models = data["models"]
    if not isinstance(models, list) or not models:
        raise GenerationInvalidError("generation marker models must be a non-empty list")
    for key in ("generation_id", "collection_digest"):
        value = data[key]
        if not isinstance(value, str) or len(value) != 64:
            raise GenerationInvalidError(f"generation marker {key} must be a sha256 digest")
    if data["publication_kind"] not in PUBLICATION_KINDS:
        raise GenerationInvalidError(
            f"generation publication_kind must be one of {PUBLICATION_KINDS}"
        )
    if not isinstance(data["complete"], bool):
        raise GenerationInvalidError("generation marker complete must be a boolean")
    base = data["base_generation_id"]
    if base is not None and (not isinstance(base, str) or len(base) != 64):
        raise GenerationInvalidError(
            "generation marker base_generation_id must be a digest or null"
        )
    info = GenerationInfo(
        generation_id=str(data["generation_id"]),
        collection_digest=str(data["collection_digest"]),
        base_generation_id=base,
        complete=bool(data["complete"]),
        publication_kind=str(data["publication_kind"]),
        published_at=str(data["published_at"]),
        engine_source_hash=str(data["engine_source_hash"]),
        models=tuple(str(model) for model in models),
        required_scenarios=int(data["required_scenarios"]),
        op_id=str(data["op_id"]),
    )
    expected_id = generation_id_for(
        collection_digest=info.collection_digest,
        base_generation_id=info.base_generation_id,
        complete=info.complete,
        publication_kind=info.publication_kind,
        engine_source_hash=info.engine_source_hash,
        models=info.models,
        required_scenarios=info.required_scenarios,
    )
    if expected_id != info.generation_id:
        raise GenerationInvalidError(
            "generation marker identity does not match its declared fields "
            f"({info.generation_id[:12]} != {expected_id[:12]})"
        )
    return info


def verify_generation(root: Path) -> GenerationInfo:
    """Read the marker and recompute the content digest (accepted readers)."""
    info = read_generation(root)
    if info is None:
        raise GenerationInvalidError(f"cassette root {root} holds no accepted generation")
    actual = compute_collection_digest(root)
    if actual != info.collection_digest:
        raise GenerationInvalidError(
            f"accepted generation digest mismatch in {root} "
            f"({actual[:12]} != {info.collection_digest[:12]}); the tree is mixed or "
            "tampered — run scripts/vcr_publication.py recover"
        )
    return info


# ---------------------------------------------------------------------------
# Coordination area: locks, staging, journals
# ---------------------------------------------------------------------------


def default_coordination_root(cassettes_root: Path) -> Path:
    return cassettes_root.parent / ".vcr-publication"


def coordination_root_for(cassettes_root: Path, *, environ: dict[str, str] | None = None) -> Path:
    """Staging area for candidates, rollback copies and sidecars.

    ``VCR_STAGING_ROOT`` relocates ONLY this area. Journals, receipts and
    locks are authority for one accepted root and always live under the
    default coordination root of that root, so two writers with different
    staging overrides can never miss each other's interrupted transactions.
    """
    selected = (environ or os.environ).get("VCR_STAGING_ROOT")
    if selected:
        raw = selected.strip()
        if not raw:
            raise GenerationError("VCR_STAGING_ROOT must not be empty")
        return Path(raw).expanduser().resolve(strict=False)
    return default_coordination_root(cassettes_root).resolve(strict=False)


def _root_scope_id(accepted_root: Path) -> str:
    resolved = accepted_root.resolve(strict=False)
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]


def journals_dir_for(accepted_root: Path) -> Path:
    """Single-authority journal directory for exactly one accepted root.

    Journals are scoped by the resolved accepted root (one stable scope id,
    independent of any staging relocation), so sibling cassette roots under
    one parent can never read, block on or delete each other's journals.
    """
    return default_coordination_root(accepted_root) / "journals" / _root_scope_id(accepted_root)


def legacy_journals_dir(accepted_root: Path) -> Path:
    """Pre-scope journal directory (v0.8.0/v0.8.1 writers)."""
    return default_coordination_root(accepted_root) / "journals"


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write via a unique temporary file and one atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


class PublicationLock:
    """Advisory cooperating-writer lock with stable inode identity.

    Authority is the lock file's stable inode arbitrated by ``flock``; the
    file is created once with ``O_EXCL`` and never replaced. A post-acquire
    inode check refuses locks whose file was swapped underneath the holder.
    Writers take ``LOCK_EX``; collection readers take ``LOCK_SH`` so a
    verified read snapshot can never span a promotion.
    """

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = LOCK_TIMEOUT_SECONDS,
        shared: bool = False,
    ) -> None:
        self.path = path
        self.timeout = timeout
        self.shared = shared
        self._fd: int | None = None

    def __enter__(self) -> PublicationLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _check_private_dir(self.path.parent)
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            fd = os.open(self.path, os.O_RDWR)
        mode = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    os.close(fd)
                    holder = "readers" if self.shared else "another writer"
                    raise LockUnavailableError(
                        f"publication lock {self.path} held by {holder} "
                        f"for more than {self.timeout:.0f}s"
                    ) from exc
                time.sleep(0.05)
        try:
            held = os.fstat(fd)
            current = os.stat(self.path)
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                raise LockUnavailableError(
                    f"publication lock file {self.path} was replaced; refusing to "
                    "treat a swapped lock as writer authority"
                )
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


def locks_dir_for(accepted_root: Path) -> Path:
    """Fixed lock authority derived only from the accepted root.

    Locks never depend on the configurable staging root: two writers with
    different ``VCR_STAGING_ROOT`` values must still contend on the same lock
    files, and sibling cassette roots must not interfere with each other.
    """
    resolved = accepted_root.resolve(strict=False)
    return resolved.parent / ".vcr-publication" / "locks" / _root_scope_id(resolved)


def record_scope_dir_for(accepted_root: Path) -> Path:
    """Staging-recording namespace for exactly one accepted root.

    Recording state (staged model dirs, base sidecars, replace intents, the
    per-root epoch file) is scoped by the resolved accepted root, so sibling
    roots — even sharing one ``VCR_STAGING_ROOT`` — can never consume,
    overwrite or delete each other's recordings.
    """
    resolved = accepted_root.resolve(strict=False)
    return coordination_root_for(resolved) / "staging" / "record" / _root_scope_id(resolved)


def record_lock(accepted_root: Path, model_slug: str, *, shared: bool = False) -> PublicationLock:
    return PublicationLock(
        locks_dir_for(accepted_root) / f"record-{model_slug}.lock", shared=shared
    )


def migrate_legacy_record_scope(accepted_root: Path, model_slug: str) -> Path:
    """Make v0.8.0 staged recordings visible to the scoped layout (F14-R03).

    v0.8.0 staged model work directly under ``staging/record/{slug}``; the
    root-scoped layout hides it, so an in-progress paid campaign would
    silently re-request already-paid recordings. When the coordination area
    is the default one, ownership is unambiguous and the legacy state is
    migrated audibly (one rename per item, nothing deleted). With a staging
    relocation active, legacy ownership is unknown and the call fails closed
    with concrete recovery instructions.

    Idempotent: returns the scoped directory either way.
    """
    resolved = accepted_root.resolve(strict=False)
    coordination = coordination_root_for(resolved)
    # v0.8.0 writers always staged under the DEFAULT coordination root, so
    # legacy detection must look there regardless of any relocation.
    record_root = default_coordination_root(resolved) / "staging" / "record"
    scope_dir = coordination / "staging" / "record" / _root_scope_id(resolved)
    if not record_root.is_dir():
        return scope_dir
    scope_name = _root_scope_id(resolved)
    legacy_items = [
        entry
        for entry in sorted(record_root.iterdir())
        if entry.name != scope_name and not re.fullmatch(r"[0-9a-f]{12}", entry.name)
    ]
    if not legacy_items:
        return scope_dir
    if coordination != default_coordination_root(resolved):
        raise GenerationError(
            "unscoped v0.8.0 staged recordings exist under the relocated "
            f"staging root {coordination}; their owning accepted root is "
            "unknown. Move them manually into the staging/record/<root-scope> "
            "directory of the owning root, or delete them explicitly with "
            "record_model.py --restart-staging."
        )
    scope_dir.mkdir(parents=True, exist_ok=True)
    for item in legacy_items:
        target = scope_dir / item.name
        if target.exists():
            raise GenerationError(
                f"legacy staged item {item.name} collides with scoped state; "
                "resolve it manually before recording"
            )
        try:
            os.replace(item, target)
        except FileNotFoundError:
            # A concurrent migrator moved this item first; nothing to do.
            continue
        print(f"migrated legacy staged item {item.name} into {scope_dir.name}/")
    return scope_dir


def publication_lock(
    accepted_root: Path,
    *,
    timeout: float = LOCK_TIMEOUT_SECONDS,
    shared: bool = False,
) -> PublicationLock:
    return PublicationLock(
        locks_dir_for(accepted_root) / "publication.lock",
        timeout=timeout,
        shared=shared,
    )


def _check_private_dir(path: Path) -> None:
    """Refuse group/world-writable or symlinked coordination directories."""
    if path.is_symlink():
        raise GenerationError(f"coordination path must not be a symlink: {path}")
    mode = path.stat().st_mode
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise GenerationError(f"coordination path must not be group/world-writable: {path}")


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


@dataclass
class PlannedMove:
    """One pre-committed undo step, durable before any accepted mutation."""

    kind: str  # replace | add | remove
    relative: str
    rollback: str  # rollback copy path (for replace/remove) or "" for add
    was_absent: bool = False  # add: target did not exist before promotion


@dataclass
class PromotionJournal:
    path: Path
    op_id: str
    candidate_root: Path
    accepted_root: Path
    base_generation_id: str | None
    candidate_generation_id: str
    state: str = "STAGED"
    plan: list[PlannedMove] = field(default_factory=list)
    applied: set[str] = field(default_factory=set)
    candidate_collection_digest: str | None = None
    base_collection_digest: str | None = None
    staging_coordination: str | None = None
    plan_complete: bool = False
    torn_tail: bool = False
    resolved_markerless_base: bool = False

    def write_header(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        header = {
            "schema": JOURNAL_SCHEMA,
            "op_id": self.op_id,
            "candidate_root": str(self.candidate_root),
            "accepted_root": str(self.accepted_root),
            "base_generation_id": self.base_generation_id,
            "candidate_generation_id": self.candidate_generation_id,
            "candidate_collection_digest": self.candidate_collection_digest,
            "base_collection_digest": self.base_collection_digest,
            "staging_coordination": self.staging_coordination,
            "state": self.state,
            "started_at": datetime.now(UTC).isoformat(),
        }
        atomic_write_text(self.path, _canonical_json(header) + "\n")

    def _repair_torn_tail(self) -> None:
        """Truncate a torn trailing event so appends produce valid JSONL.

        Must be called under the publication lock before appending terminal
        events to a journal that was loaded with a torn tail.
        """
        if not self.torn_tail:
            return
        lines = self.path.read_text(encoding="utf-8").splitlines()
        complete = []
        for line in lines:
            try:
                json.loads(line)
                complete.append(line)
            except json.JSONDecodeError:
                break
        atomic_write_text(self.path, "\n".join(complete) + "\n")
        self.torn_tail = False

    def set_state(self, state: str) -> None:
        self.state = state
        self._repair_torn_tail()
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                _canonical_json(
                    {"event": "state", "state": state, "at": datetime.now(UTC).isoformat()}
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())

    def write_plan(self, plan: list[PlannedMove]) -> None:
        """Persist the complete undo plan atomically BEFORE any mutation.

        The trailing ``plan_complete`` event makes zero-move plans durable too
        (a byte-identical adoption legitimately has no steps) and lets
        recovery distinguish a fully written plan from a torn one.
        """
        self.plan = list(plan)
        with self.path.open("a", encoding="utf-8") as handle:
            for move in self.plan:
                handle.write(
                    _canonical_json(
                        {
                            "event": "plan",
                            "kind": move.kind,
                            "relative": move.relative,
                            "rollback": move.rollback,
                            "was_absent": move.was_absent,
                        }
                    )
                    + "\n"
                )
            handle.write(_canonical_json({"event": "plan_complete"}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(self.path.parent)
        self.plan_complete = True

    def record_applied(self, relative: str) -> None:
        self.applied.add(relative)
        self._repair_torn_tail()
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(_canonical_json({"event": "applied", "relative": relative}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    @classmethod
    def load(cls, path: Path) -> PromotionJournal:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not lines:
            raise RecoveryRequiredError(f"empty promotion journal {path}")
        try:
            header = json.loads(lines[0])
        except json.JSONDecodeError as exc:
            raise RecoveryRequiredError(f"corrupt promotion journal header {path}: {exc}") from exc
        events = []
        torn_tail = False
        for index, line in enumerate(lines[1:]):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                is_last = index == len(lines[1:]) - 1
                plan_complete_seen = any(e.get("event") == "plan_complete" for e in events)
                if is_last and plan_complete_seen:
                    # A torn trailing event (typically an applied record) is
                    # ignorable: the durable plan is the authority on what was
                    # mutated, so the step is rolled back whether or not its
                    # applied event survived. Anything else fails closed.
                    torn_tail = True
                    break
                raise RecoveryRequiredError(f"corrupt promotion journal {path}: {exc}") from exc

        if header.get("schema") != JOURNAL_SCHEMA:
            raise RecoveryRequiredError(f"unsupported journal schema in {path}")
        journal = cls(
            path=path,
            op_id=str(header["op_id"]),
            candidate_root=Path(header["candidate_root"]),
            accepted_root=Path(header["accepted_root"]),
            base_generation_id=header["base_generation_id"],
            candidate_generation_id=str(header["candidate_generation_id"]),
            state=str(header.get("state", "STAGED")),
            candidate_collection_digest=header.get("candidate_collection_digest"),
            base_collection_digest=header.get("base_collection_digest"),
            staging_coordination=header.get("staging_coordination"),
        )
        for event in events:
            kind = event.get("event")
            if kind == "state":
                journal.state = str(event["state"])
            elif kind == "plan":
                journal.plan.append(
                    PlannedMove(
                        kind=str(event["kind"]),
                        relative=str(event["relative"]),
                        rollback=str(event.get("rollback", "")),
                        was_absent=bool(event.get("was_absent", False)),
                    )
                )
            elif kind == "applied":
                journal.applied.add(str(event["relative"]))
            elif kind == "plan_complete":
                journal.plan_complete = True
            else:
                raise RecoveryRequiredError(f"unknown journal event {kind!r} in {path}")
        journal.torn_tail = torn_tail
        return journal

    def plan_for_root(self, accepted_root: Path) -> bool:
        """Whether this journal belongs to the given accepted root."""
        try:
            return self.accepted_root.resolve(strict=False) == accepted_root.resolve(strict=False)
        except OSError:
            return False


def list_journals(accepted_root: Path) -> list[PromotionJournal]:
    """Load the journals of exactly one accepted root.

    Journals live under the accepted root's own scoped authority (never the
    configurable staging area), so recovery and promotion decisions always
    see every transaction that targeted this root, and a corrupt journal of
    a sibling root can never block this root's recovery.

    Legacy (unscoped) journals from v0.8.0/v0.8.1 writers are still read,
    but only after their ownership is proven via the journal header. An
    unparseable legacy journal is never treated as this root's transaction.
    """
    loaded: list[PromotionJournal] = []
    for scope_dir in (journals_dir_for(accepted_root), legacy_journals_dir(accepted_root)):
        if not scope_dir.is_dir():
            continue
        for path in sorted(scope_dir.glob("*.jsonl")):
            if scope_dir == legacy_journals_dir(accepted_root):
                try:
                    journal = PromotionJournal.load(path)
                except RecoveryRequiredError:
                    # Ownership proof attempt before discarding: a readable
                    # header bound to THIS root is a real transaction and
                    # must keep failing closed. Truly unattributable files
                    # (no readable header) are skipped, never claimed.
                    try:
                        first_line = path.read_text(encoding="utf-8").splitlines()[0]
                        header = json.loads(first_line)
                        claimed = Path(header.get("accepted_root", "")).resolve(
                            strict=False
                        ) == accepted_root.resolve(strict=False)
                    except (OSError, IndexError, json.JSONDecodeError, ValueError):
                        claimed = False
                    if claimed:
                        raise
                    continue
            else:
                journal = PromotionJournal.load(path)
            if journal.plan_for_root(accepted_root):
                loaded.append(journal)
    return loaded


def write_receipt(accepted_root: Path, receipt: dict[str, Any]) -> Path:
    path = journals_dir_for(accepted_root) / f"{receipt['op_id']}.receipt.json"
    payload = {"schema": RECEIPT_SCHEMA, **receipt}
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


# ---------------------------------------------------------------------------
# Promotion
# ---------------------------------------------------------------------------


def new_op_id() -> str:
    return f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"


def collection_completeness(
    root: Path,
    model_slugs: tuple[str, ...],
    required_scenario_ids: set[str],
) -> bool:
    """Return whether the root holds every required cassette and manifest.

    Presence-only check; semantic validation is the caller's responsibility
    (canonical validators run before promotion).
    """
    for slug in model_slugs:
        directory = root / slug
        manifest = directory / "_manifest.yaml"
        if not manifest.is_file():
            return False
        try:
            manifest_data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return False
        entries = manifest_data.get("entries") if isinstance(manifest_data, dict) else None
        if not isinstance(entries, dict) or set(entries) != required_scenario_ids:
            return False
        for scenario_id in required_scenario_ids:
            if not (directory / f"{scenario_id}.yaml").is_file():
                return False
    return True


@dataclass(frozen=True, slots=True)
class PromotionReceipt:
    op_id: str
    publication_kind: str
    base_generation_id: str | None
    generation_id: str
    collection_digest: str
    complete: bool
    models: tuple[str, ...]
    committed_at: str
    receipt_path: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "publication_kind": self.publication_kind,
            "base_generation_id": self.base_generation_id,
            "generation_id": self.generation_id,
            "collection_digest": self.collection_digest,
            "complete": self.complete,
            "models": list(self.models),
            "committed_at": self.committed_at,
            "receipt_path": self.receipt_path,
        }


def stage_candidate_view(
    accepted_root: Path,
    coordination: Path,
    op_id: str,
    overlays: dict[str, Path],
) -> Path:
    """Materialize the candidate collection view: accepted bytes + staged models.

    The view lives in the coordination area, never inside the accepted root.
    Unchanged models keep their exact accepted bytes (byte-identity is how
    promotion skips needless writes and how base coherence is preserved).
    """
    view = coordination / "staging" / f"publish-{op_id}"
    if accepted_root.is_dir():
        shutil.copytree(accepted_root, view, dirs_exist_ok=True)
    else:
        view.mkdir(parents=True, exist_ok=True)
    for slug_name, staged_dir in overlays.items():
        if not staged_dir.is_dir():
            raise GenerationError(f"staged model directory missing: {staged_dir}")
        overlay = view / slug_name
        if overlay.exists():
            shutil.rmtree(overlay)
        shutil.copytree(staged_dir, overlay)
    return view


def discard_candidate_view(view: Path) -> None:
    shutil.rmtree(view, ignore_errors=True)


def read_base_generation(accepted_root: Path) -> GenerationInfo | None:
    """Read the accepted base generation, typed-refusing invalid states."""
    return read_generation(accepted_root)


def shutil_copy_preserve(source: Path, target: Path) -> None:
    """Copy bytes and reject symlinked sources (path confinement)."""
    if source.is_symlink():
        raise GenerationError(f"refusing to publish symlinked path: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with source.open("rb") as src, temporary.open("wb") as dst:
            for block in iter(lambda: src.read(65536), b""):
                dst.write(block)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _compute_move_plan(
    candidate_root: Path,
    accepted_root: Path,
    coordination: Path,
    op_id: str,
) -> list[PlannedMove]:
    """Precompute the complete undo plan for one promotion.

    The plan covers every accepted-root mutation: replacements, additions and
    removals, each with its rollback copy. It is persisted in full before the
    first mutation, so any interruption is recoverable without guessing which
    steps had already run.
    """
    plan: list[PlannedMove] = []
    rollback_dir = coordination / "staging" / f"{op_id}-rollback"
    candidate_files = {
        path.relative_to(candidate_root).as_posix(): path
        for path in material_entries(candidate_root)
    }
    accepted_files = {
        path.relative_to(accepted_root).as_posix(): path for path in material_entries(accepted_root)
    }

    for relative, source in sorted(candidate_files.items()):
        target = accepted_root / relative
        if target.exists() and sha256_file(target) == sha256_file(source):
            continue  # byte-identical: no mutation, no plan entry
        if target.exists():
            rollback_rel = relative.replace("/", "__") + ".orig"
            rollback_path = rollback_dir / rollback_rel
            # Rollback copies materialize during planning: a crash in any
            # later gap can always restore this exact previous state.
            shutil_copy_preserve(target, rollback_path)
            plan.append(PlannedMove(kind="replace", relative=relative, rollback=str(rollback_path)))
        else:
            plan.append(PlannedMove(kind="add", relative=relative, rollback="", was_absent=True))

    for relative in sorted(set(accepted_files) - set(candidate_files)):
        # Accepted-only material (e.g. a removed orphan) is part of the
        # transaction: the candidate defines the exact future accepted state.
        rollback_rel = relative.replace("/", "__") + ".orig"
        rollback_path = rollback_dir / rollback_rel
        shutil_copy_preserve(accepted_files[relative], rollback_path)
        plan.append(PlannedMove(kind="remove", relative=relative, rollback=str(rollback_path)))
    return plan


def _apply_plan(
    plan: list[PlannedMove],
    candidate_root: Path,
    accepted_root: Path,
    journal: PromotionJournal,
    fault_hook: Callable[[str], None] | None = None,
) -> None:
    for index, move in enumerate(plan):
        target = accepted_root / move.relative
        if move.kind in ("replace", "add"):
            source = candidate_root / move.relative
            shutil_copy_preserve(source, target)
        elif move.kind == "remove" and target.exists():
            target.unlink()
            _fsync_dir(target.parent)
        # The applied event is written after the mutation, but the plan entry
        # already covers this step: a crash in any gap rolls the step back.
        if fault_hook is not None and index == 0:
            fault_hook("after_first_move_before_event")
        journal.record_applied(move.relative)


def _staging_prefixes(journal: PromotionJournal, accepted_root: Path) -> set[Path]:
    """Coordination roots this journal's staging paths may live under.

    The journal records which coordination area its staging was created in;
    both that area and the current default (for legacy journals) are legal.
    """
    prefixes = {default_coordination_root(accepted_root).resolve(strict=False)}
    if journal.staging_coordination:
        prefixes.add(Path(journal.staging_coordination).resolve(strict=False))
    prefixes.add(coordination_root_for(accepted_root).resolve(strict=False))
    return prefixes


def _staging_rollback_dir(journal: PromotionJournal) -> Path:
    """The rollback directory as recorded by the promoting writer."""
    coordination = (
        Path(journal.staging_coordination)
        if journal.staging_coordination
        else default_coordination_root(journal.accepted_root)
    )
    return coordination / "staging" / f"{journal.op_id}-rollback"


def _validate_plan(journal: PromotionJournal) -> None:
    """Validate every planned step before recovery applies anything.

    A journal that cannot be trusted is a typed refusal, never a best-effort
    application of unvalidated copy/unlink/cleanup instructions.
    """
    if journal.state == "PROMOTING" and not journal.plan_complete:
        # The plan_complete sentinel (durable even for zero-move plans) is
        # what proves the step list was fully written; without it no verified
        # rollback is possible. An empty-but-complete plan rolls back fine.
        raise RecoveryRequiredError(
            "PROMOTING journal plan was not completely written; "
            "the step list cannot be trusted for rollback"
        )
    accepted_root = journal.accepted_root.resolve(strict=False)
    allowed_prefixes = _staging_prefixes(journal, accepted_root)
    if journal.candidate_root.is_absolute():
        candidate = journal.candidate_root.resolve(strict=False)
        if not any(
            candidate == prefix or prefix in candidate.parents for prefix in allowed_prefixes
        ):
            raise RecoveryRequiredError(
                f"candidate root outside the coordination areas: {journal.candidate_root!r}"
            )
    for move in journal.plan:
        if move.kind not in ("replace", "add", "remove"):
            raise RecoveryRequiredError(f"unknown planned step kind {move.kind!r}")
        relative = Path(move.relative)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise RecoveryRequiredError(
                f"planned step path escapes the accepted root: {move.relative!r}"
            )
        resolved_target = (accepted_root / relative).resolve(strict=False)
        if accepted_root not in resolved_target.parents and resolved_target != accepted_root:
            raise RecoveryRequiredError(
                f"planned step resolves outside the accepted root: {move.relative!r}"
            )
        if move.rollback:
            rollback = Path(move.rollback)
            if not rollback.is_absolute():
                raise RecoveryRequiredError(f"rollback path must be absolute: {move.rollback!r}")
            allowed_prefixes = _staging_prefixes(journal, accepted_root)
            resolved_rollback = rollback.resolve(strict=False)
            if not any(
                resolved_rollback == prefix or prefix in resolved_rollback.parents
                for prefix in allowed_prefixes
            ):
                # Rollback copies belong to a coordination area of this root;
                # anything else is not a path this journal may copy from.
                raise RecoveryRequiredError(
                    f"rollback path outside the coordination areas: {move.rollback!r}"
                )


def _rollback(journal: PromotionJournal) -> int:
    """Undo every planned step of an interrupted promotion, then verify.

    Steps are rolled back whether or not their ``applied`` event survived:
    the plan is the authority on what may have been mutated. Restoration is
    verified before the journal reports success; failure escalates to
    ``recovery_required`` with the rollback copies retained.
    """
    restored = 0
    accepted_root = journal.accepted_root
    _validate_plan(journal)
    if journal.state == "PROMOTING" and not journal.plan_complete:
        # A torn plan means the step list itself may be incomplete: no
        # verified rollback is possible from this journal alone. A completed
        # ZERO-move plan is valid and rolls back trivially.
        raise RecoveryRequiredError(
            "PROMOTING journal plan was not completely written; "
            "the step list cannot be trusted for rollback"
        )

    for move in reversed(journal.plan):
        target = accepted_root / move.relative
        if move.kind == "add":
            if move.was_absent and target.exists():
                target.unlink()
                _fsync_dir(target.parent)
                restored += 1
        else:
            rollback_path = Path(move.rollback)
            if rollback_path.exists():
                shutil_copy_preserve(rollback_path, target)
                restored += 1
            elif move.kind == "remove" and not target.exists():
                # Neither the backup nor the target exists: the state of this
                # step cannot be proven. Refuse instead of counting it as
                # restored and letting the final digest check guess.
                raise RecoveryRequiredError(
                    f"removal step {move.relative} has neither rollback copy nor "
                    "target; cannot prove the pre-promotion state"
                )
            else:
                raise RecoveryRequiredError(
                    f"rollback copy missing for {move.relative} ({move.kind}); "
                    "refusing to report a verified rollback"
                )
    expected_base_digest = journal.base_collection_digest
    if expected_base_digest is None:
        # Legacy journals without a recorded base digest fall back to the
        # accepted marker; a markerless first publication must be empty.
        try:
            base_info = read_generation(accepted_root)
        except GenerationInvalidError:
            base_info = None
        expected_base_digest = base_info.collection_digest if base_info is not None else None
        if expected_base_digest is None and any(
            child.is_dir() and any(child.glob("*.yaml")) for child in accepted_root.iterdir()
        ):
            raise RecoveryRequiredError(
                "first-publication rollback left material behind; "
                "keeping evidence for operator recovery"
            )
    if (
        expected_base_digest is not None
        and compute_collection_digest(accepted_root) != expected_base_digest
    ):
        raise RecoveryRequiredError(
            "rollback did not restore the base generation bytes; "
            "keeping rollback copies for operator recovery"
        )
    journal.set_state("ROLLED_BACK")
    return restored


def _cleanup_staging(journal: PromotionJournal) -> None:
    shutil.rmtree(journal.candidate_root, ignore_errors=True)
    shutil.rmtree(_staging_rollback_dir(journal), ignore_errors=True)


def promote(
    candidate_root: Path,
    accepted_root: Path,
    coordination: Path,
    *,
    publication_kind: str,
    complete: bool,
    engine_source_hash: str,
    models: tuple[str, ...],
    required_scenarios: int,
    validated_digest: str,
    base_generation_id: str | None,
    op_id: str | None = None,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    fault_hook: Callable[[str], None] | None = None,
) -> PromotionReceipt:
    """Promote a validated candidate through the recoverable commit protocol.

    Commit point: the atomic replace of ``_generation.yaml``. The complete
    undo plan is durable before the first accepted mutation; the installed
    tree is re-verified against the validated digest before the marker flips;
    and the receipt is persisted before staging cleanup.

    ``fault_hook`` is a test-only fault-injection point invoked with a
    boundary name (``after_plan_before_moves``, ``after_moves_before_verify``,
    ``after_verify_before_marker``, ``after_marker_before_receipt``,
    ``after_receipt_before_cleanup``); production callers never pass it.
    """
    if publication_kind not in PUBLICATION_KINDS:
        raise GenerationError(f"unknown publication kind {publication_kind!r}")
    op = op_id or new_op_id()
    journal_path = journals_dir_for(accepted_root) / f"{op}.jsonl"

    with publication_lock(accepted_root, timeout=lock_timeout):
        # --- refuse unresolved interrupted promotions ----------------------
        pending = [
            journal for journal in list_journals(accepted_root) if journal.state == "PROMOTING"
        ]
        if pending:
            raise RecoveryRequiredError(
                "an interrupted promotion exists for this accepted root "
                + ", ".join(journal.op_id for journal in pending)
                + "; run scripts/vcr_publication.py recover first"
            )

        # --- pre-commit checks under the exclusive writer lock -------------
        # read_generation raises GenerationInvalidError for material content
        # without a marker. That state is legal only as an explicit legacy
        # adoption (base None) with no interrupted promotion in flight; it is
        # never silently treated as "no matrix committed yet".
        try:
            current: GenerationInfo | None = read_generation(accepted_root)
        except GenerationInvalidError:
            if base_generation_id is not None:
                raise
            current = None
        if current is not None and current.generation_id != base_generation_id:
            raise StaleBaseError(
                "accepted generation changed since validation: "
                f"base={base_generation_id[:12] if base_generation_id else None} "
                f"current={current.generation_id[:12]}; restage against the new base"
            )

        candidate_digest = compute_collection_digest(candidate_root)
        if candidate_digest != validated_digest:
            raise CandidateChangedError(
                "candidate bytes changed after validation "
                f"({candidate_digest[:12]} != {validated_digest[:12]}); refusing promotion"
            )

        generation_id = generation_id_for(
            collection_digest=candidate_digest,
            base_generation_id=base_generation_id,
            complete=complete,
            publication_kind=publication_kind,
            engine_source_hash=engine_source_hash,
            models=models,
            required_scenarios=required_scenarios,
        )

        journal = PromotionJournal(
            path=journal_path,
            op_id=op,
            candidate_root=candidate_root,
            accepted_root=accepted_root,
            base_generation_id=base_generation_id,
            candidate_generation_id=generation_id,
            candidate_collection_digest=candidate_digest,
            base_collection_digest=(
                current.collection_digest
                if current is not None
                else compute_collection_digest(accepted_root)
            ),
            staging_coordination=str(coordination),
        )
        journal.write_header()

        plan = _compute_move_plan(candidate_root, accepted_root, coordination, op)
        if fault_hook is not None:
            fault_hook("after_plan_computed")
        # The plan is durable before the first accepted mutation: every gap
        # below is covered by recovery.
        journal.write_plan(plan)
        journal.set_state("PROMOTING")
        if fault_hook is not None:
            fault_hook("after_plan_before_moves")

        accepted_root.mkdir(parents=True, exist_ok=True)
        _apply_plan(plan, candidate_root, accepted_root, journal, fault_hook)
        if fault_hook is not None:
            fault_hook("after_moves_before_verify")

        # The installed tree must equal the validated candidate before the
        # commit point; any drift is rolled back, never committed.
        installed_digest = compute_collection_digest(accepted_root)
        if installed_digest != candidate_digest:
            _rollback(journal)
            raise GenerationInvalidError(
                "installed tree does not match the validated candidate "
                f"({installed_digest[:12]} != {candidate_digest[:12]}); "
                "promotion rolled back, accepted generation restored"
            )
        if fault_hook is not None:
            fault_hook("after_verify_before_marker")

        # --- commit point --------------------------------------------------
        marker_payload = {
            "schema": GENERATION_SCHEMA,
            "generation_id": generation_id,
            "collection_digest": candidate_digest,
            "base_generation_id": base_generation_id,
            "complete": complete,
            "publication_kind": publication_kind,
            "published_at": datetime.now(UTC).isoformat(),
            "engine_source_hash": engine_source_hash,
            "models": list(models),
            "required_scenarios": required_scenarios,
            "op_id": op,
        }
        atomic_write_text(
            marker_path(accepted_root),
            yaml.safe_dump(marker_payload, allow_unicode=True, sort_keys=False),
        )

        if fault_hook is not None:
            fault_hook("after_marker_rename_before_committed")

        journal.set_state("COMMITTED")
        if fault_hook is not None:
            fault_hook("after_marker_before_receipt")
        receipt = PromotionReceipt(
            op_id=op,
            publication_kind=publication_kind,
            base_generation_id=base_generation_id,
            generation_id=generation_id,
            collection_digest=candidate_digest,
            complete=complete,
            models=models,
            committed_at=datetime.now(UTC).isoformat(),
            receipt_path="",
        )
        receipt_path = write_receipt(accepted_root, receipt.as_dict())
        receipt = PromotionReceipt(
            **{**receipt.as_dict(), "receipt_path": str(receipt_path)},
        )
        if fault_hook is not None:
            fault_hook("after_receipt_before_cleanup")

        # --- cleanup: only after the receipt is persisted -------------------
        shutil.rmtree(coordination / "staging" / f"{op}-rollback", ignore_errors=True)
        _fsync_dir(accepted_root)
    return receipt


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    op_id: str
    disposition: str  # completed | rolled_back | staged_only | recovery_required
    detail: str


def recover(accepted_root: Path, coordination: Path) -> list[RecoveryOutcome]:
    """Resolve every persisted publication journal against actual state.

    Journals are consulted before any marker-based judgment so an interrupted
    promotion always explains material-without-marker states. Recovery never
    guesses a commit outcome, never deletes durable attempt evidence and
    never overwrites the accepted root to force a pass. A COMMITTED journal
    is trusted only after the installed tree verifies; historical committed
    journals (superseded generations) are reported as completed history.

    Recovery first removes its own crashed artifacts: marker temp files
    (``._generation.yaml.*.tmp``) are never authoritative — the previous
    marker or the committed one is.
    """
    outcomes: list[RecoveryOutcome] = []
    with publication_lock(accepted_root):
        _remove_marker_temp_artifacts(accepted_root)
        journals = list_journals(accepted_root)
        # The final tree must verify once no active transaction remains.
        active = [j for j in journals if j.state == "PROMOTING"]

        def _final_tree_problems(allow_digest: str | None = None) -> list[str]:
            try:
                verify_generation(accepted_root)
            except GenerationInvalidError as exc:
                if (
                    allow_digest is not None
                    and compute_collection_digest(accepted_root) == allow_digest
                ):
                    return []
                return [str(exc)]
            return []

        resolved_ids: set[str] = set()
        baseless_restored_digest: str | None = None
        for journal in active:
            outcomes.extend(_resolve_active_journal(journal, accepted_root, coordination))
            resolved_ids.add(journal.op_id)
            if journal.resolved_markerless_base and journal.base_collection_digest:
                baseless_restored_digest = journal.base_collection_digest
        # After resolving active transactions the tree must verify — against
        # the accepted marker for marker bases, or against the recorded base
        # digest for a restored markerless (legacy/first) base.
        tree_problems = _final_tree_problems(allow_digest=baseless_restored_digest)
        if tree_problems:
            outcomes.append(
                RecoveryOutcome(op_id="-", disposition="recovery_required", detail=tree_problems[0])
            )
            return outcomes
        for journal in journals:
            if journal.op_id in resolved_ids or journal.state == "PROMOTING":
                continue
            if journal.state == "COMMITTED":
                current_id = _current_generation_id(accepted_root)
                is_current = current_id == journal.candidate_generation_id
                receipt = journals_dir_for(accepted_root) / (f"{journal.op_id}.receipt.json")
                if is_current and not receipt.exists():
                    info = read_generation(accepted_root)
                    write_receipt(
                        accepted_root,
                        {
                            "op_id": journal.op_id,
                            "publication_kind": "RECOVERED",
                            "base_generation_id": journal.base_generation_id,
                            "generation_id": journal.candidate_generation_id,
                            "collection_digest": (info.collection_digest if info else ""),
                            "complete": info.complete if info else None,
                            "models": list(info.models) if info else [],
                            "committed_at": datetime.now(UTC).isoformat(),
                            "recovered": True,
                        },
                    )
                    detail = (
                        "current committed generation verified; missing receipt "
                        "reconstructed with full fields"
                    )
                elif is_current:
                    detail = "current committed generation verified"
                else:
                    detail = "historical committed generation (superseded)"
                outcomes.append(
                    RecoveryOutcome(op_id=journal.op_id, disposition="completed", detail=detail)
                )
                _cleanup_staging(journal)
            elif journal.state in {"STAGED", "ROLLED_BACK"}:
                outcomes.append(
                    RecoveryOutcome(
                        op_id=journal.op_id,
                        disposition="staged_only",
                        detail=(
                            "staged candidate kept for resume; accepted root "
                            f"untouched (state={journal.state})"
                        ),
                    )
                )
            else:
                outcomes.append(
                    RecoveryOutcome(
                        op_id=journal.op_id,
                        disposition="recovery_required",
                        detail=f"unknown journal state {journal.state!r}",
                    )
                )
        if not outcomes:
            # No journals at all: the tree itself was already verified above.
            pass
    return outcomes


def _current_generation_id(accepted_root: Path) -> str | None:
    try:
        info = read_generation(accepted_root)
    except GenerationInvalidError:
        return None
    return info.generation_id if info else None


def _remove_marker_temp_artifacts(accepted_root: Path) -> None:
    """Remove crashed marker temp files; they are never authoritative."""
    if not accepted_root.is_dir():
        return
    for child in sorted(accepted_root.iterdir()):
        name = child.name
        if (
            child.is_file()
            and name.startswith(f".{GENERATION_MARKER_NAME}.")
            and name.endswith(".tmp")
        ):
            child.unlink(missing_ok=True)


def _unexplained_tree_error(accepted_root: Path) -> str | None:
    try:
        verify_generation(accepted_root)
    except GenerationInvalidError as exc:
        return str(exc)
    return None


def _resolve_active_journal(
    journal: PromotionJournal, accepted_root: Path, coordination: Path
) -> list[RecoveryOutcome]:
    """Resolve one PROMOTING journal: commit-finalize or verified rollback."""
    outcomes: list[RecoveryOutcome] = []
    try:
        current = verify_generation(accepted_root)
    except GenerationInvalidError:
        current = None
    if current is not None and current.generation_id == journal.candidate_generation_id:
        # The marker flip had already completed and the tree verifies against
        # the candidate. Finalize as committed — rolling back now would
        # corrupt an accepted generation.
        write_receipt(
            accepted_root,
            {
                "op_id": journal.op_id,
                "publication_kind": "RECOVERED",
                "base_generation_id": journal.base_generation_id,
                "generation_id": journal.candidate_generation_id,
                "collection_digest": current.collection_digest,
                "complete": current.complete,
                "models": list(current.models),
                "committed_at": datetime.now(UTC).isoformat(),
                "recovered": True,
            },
        )
        journal.set_state("COMMITTED")
        _cleanup_staging(journal)
        outcomes.append(
            RecoveryOutcome(
                journal.op_id,
                "completed",
                "marker flip had completed and the tree verifies; finalized as committed",
            )
        )
        return outcomes
    if not journal.plan_complete:
        # Without the durable plan_complete sentinel the step list itself may
        # be incomplete: no verified rollback is possible from this journal.
        outcomes.append(
            RecoveryOutcome(
                journal.op_id,
                "recovery_required",
                "PROMOTING journal plan was not completely written; refusing to guess",
            )
        )
        return outcomes
    # plan_complete covers zero-move plans too: a byte-identical candidate
    # legitimately produces no moves, and recovery must unblock publication
    # (the rollback loop below is a no-op and the base-digest verification
    # still proves the exact pre-promotion state).
    if current is None or current.generation_id == journal.base_generation_id:
        try:
            restored = _rollback(journal)
        except RecoveryRequiredError as exc:
            outcomes.append(RecoveryOutcome(journal.op_id, "recovery_required", str(exc)))
            return outcomes
        if journal.base_generation_id is None:
            # The base was markerless (legacy/first publication): the exact
            # restored state is the recorded base digest, not an accepted
            # generation with a marker.
            journal.resolved_markerless_base = True
        outcomes.append(
            RecoveryOutcome(
                journal.op_id,
                "rolled_back",
                (
                    "promotion interrupted before commit; planned steps rolled back "
                    "and restoration verified "
                    + ("empty root" if current is None else current.generation_id[:12])
                    + f"; files_restored={restored}"
                ),
            )
        )
        return outcomes
    outcomes.append(
        RecoveryOutcome(
            journal.op_id,
            "recovery_required",
            "accepted generation matches neither journal base nor candidate; refusing to guess",
        )
    )
    return outcomes


def status(accepted_root: Path, coordination: Path) -> dict[str, Any]:
    generation: str | None = None
    generation_error: str | None = None
    verified: bool | None = None
    try:
        info = read_generation(accepted_root)
        generation = info.generation_id if info else None
        if info is not None:
            verify_generation(accepted_root)
            verified = True
    except GenerationInvalidError as exc:
        generation = None
        generation_error = str(exc)
        verified = None if generation is None else False
    journals = []
    for journal in list_journals(accepted_root):
        journals.append(
            {
                "op_id": journal.op_id,
                "state": journal.state,
                "base_generation_id": journal.base_generation_id,
                "candidate_generation_id": journal.candidate_generation_id,
                "candidate_root": str(journal.candidate_root),
            }
        )
    staged: list[dict[str, str]] = []
    staging_root = coordination / "staging"
    if staging_root.is_dir():
        for child in sorted(staging_root.iterdir()):
            if child.is_dir():
                staged.append({"path": str(child), "kind": child.name.split("-")[0]})
    return {
        "accepted_root": str(accepted_root),
        "coordination_root": str(coordination),
        "generation_id": generation,
        "generation_verified": verified,
        "generation_error": generation_error,
        "journals": journals,
        "staged_directories": staged,
    }
