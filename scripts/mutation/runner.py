"""Isolated, reproducible domain mutation runner.

Protocol per mutant (see AGENTS.md and issue #15):

1. freeze the baseline source identity (commit, tree, per-file SHA-256);
2. copy the tree into a disposable workspace (never mutate the shared tree);
3. run the detecting test on the unmutated workspace (baseline must pass);
4. apply exactly one catalog mutation;
5. prove the exercise: mutated bytes present, baseline snippet absent, and the
   workspace module path is the one actually imported;
6. run the detecting test against the mutant and classify the result;
7. verify the shared tree was never touched and remove the workspace.

Classification: KILLED / SURVIVED / INVALID / INFRASTRUCTURE_ERROR. Syntax and
import errors of the mutant are INVALID, never KILLED; machinery failures are
INFRASTRUCTURE_ERROR, never KILLED.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .catalog import MUTANT_CATALOG, MutantSpec, catalog_digest, validate_catalog

SCHEMA_VERSION = "mutation-campaign/1"
PER_RUN_TIMEOUT_SECONDS = 240

OUTCOME_KILLED = "KILLED"
OUTCOME_SURVIVED = "SURVIVED"
OUTCOME_INVALID = "INVALID"
OUTCOME_INFRASTRUCTURE = "INFRASTRUCTURE_ERROR"


class CampaignError(RuntimeError):
    """Campaign machinery failure; never a substantive mutant result."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _clean_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE", "BASH_FUNC_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
    }
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _run(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=PER_RUN_TIMEOUT_SECONDS,
            env=_clean_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise CampaignError(
            f"command timed out after {PER_RUN_TIMEOUT_SECONDS}s: {command}"
        ) from exc


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", *args] if Path("/usr/bin/git").exists() else ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise CampaignError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _baseline_identity(root: Path) -> dict[str, Any]:
    commit = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    engine_files = {
        spec.file: _sha256_file(root / spec.file)
        for spec in MUTANT_CATALOG
        if (root / spec.file).is_file()
    }
    missing = [spec.file for spec in MUTANT_CATALOG if spec.file not in engine_files]
    if missing:
        raise CampaignError(f"catalog target files missing from the baseline: {missing}")
    return {
        "commit_sha": commit,
        "tree_sha": tree,
        "target_files": engine_files,
    }


def _copy_workspace(root: Path, destination: Path) -> None:
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "cassettes")
    shutil.copytree(root / "python_helper", destination / "python_helper", ignore=ignore)
    shutil.copytree(root / "tests", destination / "tests", ignore=ignore)
    shutil.copytree(root / "scripts", destination / "scripts", ignore=ignore)
    shutil.copy2(root / "pyproject.toml", destination / "pyproject.toml")


def _pytest_command(node_id: str) -> list[str]:
    return [sys.executable, "-m", "pytest", node_id, "-q", "-p", "no:cacheprovider", "--no-cov"]


def _run_detecting_test(
    workspace: Path, node_id: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    command = _pytest_command(node_id)
    proc = _run(command, workspace)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-25:])
    return proc, tail


def _apply_mutation(workspace: Path, spec: MutantSpec) -> dict[str, Any]:
    target = workspace / spec.file
    content = target.read_text(encoding="utf-8")
    occurrences = content.count(spec.find)
    if occurrences != 1:
        raise _MutationNotApplicableError(
            f"{spec.mutant_id}: baseline snippet occurs {occurrences} times in {spec.file}"
        )
    mutated = content.replace(spec.find, spec.replace, 1)
    target.write_text(mutated, encoding="utf-8")
    return {
        "find_sha256": _sha256_bytes(spec.find.encode("utf-8")),
        "replace_sha256": _sha256_bytes(spec.replace.encode("utf-8")),
        "applied": True,
        "mutated_file_sha256": _sha256_file(target),
    }


class _MutationNotApplicableError(Exception):
    """The baseline snippet is not uniquely present: the mutant cannot be applied."""


def _workspace_sanity(workspace: Path, package: str = "python_helper") -> dict[str, Any]:
    """Prove the workspace is the module source actually imported (pre-mutation)."""
    probe = _run(
        [sys.executable, "-c", f"import {package}; print({package}.__file__)"],
        workspace,
    )
    module_file = (probe.stdout or "").strip().splitlines()[-1] if probe.stdout else ""
    return {
        "imported_module_file": module_file,
        "module_resolves_inside_workspace": bool(module_file)
        and module_file.startswith(str(workspace)),
    }


def _exercise_probe(workspace: Path, spec: MutantSpec, baseline_file_sha: str) -> dict[str, Any]:
    """Prove the mutation is really applied to the exercised source bytes."""
    content = (workspace / spec.file).read_bytes()
    changed_bytes = _sha256_bytes(content) != baseline_file_sha
    mutation_present = spec.replace.encode("utf-8") in content if spec.replace else changed_bytes
    return {
        "mutated_snippet_present": mutation_present,
        "baseline_snippet_absent": spec.find.encode("utf-8") not in content,
        "file_changed_vs_baseline": changed_bytes,
    }


def _classify_mutant_run(exit_code: int, tail: str, spec: MutantSpec) -> str:
    if exit_code == 0:
        return OUTCOME_SURVIVED
    if exit_code == 1:
        return OUTCOME_KILLED
    mutant_broken_markers = (
        "ERROR collecting",
        "ImportError",
        "ModuleNotFoundError",
        "SyntaxError",
    )
    if exit_code == 5:
        return OUTCOME_INVALID
    if any(marker in tail for marker in mutant_broken_markers):
        module_hint = spec.file.replace("/", ".").removesuffix(".py")
        if Path(spec.file).stem in tail or module_hint in tail:
            return OUTCOME_INVALID
    return OUTCOME_INFRASTRUCTURE


def _mutant_record(
    spec: MutantSpec,
    applied: dict[str, Any],
    exercise: dict[str, Any],
    sanity: dict[str, Any],
    baseline_proc: subprocess.CompletedProcess[str] | None,
    baseline_tail: str,
    mutant_proc: subprocess.CompletedProcess[str],
    mutant_tail: str,
    duration_ms: int,
) -> dict[str, Any]:
    outcome = _classify_mutant_run(mutant_proc.returncode, mutant_tail, spec)
    if exercise and not (
        exercise.get("mutated_snippet_present", not spec.replace)
        and exercise["baseline_snippet_absent"]
        and exercise["file_changed_vs_baseline"]
        and all(entry["module_resolves_inside_workspace"] for entry in sanity.values())
    ):
        outcome = OUTCOME_INFRASTRUCTURE
    return {
        "id": spec.mutant_id,
        "title": spec.title,
        "family": spec.family,
        "file": spec.file,
        "detecting_test": spec.detecting_test,
        "detecting_assertion": spec.detecting_assertion,
        "rationale": spec.rationale,
        "patch": applied,
        "exercise": exercise,
        "workspace_sanity": sanity,
        "baseline_result": {
            "exit_code": baseline_proc.returncode if baseline_proc else None,
            "stdout_tail": baseline_tail,
            "passed": bool(baseline_proc and baseline_proc.returncode == 0),
        },
        "mutant_result": {
            "command": " ".join(_pytest_command(spec.detecting_test)),
            "exit_code": mutant_proc.returncode,
            "outcome": outcome,
            "stdout_tail": mutant_tail,
            "duration_ms": duration_ms,
        },
    }


def run_campaign(
    root: Path,
    artifact_path: Path | None = None,
    *,
    include_baseline_reports: bool = True,
) -> dict[str, Any]:
    """Execute the full frozen catalog in isolation and return the campaign artifact."""
    validate_catalog()
    root = root.resolve()
    identity = _baseline_identity(root)
    started = time.time()
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + identity["commit_sha"][:8]

    shared_before = {spec.file: _sha256_file(root / spec.file) for spec in MUTANT_CATALOG}

    workspace_root = Path(tempfile.mkdtemp(prefix="ipbox-mutation-"))
    records: list[dict[str, Any]] = []
    try:
        _copy_workspace(root, workspace_root)

        packages = sorted({spec.file.split("/")[0] for spec in MUTANT_CATALOG if "/" in spec.file})
        sanity: dict[str, Any] = {}
        for package in packages:
            probe_result = _workspace_sanity(workspace_root, package)
            if not probe_result["module_resolves_inside_workspace"]:
                raise CampaignError(
                    f"workspace import sanity failed for {package}: "
                    f"{probe_result['imported_module_file']!r}"
                )
            sanity[package] = probe_result
        baseline_cache: dict[str, tuple[subprocess.CompletedProcess[str], str]] = {}
        if include_baseline_reports:
            for node_id in sorted({spec.detecting_test for spec in MUTANT_CATALOG}):
                proc, tail = _run_detecting_test(workspace_root, node_id)
                if proc.returncode != 0:
                    raise CampaignError(
                        f"baseline run of {node_id} failed (exit {proc.returncode}); "
                        "campaign aborted"
                    )
                baseline_cache[node_id] = (proc, tail)

        for spec in MUTANT_CATALOG:
            # Re-copy the pristine target so every mutant starts from the baseline.
            shutil.copy2(root / spec.file, workspace_root / spec.file)
            try:
                applied = _apply_mutation(workspace_root, spec)
            except _MutationNotApplicableError as exc:
                records.append(
                    {
                        "id": spec.mutant_id,
                        "title": spec.title,
                        "family": spec.family,
                        "file": spec.file,
                        "detecting_test": spec.detecting_test,
                        "detecting_assertion": spec.detecting_assertion,
                        "rationale": spec.rationale,
                        "patch": {"applied": False, "error": str(exc)},
                        "exercise": {},
                        "workspace_sanity": sanity,
                        "baseline_result": {"passed": True},
                        "mutant_result": {"outcome": OUTCOME_INVALID, "exit_code": None},
                    }
                )
                continue
            exercise = _exercise_probe(workspace_root, spec, shared_before[spec.file])
            started_at = time.time()
            mutant_proc, mutant_tail = _run_detecting_test(workspace_root, spec.detecting_test)
            duration_ms = int((time.time() - started_at) * 1000)
            baseline_proc, baseline_tail = baseline_cache.get(spec.detecting_test, (None, ""))
            record = _mutant_record(
                spec,
                applied,
                exercise,
                sanity,
                baseline_proc,
                baseline_tail,
                mutant_proc,
                mutant_tail,
                duration_ms,
            )
            record["record_digest"] = _record_digest(record)
            records.append(record)
    finally:
        shutil.rmtree(workspace_root, ignore_errors=True)

    shared_after = {spec.file: _sha256_file(root / spec.file) for spec in MUTANT_CATALOG}
    tree_unchanged = shared_before == shared_after
    if not tree_unchanged:
        raise CampaignError("the shared tree changed during the campaign")

    counts = {
        key: 0
        for key in (
            OUTCOME_KILLED,
            OUTCOME_SURVIVED,
            OUTCOME_INVALID,
            OUTCOME_INFRASTRUCTURE,
        )
    }
    for record in records:
        counts[record["mutant_result"]["outcome"]] += 1
    mandatory = {spec.mutant_id for spec in MUTANT_CATALOG}
    killed_ids = {r["id"] for r in records if r["mutant_result"]["outcome"] == OUTCOME_KILLED}
    verdict = "COMPLETE" if mandatory <= killed_ids else "FAILED"

    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "baseline": identity,
        "catalog_digest": catalog_digest(),
        "catalog_size": len(MUTANT_CATALOG),
        "mutants": records,
        "summary": {
            **counts,
            "total": len(records),
            "mandatory_total": len(mandatory),
            "mandatory_killed": len(mandatory & killed_ids),
            "verdict": verdict,
            "main_tree_unchanged": tree_unchanged,
            "workspace_disposition": "removed",
            "duration_ms": int((time.time() - started) * 1000),
        },
        "limitations": [
            "Bounded 12-mutant domain catalog; not a full mutation score of the engine.",
            "Hashes seal local integrity; they are not a signed attestation.",
            "Substantive kill = the detecting domain test passes on baseline and fails on "
            "the mutant; infrastructure errors never count as kills.",
        ],
    }
    if artifact_path is not None:
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return artifact


def _record_digest(record: dict[str, Any]) -> str:
    payload = json.dumps(
        {key: value for key, value in record.items() if key != "record_digest"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sha256_bytes(payload.encode("utf-8"))
