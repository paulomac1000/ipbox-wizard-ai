"""Exact-revision identity for evidence.

The report must be tied to a concrete source revision: commit and tree when Git is
available, otherwise a deterministic content walk. The digest covers tracked files
*and* untracked, non-ignored files, so an uncommitted source change cannot hide
behind a clean commit SHA.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import execution

FILESYSTEM_EXCLUDED_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".codegraph",
        ".audit",
        "htmlcov",
        "input",
        "reports",
        "tmp",
        # Issue #14 publication coordination area: runtime staging, journals,
        # locks and rollback copies live inside tests/llm/vcr/ and appear (or
        # change) during a run; they are runtime state, never source identity.
        ".vcr-publication",
    }
)
FILESYSTEM_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".log")


class IdentityError(RuntimeError):
    """The source identity cannot be captured deterministically."""


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    source: str
    commit_sha: str | None
    tree_sha: str | None
    branch: str | None
    dirty: bool | None
    worktree_matches_commit: bool | None
    source_digest: str
    source_scope: str
    source_file_count: int
    captured_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _git_env() -> dict[str, str]:
    """Git identity uses the shared trusted environment (no GIT_* overrides)."""
    return execution.clean_environment()


def _run_git(root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            [execution.git_executable(), "--no-replace-objects", *args],
            cwd=root,
            env=_git_env(),
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _is_git_repository(root: Path) -> bool:
    return (root / ".git").exists()


def _digest_files(root: Path, relative_paths: list[str]) -> tuple[str, int]:
    digest, used, _, _ = _digest_files_with_inventory(root, relative_paths)
    return digest, used


def _digest_files_with_inventory(
    root: Path, relative_paths: list[str], object_format: str | None = None
) -> tuple[str, int, dict[str, str], dict[str, str]]:
    """One byte read per file: the digest, the per-file inventory and (in Git
    mode) the blob OIDs come from the SAME snapshot, so neither a derived
    manifest nor the HEAD-tree comparison can describe different bytes than
    the identity it is bound to."""
    digest = hashlib.sha256()
    used = 0
    inventory: dict[str, str] = {}
    oids: dict[str, str] = {}
    for relative in sorted(relative_paths):
        path = root / relative
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise IdentityError(f"cannot read source file {relative!r}: {exc}") from exc
        file_digest = hashlib.sha256(payload).hexdigest()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_digest.encode("ascii"))
        digest.update(b"\n")
        inventory[relative] = file_digest
        if object_format is not None:
            oids[relative] = _blob_oid(payload, object_format)
        used += 1
    return digest.hexdigest(), used, inventory, oids


def _git_relative_paths(root: Path) -> tuple[list[str], bool]:
    tracked = _run_git(root, "ls-files", "-z")
    if tracked is None:
        raise IdentityError("git ls-files failed")
    untracked = _run_git(root, "ls-files", "-z", "--others", "--exclude-standard")
    if untracked is None:
        raise IdentityError("git ls-files --others failed")
    status = _run_git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status is None:
        raise IdentityError("git status failed")
    paths = [item for item in tracked.split("\0") if item]
    untracked_paths = [item for item in untracked.split("\0") if item]
    paths.extend(untracked_paths)
    # Dirty must not depend on status.showUntrackedFiles: the untracked list is
    # authoritative for the digest and therefore also for dirtiness.
    dirty = bool(status.strip("\0")) or bool(untracked_paths)
    return paths, dirty


def _filesystem_relative_paths(root: Path) -> list[str]:
    paths: list[str] = []
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if any(part in FILESYSTEM_EXCLUDED_DIRECTORIES for part in relative.parts[:-1]):
            continue
        if relative.parts and relative.parts[0] in FILESYSTEM_EXCLUDED_DIRECTORIES:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        if path.name.endswith(FILESYSTEM_EXCLUDED_SUFFIXES):
            continue
        if (
            path.name == ".coverage"
            or path.name.startswith(".coverage.")
            or path.name == "coverage.xml"
        ):
            continue
        paths.append(relative.as_posix())
    return paths


def _object_format(root: Path) -> str:
    value = (_run_git(root, "rev-parse", "--show-object-format") or "sha1").strip()
    return value if value in {"sha1", "sha256"} else "sha1"


def _blob_oid(data: bytes, object_format: str) -> str:
    digest = hashlib.sha1(usedforsecurity=False) if object_format == "sha1" else hashlib.sha256()
    digest.update(b"blob " + str(len(data)).encode("ascii") + b"\0")
    digest.update(data)
    return digest.hexdigest()


def _git_tree_matches_inventory(root: Path, oids: dict[str, str]) -> bool:
    """Prove the worktree matches HEAD using the OIDs captured with the digest.

    File bytes are never re-read here: the blob OIDs were computed from the
    same payloads that produced the identity digest, so a concurrent ABA edit
    cannot make a different tree look clean.
    """
    tree = _run_git(root, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    if tree is None:
        return False
    expected: dict[str, tuple[str, str]] = {}
    for record in tree.split("\0"):
        if not record:
            continue
        meta, separator, path = record.partition("\t")
        if not separator or not path:
            return False
        parts = meta.split()
        if len(parts) != 3:
            return False
        mode, kind, oid = parts
        if kind != "blob":
            return False
        expected[path] = (mode, oid)
    if not expected:
        return False
    object_format = _object_format(root)
    for path, (expected_mode, expected_oid) in expected.items():
        candidate = root / path
        if expected_mode == "120000":
            if not candidate.is_symlink():
                return False
            if _blob_oid(os.readlink(os.fsencode(candidate)), object_format) != expected_oid:
                return False
            continue
        if expected_mode not in {"100644", "100755"}:
            return False
        if candidate.is_symlink():
            return False
        if oids.get(path) != expected_oid:
            return False
        try:
            executable = bool(candidate.stat().st_mode & stat.S_IXUSR)
        except OSError:
            return False
        if executable != (expected_mode == "100755"):
            return False
    return True


def capture_identity(root: Path, *, verify_tree: bool = True) -> SourceIdentity:
    """Capture a deterministic identity, preferring Git over a filesystem walk."""
    identity, _ = capture_identity_with_inventory(root, verify_tree=verify_tree)
    return identity


def capture_identity_with_inventory(
    root: Path, *, verify_tree: bool = True
) -> tuple[SourceIdentity, dict[str, str]]:
    """Capture the identity AND the per-file inventory from one byte snapshot.

    Consumers that execute the source tree (the mutation campaign) must derive
    their executable manifest from this inventory: the hashes describe exactly
    the bytes the identity digested, so no second capture can be raced.
    """
    resolved = root.resolve()
    now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if _is_git_repository(resolved):
        paths, dirty = _git_relative_paths(resolved)
        commit_sha = (_run_git(resolved, "rev-parse", "HEAD") or "").strip() or None
        tree_sha = (_run_git(resolved, "rev-parse", "HEAD^{tree}") or "").strip() or None
        branch_text = (_run_git(resolved, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
        object_format = _object_format(resolved)
        digest, count, inventory, oids = _digest_files_with_inventory(
            resolved, paths, object_format
        )
        matches = _git_tree_matches_inventory(resolved, oids) if verify_tree else None
        return (
            SourceIdentity(
                source="git",
                commit_sha=commit_sha,
                tree_sha=tree_sha,
                branch=branch_text or None,
                dirty=dirty,
                worktree_matches_commit=matches,
                source_digest=digest,
                source_scope="tracked+untracked-not-ignored",
                source_file_count=count,
                captured_at=now,
            ),
            inventory,
        )
    paths = _filesystem_relative_paths(resolved)
    digest, count, inventory, _ = _digest_files_with_inventory(resolved, paths)
    return (
        SourceIdentity(
            source="filesystem",
            commit_sha=None,
            tree_sha=None,
            branch=None,
            dirty=None,
            worktree_matches_commit=None,
            source_digest=digest,
            source_scope="filesystem-walk",
            source_file_count=count,
            captured_at=now,
        ),
        inventory,
    )


def identity_from_mapping(value: Any) -> SourceIdentity:
    """Rebuild an identity from JSON, rejecting missing or mistyped required fields."""
    if not isinstance(value, dict):
        raise IdentityError("identity must be a mapping")
    required = {
        "source": str,
        "commit_sha": (str, type(None)),
        "tree_sha": (str, type(None)),
        "branch": (str, type(None)),
        "dirty": (bool, type(None)),
        "worktree_matches_commit": (bool, type(None)),
        "source_digest": str,
        "source_scope": str,
        "source_file_count": int,
        "captured_at": str,
    }
    for name, expected in required.items():
        if name not in value:
            raise IdentityError(f"identity is missing {name!r}")
        if not isinstance(value[name], expected):
            raise IdentityError(f"identity field {name!r} has an invalid type")
    if value["source"] not in {"git", "filesystem"}:
        raise IdentityError(f"unknown identity source {value['source']!r}")
    if len(value["source_digest"]) != 64 or any(
        character not in "0123456789abcdef" for character in value["source_digest"]
    ):
        raise IdentityError("identity source_digest must be 64 lowercase hex characters")
    if type(value["source_file_count"]) is bool or value["source_file_count"] < 1:
        raise IdentityError("identity source_file_count must be a positive integer")
    return SourceIdentity(**value)


def same_source(left: SourceIdentity, right: SourceIdentity) -> bool:
    """True when both captures describe the same commit, tree, dirtiness and content."""
    return (
        left.source == right.source
        and left.commit_sha == right.commit_sha
        and left.tree_sha == right.tree_sha
        and left.dirty == right.dirty
        and left.worktree_matches_commit == right.worktree_matches_commit
        and left.source_digest == right.source_digest
    )


def same_revision(left: SourceIdentity, right: SourceIdentity) -> bool:
    """Compare the revision and content without requiring a tree proof on both sides."""
    return (
        left.source == right.source
        and left.commit_sha == right.commit_sha
        and left.tree_sha == right.tree_sha
        and left.dirty == right.dirty
        and left.source_digest == right.source_digest
    )
