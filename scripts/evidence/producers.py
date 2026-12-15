"""Run context and producer receipts.

Every claim in the final report must trace back to a real command whose exit code,
start/end time and artifact digests were captured in an isolated run directory.
No module accepts a caller-supplied "passed" flag.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

try:  # POSIX lifecycle lock; the supported gates run on Linux/WSL.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from . import PRODUCER_RECEIPT_VERSION, RUN_CONTEXT_VERSION, execution
from .contracts import (
    CONTRACT_BY_NAME,
    contract_problems,
    normalize_argv,
    required_artifacts,
)
from .identity import (
    SourceIdentity,
    capture_identity,
    identity_from_mapping,
    same_revision,
    same_source,
)

RUN_ID_PATTERN = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
PRODUCER_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
RUN_FILE = "run.json"
IDENTITY_AFTER_FILE = "identity-after.json"
RECEIPTS_DIRECTORY = "receipts"
LEASES_DIRECTORY = "producer-leases"
PROTECTED_TOP_LEVEL = frozenset({RECEIPTS_DIRECTORY, LEASES_DIRECTORY, ".lifecycle.lock"})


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
    root: Path
    identity: SourceIdentity


def begin_run(run_dir: Path, root: Path, run_id: str | None = None) -> RunContext:
    """Create or reuse one isolated run directory for a make invocation."""
    resolved_run = run_dir.resolve()
    resolved_run.mkdir(parents=True, exist_ok=True)
    run_file = resolved_run / RUN_FILE
    if (resolved_run / IDENTITY_AFTER_FILE).exists():
        raise EvidenceError(f"run directory {resolved_run} is already finalized")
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
        root=root.resolve(),
        identity=capture_identity(root),
    )
    payload = {
        "schema_version": context.schema_version,
        "run_id": context.run_id,
        "started_at": context.started_at,
        "root": str(context.root),
        "identity": context.identity.to_dict(),
    }
    _write_json(run_file, payload)
    return context


def load_run_context(run_dir: Path) -> RunContext:
    path = confined_metadata_path(run_dir, RUN_FILE)
    payload = _read_json(path)
    if payload.get("schema_version") != RUN_CONTEXT_VERSION:
        raise EvidenceError(f"{path}: unsupported run context schema")
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.fullmatch(run_id):
        raise EvidenceError(f"{path}: invalid run id")
    started_at = payload.get("started_at")
    if not isinstance(started_at, str):
        raise EvidenceError(f"{path}: invalid started_at")
    root_value = payload.get("root")
    if not isinstance(root_value, str) or not root_value.strip():
        raise EvidenceError(f"{path}: invalid run root")
    root = Path(root_value)
    if not root.is_absolute():
        raise EvidenceError(f"{path}: run root must be absolute")
    identity = identity_from_mapping(payload.get("identity"))
    return RunContext(
        schema_version=RUN_CONTEXT_VERSION,
        run_id=run_id,
        started_at=started_at,
        root=root,
        identity=identity,
    )


def finish_run(run_dir: Path, root: Path) -> SourceIdentity:
    resolved_run = run_dir.resolve()
    context = load_run_context(resolved_run)
    if root.resolve() != context.root.resolve():
        raise EvidenceError(
            f"finalization root {root} differs from the recorded run root {context.root}"
        )
    with run_lifecycle_lock(resolved_run):
        if (resolved_run / IDENTITY_AFTER_FILE).exists():
            raise EvidenceError(f"run directory {resolved_run} is already finalized")
        leases = active_leases(resolved_run)
        if leases:
            raise EvidenceError(
                f"run directory {resolved_run} still has active producers: "
                f"{[path.name for path in leases]}"
            )
        identity = capture_identity(root)
        _write_json(resolved_run / IDENTITY_AFTER_FILE, identity.to_dict())
    return identity


def load_identity_after(run_dir: Path) -> SourceIdentity:
    return identity_from_mapping(_read_json(confined_metadata_path(run_dir, IDENTITY_AFTER_FILE)))


def confined_metadata_path(run_dir: Path, relative: str) -> Path:
    """Resolve a run metadata file with the same confinement as artifacts."""
    path = artifact_path(run_dir, relative)
    if not path.is_file():
        raise EvidenceError(f"missing {relative}")
    if path.stat().st_nlink != 1:
        raise EvidenceError(f"{relative}: metadata file is hardlinked")
    return path


def artifact_path(run_dir: Path, relative: str) -> Path:
    """Resolve an artifact reference without leaving the run directory."""
    if not relative or relative.strip() != relative:
        raise EvidenceError(f"artifact reference {relative!r} is empty or padded")
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise EvidenceError(f"artifact reference {relative!r} escapes the run directory")
    unresolved = run_dir.resolve() / candidate
    if unresolved.is_symlink():
        raise EvidenceError(f"artifact reference {relative!r} is a symlink")
    resolved = unresolved.resolve()
    if resolved == run_dir.resolve() or run_dir.resolve() not in resolved.parents:
        raise EvidenceError(f"artifact reference {relative!r} escapes the run directory")
    if any(part.is_symlink() for part in unresolved.parents if run_dir.resolve() in part.parents):
        raise EvidenceError(f"artifact reference {relative!r} passes through a symlink")
    return resolved


def is_protected_artifact(relative: str) -> bool:
    normalized = PurePosixPath(relative).as_posix()
    parts = PurePosixPath(normalized).parts
    return normalized in {RUN_FILE, IDENTITY_AFTER_FILE} or (
        bool(parts) and parts[0] in PROTECTED_TOP_LEVEL
    )


def _reject_symlink_ancestors(root: Path, relative: str) -> None:
    current = root.resolve()
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise EvidenceError(f"producer script path {relative!r} passes through a symlink")


def _python_like(value: str) -> bool:
    name = Path(value).name
    return name in {"python", "python3"} or name.startswith("python3.")


def resolve_producer_argv(argv: list[str], root: Path) -> list[str]:
    """Execute the validated command representation, never a shell wrapper."""
    if not argv:
        raise EvidenceError("producer argv must be non-empty")
    first = argv[0]
    if first.endswith(".sh"):
        normalized = normalize_argv(list(argv))
        relative = normalized[0]
        _reject_symlink_ancestors(root, relative)
        canonical = (root / relative).resolve()
        script = Path(first)
        if not script.is_absolute():
            script = root / script
        if script.resolve() != canonical:
            raise EvidenceError(f"producer script {first!r} is not the canonical script")
        if not script.is_file():
            raise EvidenceError(f"producer script {first!r} does not exist")
        if not os.access(script, os.X_OK):
            raise EvidenceError(f"producer script {first!r} is not executable")
        return execution.script_execution(script)
    if not _python_like(first):
        return list(argv)
    resolved = first if os.path.isabs(first) else shutil.which(first)
    if resolved is None:
        raise EvidenceError(f"producer executable {first!r} is not on PATH")
    if os.path.realpath(resolved) != os.path.realpath(sys.executable):
        raise EvidenceError(
            f"producer interpreter {resolved} differs from the recording interpreter "
            f"{sys.executable}"
        )
    return [sys.executable, *argv[1:]]


@contextlib.contextmanager
def run_lifecycle_lock(run_dir: Path) -> Any:
    """Serialize lease acquisition, receipt publication and finalization."""
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        yield
        return
    descriptor = os.open(run_dir.resolve() / ".lifecycle.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def active_leases(run_dir: Path) -> list[Path]:
    """Return every lease. Abandoned leases fail closed until a new run is used."""
    directory = run_dir.resolve() / LEASES_DIRECTORY
    if not directory.is_dir():
        return []
    return [path for path in directory.iterdir() if path.is_file()]


def bind_output_paths(name: str, argv: list[str], run_dir: Path, root: Path) -> None:
    """Require output options to point at the declared artifact inside the run."""
    contract = CONTRACT_BY_NAME.get(name)
    if contract is None:
        return
    for option, artifact in contract.output_bindings:
        occurrences = [item for item in argv if item == option or item.startswith(f"{option}=")]
        if len(occurrences) != 1 or occurrences[0] == option or occurrences[0] == f"{option}=":
            raise EvidenceError(f"{name}: {option} must be given once with an attached value")
        values = [occurrences[0].split("=", 1)[1]]
        expected = artifact_path(run_dir, artifact)
        value_path = Path(values[0])
        if not value_path.is_absolute():
            value_path = root / value_path
        if value_path.resolve() != expected:
            raise EvidenceError(f"{name}: {option} must point to {artifact}")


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
    if name in CONTRACT_BY_NAME:
        problems = contract_problems(name, argv)
        if problems:
            raise EvidenceError("; ".join(problems))
    context = load_run_context(run_dir.resolve())
    resolved_run = run_dir.resolve()
    if root.resolve() != context.root.resolve():
        raise EvidenceError(
            f"{name}: producer root {root} differs from the recorded run root {context.root}"
        )
    if (resolved_run / IDENTITY_AFTER_FILE).exists():
        raise EvidenceError(f"run directory {resolved_run} is already finalized")
    bind_output_paths(name, argv, resolved_run, root)
    executed_argv = resolve_producer_argv(list(argv), root)
    recorded_argv = (
        [normalize_argv(list(argv))[0]] if argv[0].endswith(".sh") else list(executed_argv)
    )
    lease = resolved_run / LEASES_DIRECTORY / f"{name}.json"
    lease.parent.mkdir(parents=True, exist_ok=True)
    with run_lifecycle_lock(resolved_run):
        if (resolved_run / IDENTITY_AFTER_FILE).exists():
            raise EvidenceError(f"run directory {resolved_run} is already finalized")
        receipt_path = resolved_run / RECEIPTS_DIRECTORY / f"{name}.json"
        if receipt_path.exists():
            raise EvidenceError(f"{name}: a producer receipt already exists")
        try:
            descriptor = os.open(lease, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise EvidenceError(f"{name}: a producer lease already exists") from exc
        os.write(
            descriptor,
            json.dumps({"name": name, "pid": os.getpid(), "started_at": utc_now()}).encode(),
        )
        os.close(descriptor)
    declared_names = tuple(dict.fromkeys((*artifacts, *required_artifacts(name))))
    for relative in declared_names:
        if is_protected_artifact(relative):
            raise EvidenceError(f"{name}: artifact {relative!r} is protected run state")
    declared = [artifact_path(resolved_run, relative) for relative in declared_names]
    # Remove declared outputs first so a command that exits zero without writing
    # cannot be receipted for bytes left by an earlier attempt.
    for path in declared:
        if path.is_file():
            path.unlink()
    identity_before = capture_identity(root)
    started_at = utc_now()
    # A producer must not inherit a test harness's coverage instrumentation:
    # subprocess coverage writes a second data file that can invalidate the run.
    child_env = execution.clean_environment()
    child_env.pop("OPENROUTER_API_KEY", None)
    child_env.pop("LLM_PAID_RUN_CONFIRMATION", None)
    child_env["VCR_MODE"] = "playback"
    child_env["PYTHON"] = sys.executable
    child_env["EVIDENCE_RUN_DIR"] = str(resolved_run)
    child_env["EVIDENCE_RUN_ID"] = context.run_id
    # Lets producer-side tooling (e.g. the mutation campaign) persist extra
    # declared artifacts only under their owning producer.
    child_env["EVIDENCE_PRODUCER"] = name
    child_env["PATH"] = execution.producer_path()
    try:
        completed = subprocess.run(
            executed_argv,
            cwd=root,
            env=child_env,
            check=False,
            capture_output=True,
        )
    except BaseException:
        # The producer may still be running (e.g. a stopped shell); keep the
        # lease so finalization stays blocked.
        raise
    finished_at = utc_now()
    identity_after = capture_identity(root)
    if completed.stdout:
        sys.stdout.buffer.write(completed.stdout)
        sys.stdout.flush()
    if completed.stderr:
        sys.stderr.buffer.write(completed.stderr)
        sys.stderr.flush()

    artifact_rows: list[dict[str, Any]] = []
    for relative in declared_names:
        path = artifact_path(resolved_run, relative)
        if not path.is_file():
            # Record the absence honestly; the aggregator refuses to treat it as evidence.
            artifact_rows.append({"path": relative, "present": False})
            continue
        digest, size = _sha256_file(path)
        artifact_rows.append({"path": relative, "present": True, "sha256": digest, "bytes": size})

    missing_required = [
        row["path"]
        for row in artifact_rows
        if row.get("present") is not True and row.get("path") in set(required_artifacts(name))
    ]
    effective_code = completed.returncode
    if missing_required and effective_code == 0:
        print(
            f"evidence: {name} did not produce required artifact(s): {missing_required}",
            file=sys.stderr,
        )
        effective_code = 1
    receipt = {
        "schema_version": PRODUCER_RECEIPT_VERSION,
        "run_id": context.run_id,
        "name": name,
        "argv": recorded_argv,
        "executed_argv": list(executed_argv),
        "exit_code": effective_code,
        "started_at": started_at,
        "finished_at": finished_at,
        "identity_before": identity_before.to_dict(),
        "identity_after": identity_after.to_dict(),
        "source_stable": same_source(identity_before, identity_after),
        "python": python_identity(),
        "contract": name if name in CONTRACT_BY_NAME else None,
        "stdout_sha256": hashlib.sha256(completed.stdout).hexdigest(),
        "stdout_bytes": len(completed.stdout),
        "stderr_sha256": hashlib.sha256(completed.stderr).hexdigest(),
        "stderr_bytes": len(completed.stderr),
        "artifacts": artifact_rows,
    }
    with run_lifecycle_lock(resolved_run):
        if (resolved_run / IDENTITY_AFTER_FILE).exists():
            lease.unlink(missing_ok=True)
            raise EvidenceError(f"run directory {resolved_run} was finalized during the producer")
        receipts = resolved_run / RECEIPTS_DIRECTORY
        receipts.mkdir(parents=True, exist_ok=True)
        _write_json(receipts / f"{name}.json", receipt)
        lease.unlink(missing_ok=True)
    return effective_code


def python_identity() -> dict[str, str]:
    return {
        "implementation": platform.python_implementation(),
        "version": platform.python_version(),
    }


def python_executable_problem(argv: tuple[str, ...] | list[str]) -> str | None:
    """Require a python producer to run under the same interpreter as the wrapper."""
    if not argv:
        return "empty argv"
    first = argv[0]
    if not _python_like(first):
        return None
    resolved = first if os.path.isabs(first) else shutil.which(first)
    if resolved is None:
        return f"producer executable {first!r} is not on PATH"
    if os.path.realpath(resolved) != os.path.realpath(sys.executable):
        return (
            f"producer interpreter {resolved} differs from the recording interpreter "
            f"{sys.executable}"
        )
    return None


@dataclass(frozen=True, slots=True)
class ProducerReceipt:
    name: str
    argv: tuple[str, ...]
    executed_argv: tuple[str, ...]
    exit_code: int
    started_at: str
    finished_at: str
    identity_before: SourceIdentity
    identity_after: SourceIdentity
    python: dict[str, str]
    source_stable: bool
    artifacts: tuple[dict[str, Any], ...]


def load_receipts(run_dir: Path) -> dict[str, ProducerReceipt]:
    receipts_dir = run_dir.resolve() / RECEIPTS_DIRECTORY
    if not receipts_dir.is_dir():
        return {}
    receipts: dict[str, ProducerReceipt] = {}
    for candidate in sorted(receipts_dir.iterdir()):
        if candidate.is_symlink() or not candidate.is_file():
            raise EvidenceError(f"{candidate}: receipt must be a regular file")
        path = confined_metadata_path(run_dir, f"{RECEIPTS_DIRECTORY}/{candidate.name}")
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
        executed_argv = payload.get("executed_argv")
        if (
            not isinstance(executed_argv, list)
            or not executed_argv
            or not all(isinstance(i, str) and i for i in executed_argv)
        ):
            raise EvidenceError(f"{path}: invalid executed argv")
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
        python = payload.get("python")
        if not isinstance(python, dict) or set(python) != {"implementation", "version"}:
            raise EvidenceError(f"{path}: invalid python identity")
        if not all(isinstance(value, str) and value for value in python.values()):
            raise EvidenceError(f"{path}: invalid python identity")
        source_stable = payload.get("source_stable")
        if not isinstance(source_stable, bool):
            raise EvidenceError(f"{path}: source_stable must be a boolean")
        receipts[name] = ProducerReceipt(
            name=name,
            argv=tuple(argv),
            executed_argv=tuple(executed_argv),
            exit_code=exit_code,
            started_at=started_at,
            finished_at=finished_at,
            identity_before=identity_from_mapping(payload.get("identity_before")),
            identity_after=identity_from_mapping(payload.get("identity_after")),
            python=dict(python),
            source_stable=source_stable,
            artifacts=tuple(artifacts),
        )
    return receipts


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and require an explicit timezone."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceError(f"invalid ISO-8601 timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        raise EvidenceError(f"timestamp {value!r} has no timezone")
    return parsed


def artifact_identity(path: Path) -> tuple[int, int]:
    """Return the device/inode pair so hardlink aliases can be detected."""
    stat = path.stat()
    return (stat.st_dev, stat.st_ino)


def verify_receipt_artifacts(
    run_dir: Path,
    receipt: ProducerReceipt,
    run_id: str,
    run_identity: SourceIdentity,
    *,
    root: Path,
    run_python: dict[str, str],
    run_started_at: str,
    run_finished_at: str,
) -> list[str]:
    """Return every integrity problem found in one receipt and its artifacts."""
    problems: list[str] = []
    try:
        receipt_path = artifact_path(run_dir, f"{RECEIPTS_DIRECTORY}/{receipt.name}.json")
        payload = _read_json(receipt_path)
    except EvidenceError as exc:
        return [f"{receipt.name}: {exc}"]
    try:
        bind_output_paths(receipt.name, list(receipt.argv), run_dir, root)
    except EvidenceError as exc:
        problems.append(f"{receipt.name}: {exc}")
    if payload.get("run_id") != run_id:
        problems.append(
            f"{receipt.name}: receipt belongs to run {payload.get('run_id')!r}, expected {run_id!r}"
        )
    problems.extend(contract_problems(receipt.name, receipt.argv))
    try:
        resolve_producer_argv(list(receipt.argv), root)
    except EvidenceError as exc:
        problems.append(f"{receipt.name}: {exc}")
    if not receipt.source_stable or not same_source(
        receipt.identity_before, receipt.identity_after
    ):
        problems.append(f"{receipt.name}: source changed during this producer")
    if not same_revision(receipt.identity_before, run_identity):
        problems.append(f"{receipt.name}: producer did not start from the run source revision")
    if receipt.python != run_python:
        problems.append(f"{receipt.name}: producer used a different Python interpreter")
    interpreter_problem = python_executable_problem(receipt.executed_argv)
    if interpreter_problem:
        problems.append(f"{receipt.name}: {interpreter_problem}")
    if receipt.name in CONTRACT_BY_NAME:
        try:
            expected_argv = resolve_producer_argv(list(receipt.argv), root)
        except EvidenceError as exc:
            problems.append(f"{receipt.name}: {exc}")
        else:
            if list(receipt.executed_argv) != expected_argv:
                problems.append(
                    f"{receipt.name}: executed command does not match the canonical command"
                )
    try:
        started = parse_timestamp(receipt.started_at)
        finished = parse_timestamp(receipt.finished_at)
        window_start = parse_timestamp(run_started_at)
        window_end = parse_timestamp(run_finished_at)
    except EvidenceError as exc:
        problems.append(f"{receipt.name}: {exc}")
    else:
        if not (window_start <= started <= finished <= window_end):
            problems.append(f"{receipt.name}: receipt timestamps fall outside the run window")

    declared = {
        artifact.get("path")
        for artifact in receipt.artifacts
        if isinstance(artifact.get("path"), str)
    }
    for required in required_artifacts(receipt.name):
        if required not in declared:
            problems.append(f"{receipt.name}: required artifact {required!r} is not declared")
    seen_paths: set[str] = set()
    seen_inodes: dict[tuple[int, int], str] = {}
    for artifact in receipt.artifacts:
        relative = artifact.get("path")
        if not isinstance(relative, str):
            problems.append(f"{receipt.name}: artifact path missing")
            continue
        if is_protected_artifact(relative):
            problems.append(f"{receipt.name}: artifact {relative!r} is protected run state")
            continue
        if relative in seen_paths:
            problems.append(f"{receipt.name}: artifact {relative!r} is declared twice")
            continue
        seen_paths.add(relative)
        try:
            path = artifact_path(run_dir, relative)
        except EvidenceError as exc:
            problems.append(f"{receipt.name}: {exc}")
            continue
        if artifact.get("present") is not True:
            problems.append(f"{receipt.name}: required artifact {relative!r} was not produced")
            continue
        if not path.is_file():
            problems.append(f"{receipt.name}: artifact {relative!r} disappeared")
            continue
        identity = artifact_identity(path)
        if identity in seen_inodes:
            problems.append(
                f"{receipt.name}: artifacts {seen_inodes[identity]!r} and {relative!r} are aliases"
            )
        seen_inodes[identity] = relative
        if path.stat().st_nlink != 1:
            problems.append(f"{receipt.name}: artifact {relative!r} is hardlinked")
        digest, size = _sha256_file(path)
        if artifact.get("sha256") != digest:
            problems.append(f"{receipt.name}: artifact {relative!r} sha256 mismatch")
        if artifact.get("bytes") != size:
            problems.append(f"{receipt.name}: artifact {relative!r} size mismatch")
    return problems


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise EvidenceError(f"duplicate JSON key {key!r}")
        seen[key] = value
    return seen


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise EvidenceError(f"missing {path}")
    try:
        payload = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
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
