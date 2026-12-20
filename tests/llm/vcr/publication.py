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
    selected = (environ or os.environ).get("VCR_STAGING_ROOT")
    if selected:
        raw = selected.strip()
        if not raw:
            raise GenerationError("VCR_STAGING_ROOT must not be empty")
        return Path(raw).expanduser().resolve(strict=False)
    return default_coordination_root(cassettes_root).resolve(strict=False)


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
    """

    def __init__(self, path: Path, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> None:
        self.path = path
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> PublicationLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _check_private_dir(self.path.parent)
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            fd = os.open(self.path, os.O_RDWR)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise LockUnavailableError(
                        f"publication lock {self.path} held by another writer "
                        f"for more than {self.timeout:.0f}s"
                    ) from exc
                time.sleep(0.05)
        held = os.fstat(fd)
        current = os.stat(self.path)
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            os.close(fd)
            raise LockUnavailableError(
                f"publication lock file {self.path} was replaced; refusing to "
                "treat a swapped lock as writer authority"
            )
        self._fd = fd
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


def record_lock(coordination: Path, model_slug: str) -> PublicationLock:
    return PublicationLock(coordination / "locks" / f"record-{model_slug}.lock")


def publication_lock(coordination: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> PublicationLock:
    return PublicationLock(coordination / "locks" / "publication.lock", timeout=timeout)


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
class PromotionJournal:
    path: Path
    op_id: str
    candidate_root: Path
    accepted_root: Path
    base_generation_id: str | None
    candidate_generation_id: str
    state: str = "STAGED"
    applied: list[str] = field(default_factory=list)

    HEADER_FIELDS = (
        "schema",
        "op_id",
        "candidate_root",
        "accepted_root",
        "base_generation_id",
        "candidate_generation_id",
    )

    def write_header(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        header = {
            "schema": JOURNAL_SCHEMA,
            "op_id": self.op_id,
            "candidate_root": str(self.candidate_root),
            "accepted_root": str(self.accepted_root),
            "base_generation_id": self.base_generation_id,
            "candidate_generation_id": self.candidate_generation_id,
            "state": self.state,
            "started_at": datetime.now(UTC).isoformat(),
        }
        atomic_write_text(self.path, _canonical_json(header) + "\n")

    def set_state(self, state: str) -> None:
        self.state = state
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                _canonical_json(
                    {"event": "state", "state": state, "at": datetime.now(UTC).isoformat()}
                )
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())

    def record_applied(self, relative: str, rollback: str) -> None:
        self.applied.append(relative)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                _canonical_json(
                    {
                        "event": "applied",
                        "relative": relative,
                        "rollback": rollback,
                    }
                )
                + "\n"
            )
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
        )
        for line in lines[1:]:
            event = json.loads(line)
            if event.get("event") == "state":
                journal.state = str(event["state"])
            elif event.get("event") == "applied":
                journal.applied.append(str(event["relative"]))
        return journal


def list_journals(coordination: Path) -> list[PromotionJournal]:
    journals_dir = coordination / "journals"
    if not journals_dir.is_dir():
        return []
    loaded: list[PromotionJournal] = []
    for path in sorted(journals_dir.glob("*.jsonl")):
        loaded.append(PromotionJournal.load(path))
    return loaded


def write_receipt(coordination: Path, receipt: dict[str, Any]) -> Path:
    path = coordination / "journals" / f"{receipt['op_id']}.receipt.json"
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

    Commit point: the atomic replace of ``_generation.yaml``. Before it, the
    previous accepted generation stays intact (rollback copies are kept for
    every replaced file); after it, the new generation is accepted and the
    receipt is persisted before staging cleanup.

    ``fault_hook`` is a test-only fault-injection point invoked with a
    boundary name (``after_files_before_marker``, ``after_marker_before_receipt``,
    ``after_receipt_before_cleanup``); production callers never pass it.
    """
    if publication_kind not in PUBLICATION_KINDS:
        raise GenerationError(f"unknown publication kind {publication_kind!r}")
    op = op_id or new_op_id()
    journal_path = coordination / "journals" / f"{op}.jsonl"

    with publication_lock(coordination, timeout=lock_timeout):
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
            interrupted = any(
                journal.state == "PROMOTING"
                and journal.accepted_root.resolve() == accepted_root.resolve()
                for journal in list_journals(coordination)
            )
            if interrupted:
                raise RecoveryRequiredError(
                    "accepted root has material content without a generation marker "
                    "while an interrupted promotion exists; run "
                    "scripts/vcr_publication.py recover first"
                ) from None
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
        )
        journal.write_header()
        # From this point the accepted root may be mutated: the journal must
        # say PROMOTING so recovery knows rollback evidence is required.
        journal.set_state("PROMOTING")

        # --- files before marker: apply moves with rollback copies --------
        accepted_root.mkdir(parents=True, exist_ok=True)
        rollback_dir = coordination / "staging" / f"{op}-rollback"
        for source in material_entries(candidate_root):
            relative = source.relative_to(candidate_root)
            target = accepted_root / relative
            if target.exists() and sha256_file(target) == sha256_file(source):
                continue
            rollback_rel = relative.with_suffix(relative.suffix + ".orig")
            rollback_path = rollback_dir / rollback_rel
            rollback_path.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil_copy_preserve(target, rollback_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil_copy_preserve(source, target)
            journal.record_applied(relative.as_posix(), rollback_path.as_posix())

        # --- commit point --------------------------------------------------
        if fault_hook is not None:
            fault_hook("after_files_before_marker")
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
        receipt_path = write_receipt(coordination, receipt.as_dict())
        receipt = PromotionReceipt(
            **{**receipt.as_dict(), "receipt_path": str(receipt_path)},
        )
        if fault_hook is not None:
            fault_hook("after_receipt_before_cleanup")

        # --- cleanup: only after the receipt is persisted -------------------
        shutil.rmtree(rollback_dir, ignore_errors=True)
        _fsync_dir(accepted_root)
    return receipt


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


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    op_id: str
    disposition: str  # completed | rolled_back | staged_only | recovery_required
    detail: str


def recover(accepted_root: Path, coordination: Path) -> list[RecoveryOutcome]:
    """Resolve every persisted publication journal against actual state.

    Never guesses a commit outcome, never deletes durable attempt evidence,
    and never overwrites the accepted root to force a pass. When the journal
    is missing but the tree is inconsistent, the state is reported as
    ``recovery_required`` for the operator. Serialized with the publication
    lock so recovery never races a live promotion mid-commit.
    """
    outcomes: list[RecoveryOutcome] = []
    with publication_lock(coordination):
        outcomes.extend(_recover_locked(accepted_root, coordination))
    return outcomes


def _recover_locked(accepted_root: Path, coordination: Path) -> list[RecoveryOutcome]:
    outcomes: list[RecoveryOutcome] = []
    try:
        read_generation(accepted_root)
    except GenerationInvalidError as exc:
        outcomes.append(
            RecoveryOutcome(
                op_id="-",
                disposition="recovery_required",
                detail=str(exc),
            )
        )
        return outcomes

    for journal in list_journals(coordination):
        if journal.state in {"STAGED", "ROLLED_BACK"}:
            outcomes.append(
                RecoveryOutcome(
                    op_id=journal.op_id,
                    disposition="staged_only",
                    detail=(
                        "staged candidate kept for resume; accepted root untouched "
                        f"(state={journal.state})"
                    ),
                )
            )
            continue
        if journal.state == "COMMITTED":
            receipt = coordination / "journals" / f"{journal.op_id}.receipt.json"
            detail = "promotion already committed"
            if not receipt.exists():
                write_receipt(
                    coordination,
                    {
                        "op_id": journal.op_id,
                        "publication_kind": "RECOVERED",
                        "base_generation_id": journal.base_generation_id,
                        "generation_id": journal.candidate_generation_id,
                        "collection_digest": "",
                        "complete": None,
                        "models": [],
                        "committed_at": datetime.now(UTC).isoformat(),
                        "recovered": True,
                    },
                )
                detail = "promotion was committed; missing receipt reconstructed"
            _cleanup_staging(journal)
            outcomes.append(RecoveryOutcome(journal.op_id, "completed", detail))
            continue
        if journal.state == "PROMOTING":
            current = read_generation(accepted_root)
            if current is not None and current.generation_id == journal.candidate_generation_id:
                journal.set_state("COMMITTED")
                write_receipt(
                    coordination,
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
                _cleanup_staging(journal)
                outcomes.append(
                    RecoveryOutcome(
                        journal.op_id,
                        "completed",
                        "marker flip had completed; receipt reconstructed",
                    )
                )
                continue
            if current is None or current.generation_id == journal.base_generation_id:
                restored = _rollback(journal)
                outcomes.append(
                    RecoveryOutcome(
                        journal.op_id,
                        "rolled_back",
                        (
                            "promotion interrupted before commit; restored previous "
                            "generation "
                            f"({'empty root' if current is None else current.generation_id[:12]})"
                            f"; files_restored={restored}"
                        ),
                    )
                )
                continue
            outcomes.append(
                RecoveryOutcome(
                    journal.op_id,
                    "recovery_required",
                    (
                        "accepted generation does not match journal base or candidate; "
                        "refusing to guess"
                    ),
                )
            )
            continue
        outcomes.append(
            RecoveryOutcome(
                journal.op_id,
                "recovery_required",
                f"unknown journal state {journal.state!r}",
            )
        )
    return outcomes


def _rollback(journal: PromotionJournal) -> int:
    """Restore every applied move from its rollback copy."""
    restored = 0
    for entry in journal.applied:
        source = journal.accepted_root / entry
        # Rollback copies live under coordination/staging/<op>-rollback/<rel>.orig
        marker_prefix = f"{journal.op_id}-rollback"
        # Recover the rollback path from the journal events is not stored on the
        # dataclass; recompute deterministically.
        relative = Path(entry)
        rollback = (
            journal.path.parent.parent
            / "staging"
            / f"{marker_prefix}"
            / relative.with_suffix(relative.suffix + ".orig")
        )
        if rollback.exists():
            shutil_copy_preserve(rollback, source)
            restored += 1
    journal.set_state("ROLLED_BACK")
    return restored


def _cleanup_staging(journal: PromotionJournal) -> None:
    shutil.rmtree(journal.candidate_root, ignore_errors=True)
    shutil.rmtree(
        journal.path.parent.parent / "staging" / f"{journal.op_id}-rollback",
        ignore_errors=True,
    )


# ---------------------------------------------------------------------------
# Status helper (CLI)
# ---------------------------------------------------------------------------


def status(accepted_root: Path, coordination: Path) -> dict[str, Any]:
    try:
        info = read_generation(accepted_root)
        generation: str | None = info.generation_id if info else None
        generation_error: str | None = None
    except GenerationInvalidError as exc:
        generation = None
        generation_error = str(exc)
    journals = []
    for journal in list_journals(coordination):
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
        "generation_error": generation_error,
        "journals": journals,
        "staged_directories": staged,
    }
