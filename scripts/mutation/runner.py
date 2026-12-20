"""Isolated, reproducible domain mutation runner.

Protocol per mutant (see AGENTS.md and issue #15):

1. freeze the baseline identity with the #19 source-identity mechanism
   (``capture_identity``): git identity requires a clean, verified worktree;
   a git-free source archive falls back to the filesystem digest;
2. copy the tree into a disposable workspace (never mutate the shared tree);
3. run the detecting test on the unmutated workspace (baseline must pass);
4. verify the workspace matches the baseline, then apply exactly ONE catalog
   mutation and immediately restore afterwards — no cross-mutant contamination;
5. prove the exercise twice: byte-level (mutated bytes present, baseline
   absent) and IN-PROCESS — a visibility plugin loaded by the detecting
   subprocess records what importlib actually served for the target module;
   a stale view is retried once on a fresh workspace and otherwise reported
   as INFRASTRUCTURE_ERROR, never as a kill;
6. run the detecting test against the mutant; a substantive kill requires the
   exact detecting test to fail during its call phase with an assertion or an
   explicit pytest failure — never a runtime crash of the mutant;
7. verify the shared tree was never touched, verify workspace removal, and
   account for every catalog mutant (KILLED / SURVIVED / INVALID /
   INFRASTRUCTURE_ERROR / NOT_RUN).

Classification is fail-closed: syntax/import/config errors, runtime crashes,
timeouts and machinery failures are never KILLED.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from scripts.evidence.identity import capture_identity_with_inventory

from .catalog import (
    MANDATORY_MUTANT_IDS,
    MUTANT_CATALOG,
    MutantSpec,
    catalog_digest,
    validate_catalog,
)

SCHEMA_VERSION = "mutation-campaign/1"
PER_RUN_TIMEOUT_SECONDS = 240

OUTCOME_KILLED = "KILLED"
OUTCOME_SURVIVED = "SURVIVED"
OUTCOME_INVALID = "INVALID"
OUTCOME_INFRASTRUCTURE = "INFRASTRUCTURE_ERROR"
OUTCOME_NOT_RUN = "NOT_RUN"

FAILED_SUMMARY_PATTERN = re.compile(r"^FAILED (\S+)", re.MULTILINE)
# Pytest indents traceback lines to the source level, so "E<spaces>assert".
# "Failed:" covers pytest.raises(...) detections (DID NOT RAISE).
ASSERT_LINE_PATTERN = re.compile(r"^\s*E\s+(assert\b|AssertionError|Failed:)", re.MULTILINE)
EXCEPTION_LINE_PATTERN = re.compile(
    r"^\s*E\s+(NameError|TypeError|KeyError|AttributeError|ValueError|"
    r"ZeroDivisionError|IndexError|ImportError|ModuleNotFoundError|"
    r"RuntimeError|RecursionError|OSError)\b",
    re.MULTILINE,
)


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
        # PYTEST_* is stripped so an inherited PYTEST_ADDOPTS (e.g. --setup-only)
        # can never suppress the detecting test's call phase.
        if not key.startswith(("COV_CORE", "BASH_FUNC_", "PYTEST_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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


def _baseline_identity_with_inventory(
    root: Path,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the identity dict AND the inventory from the SAME byte snapshot."""
    identity, inventory = capture_identity_with_inventory(root, verify_tree=True)
    if identity.source == "git":
        if identity.dirty or identity.worktree_matches_commit is not True:
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout
            raise CampaignError(
                "campaign requires an exact, clean source tree: a dirty worktree or "
                f"uncommitted changes would be mislabeled with the HEAD identity "
                f"(dirty={identity.dirty}, "
                f"worktree_matches_commit={identity.worktree_matches_commit}) "
                f"status={status[:500]!r}"
            )
        return (
            {
                "source": "git",
                "commit_sha": identity.commit_sha,
                "tree_sha": identity.tree_sha,
                "source_digest": identity.source_digest,
                "source_file_count": identity.source_file_count,
            },
            inventory,
        )
    return (
        {
            "source": "filesystem",
            "commit_sha": None,
            "tree_sha": None,
            "source_digest": identity.source_digest,
            "source_file_count": identity.source_file_count,
        },
        inventory,
    )


def _reject_symlinks(root: Path) -> None:
    """Fail closed: the executable trees must contain no symbolic links.

    ``copytree`` can preserve links that escape the verified inventory, so the
    campaign refuses to run instead of copying an unverifiable workspace.
    """
    offenders: list[str] = []
    for base in _SOURCE_TREES:
        base_dir = root / base
        if base_dir.is_symlink():
            offenders.append(base)
            continue
        if not base_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
            for name in [*dirnames, *filenames]:
                candidate = Path(dirpath) / name
                if candidate.is_symlink():
                    offenders.append(candidate.relative_to(root).as_posix())
    if (root / "pyproject.toml").is_symlink():
        offenders.append("pyproject.toml")
    if offenders:
        raise CampaignError(
            "executable source trees must not contain symbolic links; "
            f"refusing to copy an unverifiable workspace: {sorted(offenders)[:10]}"
        )


def _copy_workspace(root: Path, destination: Path, manifest: dict[str, str]) -> None:
    """Copy exactly the verified manifest; the copy equals the manifest by construction.

    Fresh mtimes (``shutil.copy``, not ``copy2``): stale-mtime imports are one
    classic way a mutated workspace silently imports baseline code.
    """
    for relative in manifest:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(root / relative, target)


# Runtime/generated state inside the source trees: never copied, never part
# of the executable projection. ``cassettes`` is the generated VCR matrix;
# ``.vcr-publication`` is the #14 publication coordination area (staging,
# journals, locks).
_COPY_IGNORE_PARTS = frozenset({"__pycache__", "cassettes", ".vcr-publication"})
_SOURCE_TREES = ("python_helper", "tests", "scripts")


def _iter_tree_files(root: Path) -> list[str]:
    """Enumerate source-tree files with the SAME policy as the workspace copy:
    no descent into ignored or symlinked directories, no .pyc files."""
    found: list[str] = []
    for base in _SOURCE_TREES:
        base_dir = root / base
        if not base_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
            dirnames[:] = sorted(name for name in dirnames if name not in _COPY_IGNORE_PARTS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix == ".pyc":
                    continue
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


def _executable_projection(inventory: dict[str, str]) -> set[str]:
    """Expected executable file set, derived from the identity inventory ONLY.

    Applying the workspace inclusion policy to inventory keys (never to a disk
    walk) binds the manifest to the captured snapshot: a file the identity
    recorded cannot silently vanish from the manifest just because it was
    missing during a later traversal.
    """
    projected: set[str] = set()
    if "pyproject.toml" in inventory:
        projected.add("pyproject.toml")
    for relative in inventory:
        parts = Path(relative).parts
        if not parts or parts[0] not in _SOURCE_TREES:
            continue
        if _COPY_IGNORE_PARTS & set(parts[:-1]):
            continue
        if parts[-1].endswith(".pyc"):
            continue
        projected.add(relative)
    return projected


def _workspace_manifest_from_inventory(inventory: dict[str, str], root: Path) -> dict[str, str]:
    """Derive the executable manifest from the identity snapshot inventory.

    Membership comes from the inventory projection; the disk walk is compared
    against it in BOTH directions so neither an inventory file missing on disk
    nor an unrecorded disk file can be executed under the captured identity.
    """
    expected = _executable_projection(inventory)
    observed = set(_iter_tree_files(root))
    if (root / "pyproject.toml").is_file():
        observed.add("pyproject.toml")
    missing = sorted(expected - observed)
    unexpected = sorted(observed - expected)
    if missing or unexpected:
        raise CampaignError(
            "executable file set differs from the recorded identity snapshot; "
            f"missing on disk: {missing[:10]}, outside the snapshot: {unexpected[:10]}"
        )
    return {relative: inventory[relative] for relative in sorted(expected)}


def _workspace_manifest(root: Path) -> dict[str, str]:
    """Hash every executable file on disk (convenience for tests/verification).

    run_campaign itself derives its manifest from the identity inventory
    (``_workspace_manifest_from_inventory``) so the manifest and the recorded
    identity share one byte snapshot.
    """
    manifest = {relative: _sha256_file(root / relative) for relative in _iter_tree_files(root)}
    manifest["pyproject.toml"] = _sha256_file(root / "pyproject.toml")
    return manifest


def _verify_workspace_copy(workspace: Path, manifest: dict[str, str]) -> None:
    expected = set(manifest)
    observed = set(_iter_tree_files(workspace))
    if (workspace / "pyproject.toml").is_file():
        observed.add("pyproject.toml")
    unexpected = sorted(observed - expected)
    missing = sorted(expected - observed)
    if unexpected or missing:
        raise CampaignError(
            "copied workspace file set differs from the captured source identity; "
            f"unexpected: {unexpected[:10]}, missing: {missing[:10]}"
        )
    drift = [
        relative
        for relative, digest in manifest.items()
        if _sha256_file(workspace / relative) != digest
    ]
    if drift:
        raise CampaignError(
            "copied workspace does not match the captured source identity; "
            f"drifted files: {drift[:10]}"
        )


def _pytest_command(node_id: str, plugin_module: str | None = None) -> list[str]:
    command = [sys.executable, "-m", "pytest", node_id, "-q", "-p", "no:cacheprovider", "--no-cov"]
    if plugin_module:
        command.extend(["-p", plugin_module])
    return command


def _run_detecting_test(
    workspace: Path, node_id: str, plugin_module: str | None = None
) -> tuple[subprocess.CompletedProcess[str], str]:
    command = _pytest_command(node_id, plugin_module)
    proc = _run(command, workspace)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-80:])
    return proc, tail


class _MutationNotApplicableError(Exception):
    """The baseline snippet is not uniquely present: the mutant cannot be applied."""


def _workspace_target_digests(workspace: Path, baseline: dict[str, str]) -> dict[str, str]:
    return {file: _sha256_file(workspace / file) for file in baseline}


def _assert_workspace_matches_baseline(workspace: Path, baseline_targets: dict[str, str]) -> None:
    observed = _workspace_target_digests(workspace, baseline_targets)
    if observed != baseline_targets:
        drifted = [file for file, sha in observed.items() if baseline_targets[file] != sha]
        raise CampaignError(
            f"workspace does not match the baseline before mutation; drifted files: {drifted}"
        )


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
    os.utime(target, None)
    return {
        "find_sha256": _sha256_bytes(spec.find.encode("utf-8")),
        "replace_sha256": _sha256_bytes(spec.replace.encode("utf-8")),
        "applied": True,
        "mutated_file_sha256": _sha256_file(target),
    }


def _restore_target(root: Path, workspace: Path, spec: MutantSpec) -> None:
    shutil.copy(root / spec.file, workspace / spec.file)
    os.utime(workspace / spec.file, None)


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


def _module_name(spec: MutantSpec) -> str:
    return spec.file.replace("/", ".").removesuffix(".py")


def _read_json_if_exists(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_visibility_plugin(
    workspace: Path,
    spec: MutantSpec,
    marker_path: Path,
    dump_path: Path,
) -> str:
    """Generate a generic pytest plugin that, INSIDE the detecting subprocess:

    * records structured per-report results (nodeid, phase, outcome) for the
      exact detecting node, so classification uses pytest reports instead of
      parsing stdout text;
    * proves via importlib that the target module is served from inside the
      workspace with the mutated source (catches stale views).
    """
    module_name = _module_name(spec)
    plugin = workspace / "mutation_visibility_probe.py"
    plugin.write_text(
        "import importlib.util\n"
        "import json\n"
        "import os\n"
        "import sys\n"
        "\n"
        "import pytest\n"
        "\n"
        "reports = []\n"
        "\n"
        "\n"
        "@pytest.hookimpl(wrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    rep = yield\n"
        "    nodeid = item.nodeid\n"
        f"    target = {spec.detecting_test!r}\n"
        "    matched = (\n"
        "        nodeid == target\n"
        "        or nodeid.startswith(target + '[')\n"
        "        or nodeid.startswith(target + ' ')\n"
        "    )\n"
        "    if matched:\n"
        "        exception_type = None\n"
        "        if rep.when == 'call' and call.excinfo is not None:\n"
        "            exception_type = call.excinfo.typename\n"
        "        head = ''\n"
        "        if rep.longrepr is not None:\n"
        "            try:\n"
        "                head = str(rep.longrepr)[-1500:]\n"
        "            except Exception:\n"
        "                head = ''\n"
        "        reports.append(\n"
        "            {'nodeid': nodeid, 'when': rep.when, 'outcome': rep.outcome,\n"
        "             'exception_type': exception_type, 'longrepr_head': head}\n"
        "        )\n"
        "    return rep\n"
        "\n"
        "\n"
        "def pytest_sessionfinish(session, exitstatus):\n"
        f"    module_name = {module_name!r}\n"
        f"    has_replace = {bool(spec.replace)!r}\n"
        f"    find = {spec.find!r}\n"
        f"    replace = {spec.replace!r}\n"
        f"    workspace = {str(workspace)!r}\n"
        f"    marker_path = {str(marker_path)!r}\n"
        f"    dump_path = {str(dump_path)!r}\n"
        "    spec_obj = importlib.util.find_spec(module_name)\n"
        "    loaded = sys.modules.get(module_name)\n"
        "    loaded_file = getattr(loaded, '__file__', '') or ''\n"
        "    origin = loaded_file or (spec_obj.origin if spec_obj else '')\n"
        "    source = ''\n"
        "    if origin and os.path.exists(origin):\n"
        "        with open(origin, 'rb') as handle:\n"
        "            source = handle.read().decode('utf-8', errors='replace')\n"
        "    mutated = replace in source if has_replace else (find not in source)\n"
        "    baseline_absent = find not in source\n"
        "    import pathlib as _pathlib\n"
        "    origin_real = _pathlib.Path(origin).resolve() if origin else None\n"
        "    workspace_real = _pathlib.Path(workspace).resolve()\n"
        "    origin_ok = (\n"
        "        bool(origin_real)\n"
        "        and origin_real.is_relative_to(workspace_real)\n"
        "        and loaded_file != ''\n"
        "    )\n"
        "    dump = {\n"
        "        'workspace_origin_ok': origin_ok,\n"
        "        'mutated_source_visible': mutated and baseline_absent,\n"
        "        'loaded_module_file': loaded_file,\n"
        "        'workspace_path': str(workspace_real),\n"
        "        'reports': reports,\n"
        "    }\n"
        "    ok = (\n"
        "        origin_ok\n"
        "        and mutated\n"
        "        and baseline_absent\n"
        "        and loaded_file != ''\n"
        "        and bool(reports)\n"
        "    )\n"
        "    payload = json.dumps(dump, indent=1)\n"
        "    with open(marker_path, 'w', encoding='utf-8') as handle:\n"
        "        handle.write('OK' if ok else 'STALE')\n"
        "    with open(dump_path, 'w', encoding='utf-8') as handle:\n"
        "        handle.write(payload)\n",
        encoding="utf-8",
    )
    return "mutation_visibility_probe"


def _node_matches(nodeid: str, detecting_test: str) -> bool:
    """Exact or delimiter-aware parametrized node identity match."""
    if nodeid == detecting_test:
        return True
    return nodeid.startswith(detecting_test + "[") or nodeid.startswith(detecting_test + " ")


def _classify_from_reports(
    exit_code: int, target_reports: list[dict[str, Any]], spec: MutantSpec
) -> str | None:
    """Structured classification from pytest reports (authoritative when the
    in-process plugin captured reports for the exact detecting node). Returns
    None when no reports were captured so the textual fallback still applies."""
    if not target_reports:
        return None
    if exit_code == 0:
        return OUTCOME_SURVIVED
    if exit_code != 1:
        return None
    target_failures = [
        r
        for r in target_reports
        if r.get("when") == "call"
        and r.get("outcome") == "failed"
        and _node_matches(r.get("nodeid", ""), spec.detecting_test)
    ]
    infrastructure = [
        r
        for r in target_reports
        if r.get("outcome") not in ("passed", "failed")
        or (r.get("when") in ("setup", "teardown") and r.get("outcome") != "passed")
    ]
    if infrastructure:
        return OUTCOME_INFRASTRUCTURE
    if not target_failures:
        return OUTCOME_INVALID
    # Terminal exception identity comes from pytest's excinfo (captured by the
    # plugin), NOT from rendered traceback text — a chained exception whose
    # intermediate frame contains an assert never counts as an assertion kill.
    admissible_exceptions = {"AssertionError", "Failed"}
    terminal_types = []
    for failure in target_failures:
        exception_type = failure.get("exception_type")
        if isinstance(exception_type, str) and exception_type:
            terminal_types.append(exception_type)
        else:
            # Unknown terminal identity (message-less exception etc.):
            # never a kill.
            terminal_types.append("UNKNOWN")
    if any(kind not in admissible_exceptions for kind in terminal_types):
        return OUTCOME_INVALID
    return OUTCOME_KILLED


def _classify_mutant_run(exit_code: int, tail: str, spec: MutantSpec) -> str:
    """Fail-closed classification; only a call-phase failure of the exact
    detecting test (assertion or explicit pytest failure) is a kill."""
    if exit_code == 0:
        return OUTCOME_SURVIVED
    if exit_code == 1:
        has_error_summary = bool(re.search(r"^\d+ error", tail, re.MULTILINE))
        if has_error_summary or EXCEPTION_LINE_PATTERN.search(tail):
            # Fixture/runtime crash of the mutant: observed, but not a
            # business-assertion kill.
            return OUTCOME_INVALID
        base_name = spec.detecting_test.split("::", 1)[-1].split("[", 1)[0]
        detected = any(
            node.startswith(spec.detecting_test) or base_name in node
            for node in FAILED_SUMMARY_PATTERN.findall(tail)
        )
        if detected and ASSERT_LINE_PATTERN.search(tail):
            return OUTCOME_KILLED
        return OUTCOME_INVALID
    if exit_code == 5:
        return OUTCOME_INVALID
    mutant_broken_markers = (
        "ERROR collecting",
        "ImportError",
        "ModuleNotFoundError",
        "SyntaxError",
    )
    if any(marker in tail for marker in mutant_broken_markers):
        module_hint = spec.file.replace("/", ".").removesuffix(".py")
        if Path(spec.file).stem in tail or module_hint in tail:
            return OUTCOME_INVALID
    return OUTCOME_INFRASTRUCTURE


def _failing_assertion_line(tail: str) -> str:
    match = ASSERT_LINE_PATTERN.search(tail)
    if match:
        start = tail.index(match.group(0))
        return tail[start : start + 300].splitlines()[0][:300]
    return ""


def _record_digest(record: dict[str, Any]) -> str:
    payload = json.dumps(
        {key: value for key, value in record.items() if key != "record_digest"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sha256_bytes(payload.encode("utf-8"))


def _mutant_record(
    spec: MutantSpec,
    applied: dict[str, Any],
    exercise: dict[str, Any],
    sanity: dict[str, Any],
    baseline_result: dict[str, Any],
    mutant_result: dict[str, Any],
) -> dict[str, Any]:
    outcome = mutant_result.get("outcome", OUTCOME_INFRASTRUCTURE)
    mutation_present = exercise.get("mutated_snippet_present", not spec.replace)
    visibility_ok = mutant_result.get("visibility") == "OK"
    if exercise and (
        not mutation_present
        or not exercise["baseline_snippet_absent"]
        or not exercise["file_changed_vs_baseline"]
        or not all(entry["module_resolves_inside_workspace"] for entry in sanity.values())
        or not visibility_ok
    ):
        outcome = OUTCOME_INFRASTRUCTURE
        mutant_result = {**mutant_result, "outcome": outcome}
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
        "baseline_result": baseline_result,
        "mutant_result": mutant_result,
        "record_digest": "",
    }


def _not_run_record(spec: MutantSpec, note: str) -> dict[str, Any]:
    return _mutant_record(
        spec,
        {"applied": False, "error": note},
        {},
        {},
        {"passed": None, "note": "campaign aborted before execution"},
        {"outcome": OUTCOME_NOT_RUN, "exit_code": None},
    )


def _run_single_mutant(
    spec: MutantSpec,
    workspace: Path,
    sanity: dict[str, Any],
    baseline_targets: dict[str, str],
    baseline_cache: dict[str, tuple[subprocess.CompletedProcess[str], str]],
    root: Path,
) -> dict[str, Any]:
    """Apply, exercise, run and classify one mutant in the prepared workspace."""
    applied: dict[str, Any] = _apply_mutation(workspace, spec)
    exercise = _exercise_probe(workspace, spec, baseline_targets[spec.file])
    marker_path = workspace / "_mutation_visibility_marker"
    dump_path = workspace / "_mutation_visibility_dump.json"
    plugin_module = _write_visibility_plugin(workspace, spec, marker_path, dump_path)
    marker_path.unlink(missing_ok=True)
    dump_path.unlink(missing_ok=True)
    mutant_proc, mutant_tail = _run_detecting_test(workspace, spec.detecting_test, plugin_module)
    visibility = "MISSING"
    if marker_path.is_file():
        visibility = marker_path.read_text(encoding="utf-8").strip() or "MISSING"
    duration_ms = 0
    probe_dump = _read_json_if_exists(dump_path) or {}
    target_reports = probe_dump.get("reports") or []
    if visibility != "OK" or not target_reports:
        # Structured reports are MANDATORY for a substantive kill: a stale or
        # missing in-process view can never be promoted by stdout parsing.
        outcome = OUTCOME_INFRASTRUCTURE
        failed_nodes = sorted(
            {r.get("nodeid") for r in target_reports if r.get("outcome") == "failed"}
        )
    else:
        outcome = (
            _classify_from_reports(mutant_proc.returncode, target_reports, spec) or OUTCOME_INVALID
        )
        failed_nodes = sorted(
            {r.get("nodeid") for r in target_reports if r.get("outcome") == "failed"}
        )
    call_failures = [
        r for r in target_reports if r.get("when") == "call" and r.get("outcome") == "failed"
    ]
    setup_errors = [
        r
        for r in target_reports
        if r.get("when") in ("setup", "teardown") and r.get("outcome") != "passed"
    ]
    baseline_proc, baseline_tail = baseline_cache[spec.detecting_test]
    record = _mutant_record(
        spec,
        applied,
        exercise,
        sanity,
        {
            "exit_code": baseline_proc.returncode,
            "passed": baseline_proc.returncode == 0,
            "stdout_tail": baseline_tail,
        },
        {
            "command": " ".join(_pytest_command(spec.detecting_test, plugin_module)),
            "exit_code": mutant_proc.returncode,
            "outcome": outcome,
            "failing_assertion": _failing_assertion_line(mutant_tail)
            or _failing_assertion_line(
                "\n".join(r.get("longrepr_head", "") for r in call_failures)
            ),
            "failed_nodes": failed_nodes,
            "call_phase_failures": len(call_failures),
            "setup_teardown_failures": len(setup_errors),
            "target_report_failure_detail": (
                call_failures[0].get("longrepr_head", "")[:400] if call_failures else ""
            ),
            "visibility": visibility,
            "visibility_dump": probe_dump,
            "stdout_tail": mutant_tail,
            "duration_ms": duration_ms,
        },
    )
    return record


def run_campaign(root: Path, artifact_path: Path | None = None) -> dict[str, Any]:
    """Execute the full frozen catalog in isolation and return the campaign artifact."""
    validate_catalog()
    root = root.resolve()
    _reject_symlinks(root)
    # One byte snapshot: the manifest is derived from the inventory the identity
    # digested, so it cannot describe different bytes than the recorded baseline.
    identity, inventory = _baseline_identity_with_inventory(root)
    workspace_manifest = _workspace_manifest_from_inventory(inventory, root)
    started = time.time()
    sha_hint = (identity.get("commit_sha") or identity.get("source_digest") or "")[:8]
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + sha_hint

    shared_before = {spec.file: _sha256_file(root / spec.file) for spec in MUTANT_CATALOG}
    baseline_targets = dict(shared_before)

    workspace_root: Path | None = None
    records: list[dict[str, Any]] = []
    workspace_removed = False
    abort_note: str | None = None
    try:
        workspace_root = Path(tempfile.mkdtemp(prefix="ipbox-mutation-"))
        _copy_workspace(root, workspace_root, workspace_manifest)
        _verify_workspace_copy(workspace_root, workspace_manifest)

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
        for node_id in sorted({spec.detecting_test for spec in MUTANT_CATALOG}):
            proc, tail = _run_detecting_test(workspace_root, node_id)
            if proc.returncode != 0:
                raise CampaignError(
                    f"baseline run of {node_id} failed (exit {proc.returncode}); campaign aborted"
                )
            baseline_cache[node_id] = (proc, tail)

        for index, spec in enumerate(MUTANT_CATALOG):
            try:
                _assert_workspace_matches_baseline(workspace_root, baseline_targets)
                try:
                    record = _run_single_mutant(
                        spec,
                        workspace_root,
                        sanity,
                        baseline_targets,
                        baseline_cache,
                        root,
                    )
                except _MutationNotApplicableError as exc:
                    record = _mutant_record(
                        spec,
                        {"applied": False, "error": str(exc)},
                        {},
                        sanity,
                        {"passed": True},
                        {"outcome": OUTCOME_INVALID, "exit_code": None, "command": None},
                    )
                if record["mutant_result"].get("visibility") not in (None, "OK"):
                    # A stale in-process view of the mutated source: restore the
                    # pristine target, re-verify baseline bytes, then retry once
                    # from a freshly mutated workspace. A second stale view is
                    # recorded as INFRASTRUCTURE_ERROR by _mutant_record.
                    _restore_target(root, workspace_root, spec)
                    _assert_workspace_matches_baseline(workspace_root, baseline_targets)
                    try:
                        record = _run_single_mutant(
                            spec,
                            workspace_root,
                            sanity,
                            baseline_targets,
                            baseline_cache,
                            root,
                        )
                    except _MutationNotApplicableError as exc:
                        raise CampaignError(
                            f"{spec.mutant_id}: retry re-apply failed: {exc}"
                        ) from exc
                    record["mutant_result"]["retry_after_stale_view"] = True
                record["record_digest"] = _record_digest(record)
                records.append(record)
            except CampaignError as exc:
                # Account for the interrupted mutant and every remaining one.
                abort_note = str(exc)
                interrupted = _not_run_record(spec, f"campaign interrupted: {exc}")
                interrupted["mutant_result"]["outcome"] = OUTCOME_INFRASTRUCTURE
                interrupted["record_digest"] = _record_digest(interrupted)
                records.append(interrupted)
                for remaining in MUTANT_CATALOG[index + 1 :]:
                    pending = _not_run_record(remaining, "campaign interrupted earlier")
                    pending["record_digest"] = _record_digest(pending)
                    records.append(pending)
                break
            finally:
                # Single-mutation isolation: restore before the next mutant.
                _restore_target(root, workspace_root, spec)
                _assert_workspace_matches_baseline(workspace_root, baseline_targets)
        abort_exc = None
    except CampaignError as exc:
        abort_exc = exc
        abort_note = str(exc)
    finally:
        if workspace_root is not None:
            shutil.rmtree(workspace_root, ignore_errors=True)
            workspace_removed = not workspace_root.exists()

    shared_after = {spec.file: _sha256_file(root / spec.file) for spec in MUTANT_CATALOG}
    tree_unchanged = shared_before == shared_after
    tree_error: CampaignError | None = None
    if not tree_unchanged:
        tree_error = CampaignError("the shared tree changed during the campaign")

    # Complete failure accounting: every catalog mutant appears in the artifact,
    # even when the campaign aborted before reaching it.
    recorded_ids = {record["id"] for record in records}
    for spec in MUTANT_CATALOG:
        if spec.mutant_id not in recorded_ids:
            pending = _not_run_record(spec, abort_note or "campaign aborted before execution")
            pending["record_digest"] = _record_digest(pending)
            records.append(pending)

    counts = {
        key: 0
        for key in (
            OUTCOME_KILLED,
            OUTCOME_SURVIVED,
            OUTCOME_INVALID,
            OUTCOME_INFRASTRUCTURE,
            OUTCOME_NOT_RUN,
        )
    }
    for record in records:
        counts[record["mutant_result"]["outcome"]] += 1
    mandatory = set(MANDATORY_MUTANT_IDS)
    catalog_ids = {spec.mutant_id for spec in MUTANT_CATALOG}
    accounted = {record["id"] for record in records}
    unaccounted = sorted(catalog_ids - accounted)
    killed_ids = {
        record["id"] for record in records if record["mutant_result"]["outcome"] == OUTCOME_KILLED
    }
    cleanup_ok = tree_unchanged and workspace_removed
    admissible_outcomes = {OUTCOME_KILLED, OUTCOME_SURVIVED}
    all_records_admissible = all(
        record["mutant_result"]["outcome"] in admissible_outcomes for record in records
    )
    verdict = (
        "COMPLETE"
        if (
            mandatory <= killed_ids
            and all_records_admissible
            and not abort_note
            and not unaccounted
            and cleanup_ok
            and abort_exc is None
            and tree_error is None
        )
        else "FAILED"
    )

    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "baseline": identity,
        "catalog_digest": catalog_digest(),
        "catalog_size": len(MUTANT_CATALOG),
        "workspace_manifest_digest": _sha256_bytes(
            json.dumps(workspace_manifest, sort_keys=True, separators=(",", ":")).encode()
        ),
        "workspace_manifest_files": len(workspace_manifest),
        "mutants": records,
        "summary": {
            **counts,
            "total": len(records),
            "mandatory_total": len(mandatory),
            "mandatory_killed": len(mandatory & killed_ids),
            "verdict": verdict,
            "abort_note": abort_note,
            "unaccounted_mutants": unaccounted,
            "cleanup_ok": cleanup_ok,
            "main_tree_unchanged": tree_unchanged,
            "workspace_disposition": "removed" if workspace_removed else "REMOVAL_FAILED",
            "workspace_removed": workspace_removed,
            "duration_ms": int((time.time() - started) * 1000),
        },
        "limitations": [
            "Bounded domain catalog; not a full mutation score of the engine.",
            "Hashes seal local integrity; they are not a signed attestation.",
            "Substantive kill = the exact detecting domain test passes on baseline and "
            "fails on the mutant with an assertion or an explicit pytest failure; "
            "crashes, fixture errors, stale views and infrastructure failures never "
            "count as kills.",
        ],
    }
    if artifact_path is not None:
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    if tree_error is not None:
        raise tree_error
    if abort_exc is not None:
        raise abort_exc
    return artifact
