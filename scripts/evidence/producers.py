"""Run context and producer receipts.

Every claim in the final report must trace back to a real command whose exit code,
start/end time and artifact digests were captured in an isolated run directory.
No module accepts a caller-supplied "passed" flag.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import PRODUCER_RECEIPT_VERSION, RUN_CONTEXT_VERSION
from .identity import SourceIdentity, capture_identity, identity_from_mapping, same_source

RUN_ID_PATTERN = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
PRODUCER_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
RUN_FILE = "run.json"
IDENTITY_AFTER_FILE = "identity-after.json"
RECEIPTS_DIRECTORY = "receipts"


class EvidenceError(RuntimeError):
    """Evidence cannot be produced or accepted."""


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


@dataclass(frozen=True, slots=True)
class RunContext:
    schema_version: str
    run_id: str
    started_at: str
    identity: SourceIdentity


def begin_run(run_dir: Path, root: Path, run_id: str | None = None) -> RunContext:
    """Create or reuse one isolated run directory for a make invocation."""
    resolved_run = run_dir.resolve()
    resolved_run.mkdir(parents=True, exist_ok=True)
    run_file = resolved_run / RUN_FILE
    if run_file.exists():
        context = load_run_context(resolved_run)
        if run_id is not None and context.run_id != run_id:
            raise EvidenceError(
                f"run directory already belongs to {context.run_id}, refusing run id {run_id}"
            )
        return context
    selected = run_id or new_run_id()
    if not RUN_ID_PATTERN.fullmatch(selected):
        raise EvidenceError(f"invalid run id {selected!r}; expected YYYYMMDDTHHMMSSZ-xxxxxxxx")
    context = RunContext(
        schema_version=RUN_CONTEXT_VERSION,
        run_id=selected,
        started_at=utc_now(),
        identity=capture_identity(root),
    )
    payload = {
        "schema_version": context.schema_version,
        "run_id": context.run_id,
        "started_at": context.started_at,
        "identity": context.identity.to_dict(),
    }
    _write_json(run_file, payload)
    return context


def load_run_context(run_dir: Path) -> RunContext:
    path = run_dir / RUN_FILE
    payload = _read_json(path)
    if payload.get("schema_version") != RUN_CONTEXT_VERSION:
        raise EvidenceError(f"{path}: unsupported run context schema")
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.fullmatch(run_id):
        raise EvidenceError(f"{path}: invalid run id")
    started_at = payload.get("started_at")
    if not isinstance(started_at, str):
        raise EvidenceError(f"{path}: invalid started_at")
    identity = identity_from_mapping(payload.get("identity"))
    return RunContext(
        schema_version=RUN_CONTEXT_VERSION,
        run_id=run_id,
        started_at=started_at,
        identity=identity,
    )


def finish_run(run_dir: Path, root: Path) -> SourceIdentity:
    resolved_run = run_dir.resolve()
    load_run_context(resolved_run)
    identity = capture_identity(root)
    _write_json(resolved_run / IDENTITY_AFTER_FILE, identity.to_dict())
    return identity


def load_identity_after(run_dir: Path) -> SourceIdentity:
    return identity_from_mapping(_read_json(run_dir / IDENTITY_AFTER_FILE))


def artifact_path(run_dir: Path, relative: str) -> Path:
    """Resolve an artifact reference without leaving the run directory."""
    if not relative or relative.strip() != relative:
        raise EvidenceError(f"artifact reference {relative!r} is empty or padded")
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise EvidenceError(f"artifact reference {relative!r} escapes the run directory")
    resolved = (run_dir.resolve() / candidate).resolve()
    if resolved == run_dir.resolve() or run_dir.resolve() not in resolved.parents:
        raise EvidenceError(f"artifact reference {relative!r} escapes the run directory")
    return resolved


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def run_producer(
    run_dir: Path,
    root: Path,
    name: str,
    argv: list[str],
    artifacts: tuple[str, ...] = (),
) -> int:
    """Execute one producer, record its receipt, and return its exit code."""
    if not PRODUCER_NAME_PATTERN.fullmatch(name):
        raise EvidenceError(f"invalid producer name {name!r}")
    if not argv or not all(isinstance(item, str) and item for item in argv):
        raise EvidenceError("producer argv must be a non-empty list of strings")
    context = load_run_context(run_dir.resolve())
    resolved_run = run_dir.resolve()
    declared = [artifact_path(resolved_run, relative) for relative in artifacts]
    # Remove declared outputs first so a command that exits zero without writing
    # cannot be receipted for bytes left by an earlier attempt.
    for path in declared:
        if path.is_file():
            path.unlink()
    identity_before = capture_identity(root)
    started_at = utc_now()
    # A producer must not inherit a test harness's coverage instrumentation:
    # subprocess coverage writes a second data file that can invalidate the run.
    child_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_"))
    }
    completed = subprocess.run(
        argv,
        cwd=root,
        env=child_env,
        check=False,
        capture_output=True,
    )
    finished_at = utc_now()
    identity_after = capture_identity(root)
    if completed.stdout:
        sys.stdout.buffer.write(completed.stdout)
        sys.stdout.flush()
    if completed.stderr:
        sys.stderr.buffer.write(completed.stderr)
        sys.stderr.flush()

    artifact_rows: list[dict[str, Any]] = []
    for relative in artifacts:
        path = artifact_path(resolved_run, relative)
        if not path.is_file():
            # Record the absence honestly; the aggregator refuses to treat it as evidence.
            artifact_rows.append({"path": relative, "present": False})
            continue
        digest, size = _sha256_file(path)
        artifact_rows.append({"path": relative, "present": True, "sha256": digest, "bytes": size})

    receipt = {
        "schema_version": PRODUCER_RECEIPT_VERSION,
        "run_id": context.run_id,
        "name": name,
        "argv": list(argv),
        "exit_code": completed.returncode,
        "started_at": started_at,
        "finished_at": finished_at,
        "identity_before": identity_before.to_dict(),
        "identity_after": identity_after.to_dict(),
        "source_stable": same_source(identity_before, identity_after),
        "stdout_sha256": hashlib.sha256(completed.stdout).hexdigest(),
        "stdout_bytes": len(completed.stdout),
        "stderr_sha256": hashlib.sha256(completed.stderr).hexdigest(),
        "stderr_bytes": len(completed.stderr),
        "artifacts": artifact_rows,
    }
    receipts = resolved_run / RECEIPTS_DIRECTORY
    receipts.mkdir(parents=True, exist_ok=True)
    _write_json(receipts / f"{name}.json", receipt)
    return completed.returncode


@dataclass(frozen=True, slots=True)
class ProducerReceipt:
    name: str
    argv: tuple[str, ...]
    exit_code: int
    started_at: str
    finished_at: str
    identity_before: SourceIdentity
    identity_after: SourceIdentity
    artifacts: tuple[dict[str, Any], ...]


def load_receipts(run_dir: Path) -> dict[str, ProducerReceipt]:
    receipts_dir = run_dir.resolve() / RECEIPTS_DIRECTORY
    if not receipts_dir.is_dir():
        return {}
    receipts: dict[str, ProducerReceipt] = {}
    for path in sorted(receipts_dir.glob("*.json")):
        payload = _read_json(path)
        if payload.get("schema_version") != PRODUCER_RECEIPT_VERSION:
            raise EvidenceError(f"{path}: unsupported receipt schema")
        name = payload.get("name")
        if not isinstance(name, str) or not PRODUCER_NAME_PATTERN.fullmatch(name):
            raise EvidenceError(f"{path}: invalid producer name")
        if name in receipts:
            raise EvidenceError(f"duplicate producer receipt for {name!r}")
        argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(i, str) for i in argv):
            raise EvidenceError(f"{path}: invalid argv")
        exit_code = payload.get("exit_code")
        if type(exit_code) is not int:
            raise EvidenceError(f"{path}: exit_code must be an integer")
        started_at = payload.get("started_at")
        finished_at = payload.get("finished_at")
        if not isinstance(started_at, str) or not isinstance(finished_at, str):
            raise EvidenceError(f"{path}: invalid timestamps")
        artifacts = payload.get("artifacts")
        if not isinstance(artifacts, list) or not all(isinstance(a, dict) for a in artifacts):
            raise EvidenceError(f"{path}: invalid artifact list")
        receipts[name] = ProducerReceipt(
            name=name,
            argv=tuple(argv),
            exit_code=exit_code,
            started_at=started_at,
            finished_at=finished_at,
            identity_before=identity_from_mapping(payload.get("identity_before")),
            identity_after=identity_from_mapping(payload.get("identity_after")),
            artifacts=tuple(artifacts),
        )
    return receipts


def verify_receipt_artifacts(
    run_dir: Path,
    receipt: ProducerReceipt,
    run_id: str,
    run_identity: SourceIdentity,
) -> list[str]:
    """Return every integrity problem found in one receipt and its artifacts."""
    problems: list[str] = []
    payload = _read_json(run_dir.resolve() / RECEIPTS_DIRECTORY / f"{receipt.name}.json")
    if payload.get("run_id") != run_id:
        problems.append(
            f"{receipt.name}: receipt belongs to run {payload.get('run_id')!r}, expected {run_id!r}"
        )
    if not same_source(receipt.identity_before, receipt.identity_after):
        problems.append(f"{receipt.name}: source changed during this producer")
    if not same_source(receipt.identity_before, run_identity):
        problems.append(f"{receipt.name}: producer did not start from the run source identity")
    for artifact in receipt.artifacts:
        relative = artifact.get("path")
        if not isinstance(relative, str):
            problems.append(f"{receipt.name}: artifact path missing")
            continue
        try:
            path = artifact_path(run_dir, relative)
        except EvidenceError as exc:
            problems.append(f"{receipt.name}: {exc}")
            continue
        present = artifact.get("present")
        if present is not True:
            problems.append(f"{receipt.name}: required artifact {relative!r} was not produced")
            continue
        if not path.is_file():
            problems.append(f"{receipt.name}: artifact {relative!r} disappeared")
            continue
        digest, size = _sha256_file(path)
        if artifact.get("sha256") != digest:
            problems.append(f"{receipt.name}: artifact {relative!r} sha256 mismatch")
        if artifact.get("bytes") != size:
            problems.append(f"{receipt.name}: artifact {relative!r} size mismatch")
    return problems


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise EvidenceError(f"missing {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise EvidenceError(f"{path} must contain a JSON object")
    return payload


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def receipt_to_dict(receipt: ProducerReceipt) -> dict[str, Any]:
    return asdict(receipt)
