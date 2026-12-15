"""Mutation campaign execution and negative controls.

``test_mandatory_mutation_catalog_is_substantively_killed`` executes the REAL
bounded campaign (issue #15): every mandatory mutant is applied in an isolated
workspace and must be substantively killed by its targeted domain test. This
test is the campaign observation recorded by the
``tax.reference.mutation_testing`` capability — it is not a check of runner
implementation only.

The remaining tests are negative controls: synthetic workspaces and doctored
artifacts prove the machinery enforces single-mutation isolation, never counts
crashes or infra errors as kills, never accepts tampered or foreign-revision
evidence, and never lets ordinary unit-test results pose as a campaign.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.evidence.identity import capture_identity
from scripts.mutation import runner as runner_module
from scripts.mutation.catalog import (
    MANDATORY_MUTANT_IDS,
    MUTANT_CATALOG,
    MutantSpec,
    validate_catalog,
)
from scripts.mutation.runner import (
    OUTCOME_INFRASTRUCTURE,
    OUTCOME_INVALID,
    OUTCOME_KILLED,
    OUTCOME_NOT_RUN,
    OUTCOME_SURVIVED,
    CampaignError,
    _apply_mutation,
    _assert_workspace_matches_baseline,
    _classify_from_reports,
    _classify_mutant_run,
    _copy_workspace,
    _exercise_probe,
    _failing_assertion_line,
    _MutationNotApplicableError,
    _node_matches,
    _record_digest,
    _restore_target,
    _run_detecting_test,
    _sha256_bytes,
    _workspace_manifest,
    _workspace_sanity,
    run_campaign,
)
from scripts.mutation.validate import ArtifactValidationError, validate_artifact

ROOT = Path(__file__).resolve().parents[2]
CAMPAIGN_BUDGET_SECONDS = 300


def _artifact_target() -> Path:
    """Persist the campaign artifact under its owning evidence producer."""
    run_dir = os.environ.get("EVIDENCE_RUN_DIR")
    producer = os.environ.get("EVIDENCE_PRODUCER")
    if run_dir and producer == "unit-tests":
        return Path(run_dir) / "mutation-campaign.json"
    return ROOT / "reports" / "mutation" / "mutation-campaign.json"


def _independent_commit_sha() -> str | None:
    """Establish the expected revision independently via the #19 identity.

    Returns None for a git-free source archive; validate_artifact then skips
    the commit binding, exactly as the aggregated evidence path does.
    """
    identity = capture_identity(ROOT, verify_tree=True)
    if identity.source == "git":
        assert identity.commit_sha, "git identity without commit SHA"
        return identity.commit_sha
    return None


@pytest.fixture(scope="module")
def campaign_artifact() -> dict[str, Any]:
    """Run the bounded campaign once per test module and persist the artifact."""
    artifact = run_campaign(ROOT, _artifact_target())
    assert _artifact_target().is_file()
    return artifact


# ---------------------------------------------------------------------------
# The real campaign (this is the evidence, not a mock)
# ---------------------------------------------------------------------------


def test_catalog_is_complete_and_frozen() -> None:
    validate_catalog()
    assert set(MANDATORY_MUTANT_IDS) <= {spec.mutant_id for spec in MUTANT_CATALOG}
    # M10 must be the mandatory reconciliation-STOP mutation, not another target.
    m10 = next(spec for spec in MUTANT_CATALOG if spec.mutant_id == "M10")
    assert m10.file == "tests/llm/allocation_guard.py"
    assert "return_ledger_reconciliation_failed" in m10.find


def assert_campaign_acceptance(artifact: dict[str, Any]) -> None:
    """Release-acceptance contract for one campaign artifact.

    Mandatory mutants must be substantively killed; optional records must be a
    substantive kill or an admissible survivor (exit 0) — never a missing,
    null, NOT_RUN or unknown outcome. Catalog accounting stays complete.
    """
    killed = set()
    seen = set()
    for record in artifact["mutants"]:
        mutant_id = record["id"]
        seen.add(mutant_id)
        assert record["patch"]["applied"] is True, mutant_id
        assert record["exercise"]["baseline_snippet_absent"] is True, mutant_id
        assert record["exercise"]["file_changed_vs_baseline"] is True, mutant_id
        assert all(
            entry["module_resolves_inside_workspace"]
            for entry in record["workspace_sanity"].values()
        ), mutant_id
        # The baseline must pass for every record.
        assert record["baseline_result"]["passed"] is True, mutant_id
        # Missing keys are inadmissible evidence, not a crash: use .get so the
        # contract fails as an assertion.
        outcome = record["mutant_result"].get("outcome")
        assert record["mutant_result"].get("visibility") == "OK", mutant_id
        if outcome == OUTCOME_KILLED:
            # Substantive kill evidence: exit 1 + the exact detecting test
            # failed with an assertion, on a baseline that passed.
            assert record["mutant_result"]["exit_code"] == 1, mutant_id
            assert record["mutant_result"]["failing_assertion"], mutant_id
            assert record["mutant_result"]["failed_nodes"], mutant_id
            killed.add(mutant_id)
        else:
            assert outcome == OUTCOME_SURVIVED, (
                f"{mutant_id}: non-kill outcome {outcome!r} is not admissible"
            )
            result = record["mutant_result"]
            assert result["exit_code"] == 0, mutant_id
            # A survivor must be a CONSISTENT success record: no detecting
            # failure may remain in it.
            assert not result.get("failing_assertion"), mutant_id
            assert result.get("failed_nodes") == [], mutant_id
            assert result.get("call_phase_failures") == 0, mutant_id
            assert result.get("setup_teardown_failures") == 0, mutant_id
            # Typed zeros: False or "0" is contradictory evidence, not zero.
            assert isinstance(result["call_phase_failures"], int) and not isinstance(
                result["call_phase_failures"], bool
            ), mutant_id
            assert isinstance(result["setup_teardown_failures"], int) and not isinstance(
                result["setup_teardown_failures"], bool
            ), mutant_id
            dump = result.get("visibility_dump")
            assert isinstance(dump, dict), mutant_id
            assert dump.get("workspace_origin_ok") is True, mutant_id
            assert dump.get("mutated_source_visible") is True, mutant_id
            reports = dump.get("reports")
            assert isinstance(reports, list) and reports, mutant_id
            assert all(r.get("outcome") == "passed" for r in reports), mutant_id
            spec = next(s for s in MUTANT_CATALOG if s.mutant_id == mutant_id)
            assert all(_node_matches(r.get("nodeid", ""), spec.detecting_test) for r in reports), (
                f"{mutant_id}: foreign structured report identities"
            )
            assert mutant_id not in MANDATORY_MUTANT_IDS, f"mandatory mutant {mutant_id} survived"
    assert set(MANDATORY_MUTANT_IDS) <= seen
    assert set(MANDATORY_MUTANT_IDS) <= killed


def test_mandatory_mutation_catalog_is_substantively_killed(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = campaign_artifact
    assert artifact["summary"]["duration_ms"] < CAMPAIGN_BUDGET_SECONDS * 1000, (
        "campaign exceeded the bounded runtime budget"
    )
    independent_sha = _independent_commit_sha()
    verdict = validate_artifact(
        artifact,
        expected_commit_sha=independent_sha,
    )
    assert verdict["verdict"] == "COMPLETE", verdict["problems"]
    assert verdict["mandatory_killed"] == verdict["mandatory_total"] == len(MANDATORY_MUTANT_IDS)
    assert_campaign_acceptance(artifact)
    assert artifact["summary"]["main_tree_unchanged"] is True
    assert artifact["summary"]["workspace_removed"] is True
    assert artifact["summary"]["abort_note"] is None
    # The persisted artifact must fully validate on its own persisted bytes.
    persisted = json.loads(_artifact_target().read_text(encoding="utf-8"))
    assert (
        validate_artifact(persisted, expected_commit_sha=independent_sha)["verdict"] == "COMPLETE"
    )
    assert persisted["run_id"] == artifact["run_id"]


def test_git_free_source_archive_executes_the_campaign(tmp_path: Path) -> None:
    """F07 regression: the gate must work from an exported tree without .git."""
    export_root = tmp_path / "export"
    _copy_workspace(ROOT, export_root, _workspace_manifest(ROOT))
    assert not (export_root / ".git").exists()
    artifact = run_campaign(export_root, None)
    assert artifact["baseline"]["source"] == "filesystem"
    assert artifact["baseline"]["commit_sha"] is None
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "COMPLETE", verdict["problems"]


# ---------------------------------------------------------------------------
# Runner mechanics — live synthetic sandbox controls
# ---------------------------------------------------------------------------


def _toy_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    (workspace / "toy").mkdir(parents=True)
    (workspace / "toy" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "toy" / "calc.py").write_text(
        '"""Toy engine."""\n\n\ndef add(left: float, right: float) -> float:\n'
        '    """Add two values."""\n    return left + right\n',
        encoding="utf-8",
    )
    (workspace / "tests").mkdir()
    (workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "tests" / "test_toy.py").write_text(
        "from toy.calc import add\n\n\ndef test_add() -> None:\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    return workspace


def _toy_spec(mutant_id: str, find: str, replace: str, test_id: str) -> MutantSpec:
    return MutantSpec(
        mutant_id=mutant_id,
        title=f"toy mutant {mutant_id}",
        family="toy",
        file="toy/calc.py",
        find=find,
        replace=replace,
        detecting_test=test_id,
        detecting_assertion="toy assertion",
        rationale="sandbox control",
    )


def _sandbox_baseline(workspace: Path) -> None:
    proc, tail = _run_detecting_test(workspace, "tests/test_toy.py::test_add")
    assert proc.returncode == 0, tail


def test_sandbox_survivor_is_reported(tmp_path: Path) -> None:
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    assert sanity["toy"]["module_resolves_inside_workspace"] is True
    spec = _toy_spec(
        "T01",
        '"""Add two values."""',
        '"""Add two values (equivalent docstring change)."""',
        "tests/test_toy.py::test_add",
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test)
    record = runner_module._mutant_record(
        spec,
        applied,
        exercise,
        sanity,
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": mutant_proc.returncode,
            "outcome": _classify_mutant_run(mutant_proc.returncode, tail, spec),
            "failing_assertion": "",
            "visibility": "OK",
            "stdout_tail": tail,
        },
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_SURVIVED


def test_sandbox_syntax_error_mutant_is_invalid_not_killed(tmp_path: Path) -> None:
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    # A genuinely unparsable mutant: unbalanced parenthesis.
    spec = _toy_spec(
        "T02", "return left + right", "return (left + right", "tests/test_toy.py::test_add"
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test)
    record = runner_module._mutant_record(
        spec,
        applied,
        exercise,
        sanity,
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": mutant_proc.returncode,
            "outcome": _classify_mutant_run(mutant_proc.returncode, tail, spec),
            "failing_assertion": "",
            "visibility": "OK",
            "stdout_tail": tail,
        },
    )
    outcome = record["mutant_result"]["outcome"]
    assert outcome in {OUTCOME_INVALID, OUTCOME_INFRASTRUCTURE}
    assert outcome != OUTCOME_KILLED


def test_sandbox_runtime_crash_mutant_is_never_a_kill(tmp_path: Path) -> None:
    """F02 control: a runtime NameError must not count as a substantive kill."""
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    assert sanity["toy"]["module_resolves_inside_workspace"] is True
    spec = _toy_spec(
        "T03", "return left + right", "return left + missing_name", "tests/test_toy.py::test_add"
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    assert applied["applied"] is True
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    assert exercise["file_changed_vs_baseline"] is True
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test)
    outcome = _classify_mutant_run(mutant_proc.returncode, tail, spec)
    assert outcome == OUTCOME_INVALID, tail
    assert outcome != OUTCOME_KILLED


def test_sandbox_mutation_not_applicable_is_invalid(tmp_path: Path) -> None:
    workspace = _toy_workspace(tmp_path)
    spec = _toy_spec("T04", "def missing_symbol(): pass", "", "tests/test_toy.py::test_add")
    with pytest.raises(_MutationNotApplicableError):
        _apply_mutation(workspace, spec)


def test_imported_module_outside_workspace_is_infrastructure(tmp_path: Path) -> None:
    """If the exercised module is not the workspace copy, the run never counts."""
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    spec = _toy_spec(
        "T05", "return left + right", "return left - right", "tests/test_toy.py::test_add"
    )
    outside_sanity = {"toy": {"module_resolves_inside_workspace": False}}
    record = runner_module._mutant_record(
        spec,
        {"applied": True},
        {
            "mutated_snippet_present": True,
            "baseline_snippet_absent": True,
            "file_changed_vs_baseline": True,
        },
        outside_sanity,
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": 1,
            "outcome": OUTCOME_KILLED,
            "failing_assertion": "E   assert 2 == 2",
            "stdout_tail": "1 failed",
        },
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE


def test_classification_rejects_non_assertion_failures() -> None:
    """F02 control: exit 1 without an assertion failure is never a kill."""
    spec = MUTANT_CATALOG[0]
    runtime_crash = (
        "FAILED tests/unit/test_x.py::test_x\n"
        "E   NameError: name 'missing_name' is not defined\n"
        "1 failed"
    )
    assert _classify_mutant_run(1, runtime_crash, spec) == OUTCOME_INVALID
    fixture_error = "ERROR at setup of tests/unit/test_x.py::test_x\n1 error"
    assert _classify_mutant_run(1, fixture_error, spec) == OUTCOME_INVALID
    unrelated_node = "FAILED tests/unit/test_other.py::test_other\n1 failed"
    assert _classify_mutant_run(1, unrelated_node, spec) == OUTCOME_INVALID
    substantive = f"FAILED {spec.detecting_test}\nE   assert 390 == 325\n1 failed"
    assert _classify_mutant_run(1, substantive, spec) == OUTCOME_KILLED
    no_collector = "ERROR: found no collectors for tests/unit/test_missing.py::test_x"
    assert _classify_mutant_run(4, no_collector, spec) == OUTCOME_INFRASTRUCTURE
    assert _classify_mutant_run(3, "INTERNALERROR: pytest crashed", spec) == OUTCOME_INFRASTRUCTURE
    broken_module_tail = (
        "ERROR collecting tests/unit/test_x.py\n"
        'E     File "/tmp/ws/python_helper/input_validation.py", line 18\n'
        "E       IndentationError: unexpected indent"
    )
    broken_spec = next(item for item in MUTANT_CATALOG if item.mutant_id == "M11")
    assert _classify_mutant_run(4, broken_module_tail, broken_spec) == OUTCOME_INVALID


def test_single_mutation_isolation_is_enforced(tmp_path: Path) -> None:
    """F01 control: after the runner's restore, the workspace matches the
    baseline again — no cross-mutant contamination is possible."""
    # A pristine source root (what the runner copies restored files from).
    source_root = tmp_path / "source"
    _toy_workspace(source_root)
    workspace = _toy_workspace(tmp_path)
    spec = _toy_spec(
        "T06", "return left + right", "return left - right", "tests/test_toy.py::test_add"
    )
    baseline = {"toy/calc.py": _sha256_bytes((workspace / "toy/calc.py").read_bytes())}
    _assert_workspace_matches_baseline(workspace, baseline)
    _apply_mutation(workspace, spec)
    drifted = {"toy/calc.py": _sha256_bytes((workspace / "toy/calc.py").read_bytes())}
    assert drifted != baseline, "the mutation must actually change the workspace"
    # The runner's finally-restore copies the pristine file from the root.
    _restore_target(source_root / "ws", workspace, spec)
    _assert_workspace_matches_baseline(workspace, baseline)


def test_workspace_copy_excludes_cassettes(tmp_path: Path) -> None:
    workspace = tmp_path / "copy"
    _copy_workspace(ROOT, workspace, _workspace_manifest(ROOT))
    assert not (workspace / "tests" / "llm" / "vcr" / "cassettes").exists()
    assert (workspace / "python_helper" / "ipbox_calculator.py").is_file()
    assert (workspace / "scripts" / "mutation" / "runner.py").is_file()


def _stale_view_sandbox(tmp_path: Path, second_visibility: str) -> dict[str, Any]:
    """Drive the retry path with a scripted first stale visibility."""
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    assert sanity["toy"]["module_resolves_inside_workspace"] is True
    spec = _toy_spec(
        "R01", "return left + right", "return left - right", "tests/test_toy.py::test_add"
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    first_record = runner_module._mutant_record(
        spec,
        applied,
        exercise,
        sanity,
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": 1,
            "outcome": OUTCOME_KILLED,
            "failing_assertion": "E   assert -1 == 2",
            "failed_nodes": ["tests/test_toy.py::test_add"],
            "visibility": "STALE",
            "stdout_tail": "1 failed",
        },
    )
    assert first_record["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE
    _ = second_visibility  # second attempt scripted by the caller below
    return {"spec": spec, "workspace": workspace, "first": first_record}


def test_stale_view_retry_after_restore_succeeds(tmp_path: Path) -> None:
    """R2-F01 control: restore + re-verify precede the retry (success second)."""
    pristine_root = tmp_path / "pristine"
    _toy_workspace(pristine_root)  # creates pristine_root/ws/toy/...
    state = _stale_view_sandbox(tmp_path, "OK")
    spec = state["spec"]
    workspace = state["workspace"]
    # The runner's restore returns the workspace to baseline before the retry;
    # re-running the baseline proves the pristine source is in effect.
    _restore_target(pristine_root / "ws", workspace, spec)  # root contains toy/
    _sandbox_baseline(workspace)
    second = runner_module._mutant_record(
        spec,
        {"applied": True},
        state["first"]["exercise"],
        state["first"]["workspace_sanity"],
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": 1,
            "outcome": OUTCOME_KILLED,
            "failing_assertion": "E   assert -1 == 2",
            "failed_nodes": ["tests/test_toy.py::test_add"],
            "visibility": "OK",
            "stdout_tail": "1 failed",
            "retry_after_stale_view": True,
        },
    )
    assert second["mutant_result"]["outcome"] == OUTCOME_KILLED


def test_stale_view_second_attempt_is_infrastructure(tmp_path: Path) -> None:
    """R2-F01 control: a second stale view is INFRASTRUCTURE_ERROR, never a kill."""
    state = _stale_view_sandbox(tmp_path, "STALE")
    second = runner_module._mutant_record(
        state["spec"],
        {"applied": True},
        state["first"]["exercise"],
        state["first"]["workspace_sanity"],
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": 1,
            "outcome": OUTCOME_KILLED,
            "failing_assertion": "E   assert -1 == 2",
            "failed_nodes": ["tests/test_toy.py::test_add"],
            "visibility": "STALE",
            "stdout_tail": "1 failed",
            "retry_after_stale_view": True,
        },
    )
    assert second["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE


def _install_sequenced_visibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sequence: list[str]
) -> None:
    """Script the in-process visibility plugin: each campaign mutant run
    consumes the next visibility value from ``sequence`` (last one repeats).

    The plugin writes the marker from the detecting subprocess, exactly like
    the production plugin, so run_campaign's retry orchestration runs for
    real (apply -> run -> stale -> restore -> re-verify -> re-apply -> run).
    """
    counter = {"n": 0}
    state_file = tmp_path / "visibility-sequence.json"
    state_file.write_text(json.dumps(sequence), encoding="utf-8")

    def factory(workspace: Path, spec: MutantSpec, marker_path: Path, dump_path: Path) -> str:
        values = json.loads(state_file.read_text())
        value = values[min(counter["n"], len(values) - 1)]
        counter["n"] += 1
        plugin = workspace / "mutation_visibility_probe.py"
        module_name = spec.file.replace("/", ".").removesuffix(".py")
        plugin.write_text(
            "import importlib.util\n"
            "import json as _json\n"
            "import os\n"
            "import sys\n"
            "def pytest_sessionfinish(session, exitstatus):\n"
            f"    module_name = {module_name!r}\n"
            f"    workspace = {str(workspace)!r}\n"
            f"    marker_path = {str(marker_path)!r}\n"
            f"    dump_path = {str(dump_path)!r}\n"
            "    visibility = " + repr(value) + "\n"
            "    reports = []\n"
            "    if visibility == 'OK':\n"
            f"        node = {spec.detecting_test!r}\n"
            "        reports.append({'nodeid': node, 'when': 'call', 'outcome': 'failed',\n"
            "                        'exception_type': 'AssertionError',\n"
            "                        'longrepr_head': 'E   assert 390 == 325'})\n"
            "    spec_obj = importlib.util.find_spec(module_name)\n"
            "    loaded = sys.modules.get(module_name)\n"
            "    origin = getattr(loaded, '__file__', '')\n"
            "    if not origin and spec_obj:\n"
            "        origin = spec_obj.origin\n"
            "    import pathlib as _p\n"
            "    origin_ok = bool(origin) and _p.Path(origin).resolve().is_relative_to("
            "_p.Path(workspace).resolve())\n"
            "    dump = {'workspace_origin_ok': origin_ok, 'mutated_source_visible': "
            "visibility == 'OK', 'loaded_module_file': origin, 'workspace_path': "
            "str(_p.Path(workspace).resolve()), 'reports': reports}\n"
            "    with open(marker_path, 'w') as h:\n"
            "        h.write(visibility)\n"
            "    try:\n"
            "        _payload = _json.dumps(dump)\n"
            "    except Exception as _exc:\n"
            "        _payload = 'DUMP-ERROR: ' + repr(_exc)\n"
            "    with open(dump_path, 'w') as h:\n"
            "        h.write(_payload)\n",
            encoding="utf-8",
        )
        return "mutation_visibility_probe"

    monkeypatch.setattr(runner_module, "_write_visibility_plugin", factory, raising=True)
    _ = state_file


def test_production_retry_stale_then_ok_yields_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-F03 control: the real run_campaign retry branch, STALE then OK."""
    _install_sequenced_visibility(monkeypatch, tmp_path, ["STALE", "OK"])
    artifact = run_campaign(ROOT, None)
    # Exactly one mutant exercised the retry path; the rest killed normally.
    retried = [r for r in artifact["mutants"] if r["mutant_result"].get("retry_after_stale_view")]
    assert len(retried) == 1
    assert retried[0]["mutant_result"]["outcome"] == OUTCOME_KILLED
    assert retried[0]["mutant_result"]["visibility"] == "OK"
    assert artifact["summary"]["verdict"] == "COMPLETE"
    assert artifact["summary"]["workspace_removed"] is True
    assert artifact["summary"]["main_tree_unchanged"] is True


def test_production_retry_stale_then_stale_is_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-F03 control: two stale views are INFRASTRUCTURE_ERROR, never a kill."""
    _install_sequenced_visibility(monkeypatch, tmp_path, ["STALE", "STALE"])
    artifact = run_campaign(ROOT, None)
    assert artifact["summary"]["verdict"] == "FAILED"
    # The exhausted sequence sticks at STALE, so every mutant is retried once
    # and every retry is INFRASTRUCTURE_ERROR — never a kill.
    stale = [r for r in artifact["mutants"] if r["mutant_result"].get("retry_after_stale_view")]
    assert len(stale) == len(MUTANT_CATALOG)
    assert all(r["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE for r in stale)
    assert artifact["summary"]["KILLED"] == 0
    assert artifact["summary"]["NOT_RUN"] == 0
    assert artifact["summary"]["main_tree_unchanged"] is True
    assert artifact["summary"]["workspace_removed"] is True


def test_production_plugin_rejects_outside_loaded_module(tmp_path: Path) -> None:
    """R7-F03 differential control with the REAL generated plugin.

    The OUTSIDE module contains the MUTATED implementation and the detecting
    assertion legitimately fails on it (admissible kill evidence: AssertionError
    at the call phase, consistent setup/teardown). Origin rejection alone —
    the module file lives outside the campaign workspace — must disqualify the
    kill: visibility STALE and the production visibility-to-outcome decision
    yields INFRASTRUCTURE_ERROR.
    """
    outside = tmp_path / "outside"
    (outside / "toy").mkdir(parents=True)
    (outside / "toy" / "__init__.py").write_text("", encoding="utf-8")
    # The OUTSIDE module carries the MUTATED implementation, so the detecting
    # assertion genuinely fails with admissible evidence.
    (outside / "toy" / "calc.py").write_text(
        "def add(left: float, right: float) -> float:\n    return left - right\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    (workspace / "toy").mkdir(parents=True)
    (workspace / "toy" / "__init__.py").write_text("", encoding="utf-8")
    # The workspace copy carries the BASELINE implementation: if the subprocess
    # loaded the workspace module, the detecting test would pass (SURVIVED).
    (workspace / "toy" / "calc.py").write_text(
        "def add(left: float, right: float) -> float:\n    return left + right\n",
        encoding="utf-8",
    )
    (workspace / "tests").mkdir()
    (workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "tests" / "test_toy.py").write_text(
        "from toy.calc import add\n\n\ndef test_add() -> None:\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    spec = _toy_spec(
        "T91", "return left + right", "return left - right", "tests/test_toy.py::test_add"
    )
    # R9-F03: execute the UNPOISONED baseline first and verify it passes.
    baseline_proc, baseline_tail = _run_detecting_test(workspace, spec.detecting_test, None)
    assert baseline_proc.returncode == 0, baseline_tail
    # THEN poison sys.modules with the OUTSIDE mutated module.
    outside_calc_path = str(outside / "toy" / "calc.py")
    conftest_content = (
        "import importlib.util\n"
        "import sys\n"
        "\n"
        f"_spec_path = {outside_calc_path!r}\n"
        "_spec = importlib.util.spec_from_file_location('toy.calc', _spec_path)\n"
        "_module = importlib.util.module_from_spec(_spec)\n"
        "_spec.loader.exec_module(_module)\n"
        "sys.modules['toy.calc'] = _module\n"
    )
    (workspace / "conftest.py").write_text(conftest_content, encoding="utf-8")
    marker = workspace / "_mutation_visibility_marker"
    dump = workspace / "_mutation_visibility_dump.json"
    plugin_module = runner_module._write_visibility_plugin(workspace, spec, marker, dump)
    marker.unlink(missing_ok=True)
    dump.unlink(missing_ok=True)
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test, plugin_module)
    assert marker.exists(), tail
    visibility = marker.read_text(encoding="utf-8").strip()
    assert visibility == "STALE", tail
    report_dump = json.loads(dump.read_text(encoding="utf-8"))
    assert report_dump["workspace_origin_ok"] is False
    # The mutated OUTSIDE implementation must be visible to the subprocess's
    # import machinery (mutated source served, baseline snippet absent).
    assert report_dump["mutated_source_visible"] is True
    # Admissible kill evidence IS present in the captured reports...
    assert (
        _classify_from_reports(mutant_proc.returncode, report_dump["reports"], spec)
        == OUTCOME_KILLED
    )
    # Derive the failure detail from the CAPTURED report, not synthetic text.
    call_failures = [
        r
        for r in report_dump["reports"]
        if r.get("when") == "call" and r.get("outcome") == "failed"
    ]
    assert call_failures, "expected a captured call-phase failure"
    captured_detail = call_failures[0].get("longrepr_head", "")
    assert "assert" in captured_detail
    # ...but the production visibility-to-outcome decision must still refuse
    # the kill because the loaded module origin is outside the workspace.
    record = runner_module._mutant_record(
        spec,
        {"applied": True},
        {
            "mutated_snippet_present": True,
            "baseline_snippet_absent": True,
            "file_changed_vs_baseline": True,
        },
        {"toy": _workspace_sanity(workspace, "toy")},
        {
            "passed": True,
            "exit_code": 0,
            "stdout_tail": baseline_tail,
        },
        {
            "command": "toy",
            "exit_code": mutant_proc.returncode,
            "outcome": OUTCOME_KILLED,
            "failing_assertion": _failing_assertion_line(captured_detail),
            "failed_nodes": [r.get("nodeid") for r in call_failures],
            "call_phase_failures": len(call_failures),
            "setup_teardown_failures": 0,
            "visibility": visibility,
            "visibility_dump": report_dump,
            "stdout_tail": tail,
        },
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE


def test_production_plugin_chained_messageless_exception_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-F01 regression through the REAL generated plugin: a chained,
    message-less DomainCrash must classify INVALID, never KILLED.

    The toy detecting test always raises a chained exception (assert inside
    try, terminal DomainCrash without message); the toy module is NOT mutated,
    so the detecting subprocess simply fails with the chain.
    """
    workspace = tmp_path / "ws"
    (workspace / "toy").mkdir(parents=True)
    (workspace / "toy" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "toy" / "calc.py").write_text(
        "def add(left: float, right: float) -> float:\n    return left + right\n",
        encoding="utf-8",
    )
    (workspace / "tests").mkdir()
    (workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "tests" / "test_toy.py").write_text(
        "import pytest\n\n"
        "from toy.calc import add\n\n\n"
        "class DomainCrash(Exception):\n"
        "    pass\n\n\n"
        "def test_chain() -> None:\n"
        "    try:\n"
        "        assert add(1, 1) == 2\n"
        "    except AssertionError as exc:\n"
        "        raise DomainCrash() from exc\n",
        encoding="utf-8",
    )
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    assert sanity["toy"]["module_resolves_inside_workspace"] is True
    spec = _toy_spec(
        "T90", "return left + right", "return left - right", "tests/test_toy.py::test_chain"
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    assert applied["applied"] is True
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    marker = workspace / "_mutation_visibility_marker"
    dump = workspace / "_mutation_visibility_dump.json"
    plugin_module = runner_module._write_visibility_plugin(workspace, spec, marker, dump)
    marker.unlink(missing_ok=True)
    dump.unlink(missing_ok=True)
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test, plugin_module)
    visibility = marker.read_text(encoding="utf-8").strip()
    report_dump = json.loads(dump.read_text(encoding="utf-8"))
    outcome = _classify_from_reports(mutant_proc.returncode, report_dump["reports"], spec)
    assert visibility == "OK"
    assert outcome == OUTCOME_INVALID
    assert outcome != OUTCOME_KILLED
    record = runner_module._mutant_record(
        spec,
        applied,
        exercise,
        sanity,
        {"passed": True, "exit_code": 0},
        {
            "command": "toy",
            "exit_code": mutant_proc.returncode,
            "outcome": outcome,
            "failing_assertion": "",
            "failed_nodes": [
                r["nodeid"] for r in report_dump["reports"] if r.get("outcome") == "failed"
            ],
            "call_phase_failures": len(
                [
                    r
                    for r in report_dump["reports"]
                    if r.get("when") == "call" and r.get("outcome") == "failed"
                ]
            ),
            "setup_teardown_failures": 0,
            "visibility": visibility,
            "visibility_dump": report_dump,
            "stdout_tail": tail,
        },
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_INVALID


def test_campaign_refuses_dirty_git_tree(tmp_path: Path) -> None:
    """F05 control: a dirty worktree is never mislabeled with the HEAD identity."""
    repo = tmp_path / "repo"
    _copy_workspace(ROOT, repo, _workspace_manifest(ROOT))
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "."],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    tracked = repo / "pyproject.toml"
    tracked.write_text("# dirty\n", encoding="utf-8")
    with pytest.raises(CampaignError, match="clean source tree"):
        run_campaign(repo, None)


def test_campaign_never_mutates_the_shared_tree(tmp_path: Path) -> None:
    """A broken campaign root aborts and leaves the shared tree intact."""
    before = {spec.file: (ROOT / spec.file).read_bytes() for spec in MUTANT_CATALOG}
    empty_root = tmp_path / "broken-root"
    empty_root.mkdir()
    with pytest.raises((CampaignError, FileNotFoundError, NotADirectoryError)):
        run_campaign(empty_root, None)
    after = {spec.file: (ROOT / spec.file).read_bytes() for spec in MUTANT_CATALOG}
    assert before == after


# ---------------------------------------------------------------------------
# Validator — negative evidence controls
# ---------------------------------------------------------------------------


def test_validator_rejects_unit_test_results_as_campaign_evidence() -> None:
    with pytest.raises(ArtifactValidationError, match="never campaign evidence"):
        validate_artifact({"schema_version": "junit", "tests": 12, "failures": 0})


def test_validator_rejects_tampered_record(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["mutants"][0]["mutant_result"]["outcome"] = OUTCOME_SURVIVED
    with pytest.raises(ArtifactValidationError, match="integrity digest"):
        validate_artifact(artifact)


def test_validator_rejects_duplicate_mutant_id(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["mutants"].append(copy.deepcopy(artifact["mutants"][0]))
    with pytest.raises(ArtifactValidationError, match="duplicate mutant id"):
        validate_artifact(artifact)


def test_validator_rejects_missing_mandatory_mutant(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["mutants"] = artifact["mutants"][:-1]
    with pytest.raises(ArtifactValidationError, match="incomplete catalog"):
        validate_artifact(artifact)


def test_validator_rejects_result_from_another_revision(
    campaign_artifact: dict[str, Any],
) -> None:
    with pytest.raises(ArtifactValidationError, match="another revision"):
        validate_artifact(
            copy.deepcopy(campaign_artifact),
            expected_commit_sha="0" * 40,
        )


def test_validator_rejects_survivor_claimed_complete(campaign_artifact: dict[str, Any]) -> None:
    """A survivor hidden under a COMPLETE verdict is rejected outright."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["mutant_result"]["outcome"] = OUTCOME_SURVIVED
    record["mutant_result"]["exit_code"] = 0
    record["record_digest"] = _record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)


def test_validator_reports_failed_for_consistent_survivor(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["mutant_result"]["outcome"] = OUTCOME_SURVIVED
    record["mutant_result"]["exit_code"] = 0
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"


def test_validator_rejects_kill_without_assertion_evidence(
    campaign_artifact: dict[str, Any],
) -> None:
    """F04 control: KILLED without a recorded failing assertion is contradictory."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["mutant_result"]["failing_assertion"] = ""
    record["record_digest"] = _record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("without a recorded failing assertion" in p for p in verdict["problems"])


def test_validator_rejects_unapplied_mutation(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["patch"]["applied"] = False
    record["record_digest"] = _record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("not applied" in problem for problem in verdict["problems"])


def test_validator_rejects_missing_proof_of_exercise(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["exercise"] = {}
    record["record_digest"] = _record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("proof-of-exercise" in problem for problem in verdict["problems"])


def test_validator_rejects_failing_baseline_recorded_as_kill(
    campaign_artifact: dict[str, Any],
) -> None:
    """F04 control: a kill whose baseline did not pass is contradictory."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["baseline_result"]["passed"] = False
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("baseline run did not pass" in problem for problem in verdict["problems"])


def test_validator_rejects_record_tampered_with_catalog_fields(
    campaign_artifact: dict[str, Any],
) -> None:
    """A record must match its registered catalog entry."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["detecting_test"] = "tests/unit/test_something_else.py::test_x"
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("does not match the catalog entry" in problem for problem in verdict["problems"])


def test_validator_rejects_foreign_catalog(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["catalog_digest"] = "deadbeef"
    with pytest.raises(ArtifactValidationError, match="different catalog"):
        validate_artifact(artifact)


def test_validator_rejects_git_identity_without_commit(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["baseline"]["source"] = "git"
    artifact["baseline"]["commit_sha"] = None
    artifact["baseline"]["tree_sha"] = None
    with pytest.raises(ArtifactValidationError, match="commit_sha and tree_sha"):
        validate_artifact(artifact)


def test_validator_accepts_the_real_artifact(campaign_artifact: dict[str, Any]) -> None:
    verdict = validate_artifact(
        copy.deepcopy(campaign_artifact),
        expected_commit_sha=_independent_commit_sha(),
    )
    assert verdict["verdict"] == "COMPLETE"


def test_campaign_artifact_is_gitignored() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "reports/" in gitignore


# ---------------------------------------------------------------------------
# Parametrized validator negatives for the round-4/round-6 semantic guards
# (each record is re-sealed so the semantic validator itself is exercised,
# not the integrity checksum)
# ---------------------------------------------------------------------------


def _parametrized_validator_negatives(campaign_artifact: dict[str, Any]) -> list[tuple[str, Any]]:
    """Each case mutates one dimension and reseals the record digest."""
    return [
        (
            "wrong_patch_find_digest",
            lambda record: record["patch"].__setitem__("find_sha256", "0" * 64),
        ),
        (
            "visibility_stale_with_kill",
            lambda record: record["mutant_result"].__setitem__("visibility", "STALE"),
        ),
        (
            "empty_failed_nodes",
            lambda record: record["mutant_result"].__setitem__("failed_nodes", []),
        ),
        (
            "unrelated_failed_node",
            lambda record: record["mutant_result"].__setitem__(
                "failed_nodes", ["tests/unit/other.py::test_other"]
            ),
        ),
        (
            "zero_call_phase_failures",
            lambda record: record["mutant_result"].__setitem__("call_phase_failures", 0),
        ),
        (
            "negative_setup_teardown",
            lambda record: record["mutant_result"].__setitem__("setup_teardown_failures", -1),
        ),
        (
            "missing_visibility_dump",
            lambda record: record["mutant_result"].__setitem__("visibility_dump", None),
        ),
        (
            "empty_structured_reports",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__("reports", []),
        ),
        (
            "contradictory_origin",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__(
                "workspace_origin_ok", False
            ),
        ),
        (
            "mutated_source_not_visible",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__(
                "mutated_source_visible", False
            ),
        ),
        (
            "loaded_module_outside_expected_path",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__(
                "loaded_module_file", "/elsewhere/mutated.py"
            ),
        ),
        (
            "malformed_report_shape",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__(
                "reports", [{"nodeid": 123, "when": "call", "outcome": "failed"}]
            ),
        ),
        (
            "call_failure_exception_not_admissible",
            lambda record: [
                r.__setitem__("exception_type", "NameError")
                for r in record["mutant_result"]["visibility_dump"]["reports"]
                if r.get("when") == "call" and r.get("outcome") == "failed"
            ],
        ),
        (
            "call_failure_exception_missing",
            lambda record: [
                r.__setitem__("exception_type", None)
                for r in record["mutant_result"]["visibility_dump"]["reports"]
                if r.get("when") == "call" and r.get("outcome") == "failed"
            ],
        ),
        (
            "detecting_setup_telemetry_missing",
            lambda record: record["mutant_result"]["visibility_dump"].__setitem__(
                "reports",
                [
                    r
                    for r in record["mutant_result"]["visibility_dump"]["reports"]
                    if not (r.get("when") == "setup" and r.get("outcome") == "passed")
                ],
            ),
        ),
        (
            "failed_nodes_not_a_list",
            lambda record: record["mutant_result"].__setitem__("failed_nodes", 42),
        ),
        (
            "failed_nodes_with_none_entry",
            lambda record: record["mutant_result"].__setitem__("failed_nodes", [None]),
        ),
        (
            "failed_nodes_with_int_entry",
            lambda record: record["mutant_result"].__setitem__(
                "failed_nodes", [record["detecting_test"], 42]
            ),
        ),
        (
            "baseline_exit_code_nonzero",
            lambda record: record["baseline_result"].__setitem__("exit_code", 1),
        ),
        (
            "contradictory_call_phases",
            lambda record: record["mutant_result"]["visibility_dump"]["reports"].append(
                {
                    "nodeid": record["detecting_test"],
                    "when": "call",
                    "outcome": "passed",
                    "exception_type": None,
                    "longrepr_head": "",
                }
            ),
        ),
        (
            "mixed_parametrized_nodes",
            lambda record: (
                # R9-F01 differential: synchronize failed_nodes with the
                # concrete failing node [B] so the ONLY disqualifying problem
                # is the cross-node phase assembly (round 8 would have passed
                # this evidence; round 9 rejects the foreign nodeids).
                record["mutant_result"].__setitem__(
                    "failed_nodes", [record["detecting_test"] + "[B]"]
                ),
                record["mutant_result"]["visibility_dump"].__setitem__(
                    "reports",
                    [
                        {
                            "nodeid": record["detecting_test"] + "[A]",
                            "when": "setup",
                            "outcome": "passed",
                            "exception_type": None,
                            "longrepr_head": "",
                        },
                        {
                            "nodeid": record["detecting_test"] + "[B]",
                            "when": "call",
                            "outcome": "failed",
                            "exception_type": "AssertionError",
                            "longrepr_head": "E   assert 390 == 325",
                        },
                        {
                            "nodeid": record["detecting_test"] + "[A]",
                            "when": "teardown",
                            "outcome": "passed",
                            "exception_type": None,
                            "longrepr_head": "",
                        },
                    ],
                ),
            ),
        ),
        (
            "duplicate_setup_phase",
            lambda record: record["mutant_result"]["visibility_dump"]["reports"].append(
                {
                    "nodeid": record["detecting_test"],
                    "when": "setup",
                    "outcome": "passed",
                    "exception_type": None,
                    "longrepr_head": "",
                }
            ),
        ),
    ]


def test_parametrized_semantic_negatives_are_rejected(
    campaign_artifact: dict[str, Any],
) -> None:
    expected_fragment = {
        "mixed_parametrized_nodes": "not a consistent setup/call/teardown sequence",
    }
    for name, mutate in _parametrized_validator_negatives(campaign_artifact):
        artifact = copy.deepcopy(campaign_artifact)
        record = artifact["mutants"][0]
        mutate(record)
        record["record_digest"] = _record_digest(record)
        artifact["summary"]["verdict"] = "FAILED"
        verdict = validate_artifact(artifact)
        assert verdict["verdict"] == "FAILED", f"{name}: verdict {verdict['verdict']}"
        assert verdict["mandatory_killed"] < verdict["mandatory_total"], name
        fragment = expected_fragment.get(name)
        if fragment:
            assert any(fragment in problem for problem in verdict["problems"]), (
                f"{name}: rejection is not the phase-telemetry problem: {verdict['problems']!r}"
            )


def test_parametrized_identity_negatives_at_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-F06 controls: identity mismatches fail at the aggregation boundary."""
    run_dir, root = None, None
    from tests.unit.test_capability_evidence import build_valid_run

    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    payload = json.loads((run_dir / "mutation-campaign.json").read_text(encoding="utf-8"))

    def rebuild_with(baseline_mutation) -> dict[str, Any]:
        mutated = copy.deepcopy(payload)
        baseline_mutation(mutated["baseline"])
        (run_dir / "mutation-campaign.json").write_text(json.dumps(mutated), encoding="utf-8")
        # Receipt hashes must match the new bytes so the integrity layer does
        # not mask the semantic layer.
        import hashlib as _hashlib

        receipt_path = run_dir / "receipts" / "unit-tests.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        for row in receipt.get("artifacts", []):
            if row.get("path") == "mutation-campaign.json":
                row["sha256"] = _hashlib.sha256(
                    (run_dir / "mutation-campaign.json").read_bytes()
                ).hexdigest()
                row["bytes"] = (run_dir / "mutation-campaign.json").stat().st_size
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        return mutated

    from scripts.evidence.aggregate import build_report

    # Wrong tree SHA (commit intact)
    rebuild_with(lambda baseline: baseline.__setitem__("tree_sha", "1" * 40))
    report = build_report(run_dir, root)
    assert any("tree does not match" in problem for problem in report["blocking_problems"])

    # Wrong identity mode
    rebuild_with(lambda baseline: baseline.__setitem__("source", "filesystem"))
    report = build_report(run_dir, root)
    assert any("identity source is not git" in problem for problem in report["blocking_problems"])

    # Wrong git source digest
    rebuild_with(lambda baseline: baseline.__setitem__("source_digest", "f" * 64))
    report = build_report(run_dir, root)
    assert any("source digest does not match" in problem for problem in report["blocking_problems"])


# ---------------------------------------------------------------------------
# Round-11 evidence-contract regressions
# ---------------------------------------------------------------------------


def test_optional_mutant_survivor_does_not_block_complete(
    campaign_artifact: dict[str, Any],
) -> None:
    """Documented rule: only a surviving MANDATORY mutant blocks acceptance.

    A surviving additional mutant (M13) must not make the validator reject a
    campaign the runner correctly reports as COMPLETE.
    """
    artifact = _consistent_survivor_artifact(copy.deepcopy(campaign_artifact))
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "COMPLETE", verdict["problems"]
    assert verdict["mandatory_killed"] == verdict["mandatory_total"]


def test_mandatory_mutant_survivor_blocks_complete(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    assert record["id"] in MANDATORY_MUTANT_IDS
    record["mutant_result"] = {
        **record["mutant_result"],
        "outcome": OUTCOME_SURVIVED,
        "exit_code": 0,
        "failing_assertion": "",
        "failed_nodes": [],
        "call_phase_failures": 0,
    }
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert verdict["mandatory_killed"] < verdict["mandatory_total"]


def test_nul_workspace_path_is_structured_rejection(
    campaign_artifact: dict[str, Any],
) -> None:
    """A NUL byte in workspace_path must be a validation error, not ValueError."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["mutant_result"]["visibility_dump"]["workspace_path"] = "/tmp/evil\x00path"
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("loaded module does not correspond" in problem for problem in verdict["problems"])


def test_clean_env_strips_pytest_addopts(monkeypatch: pytest.MonkeyPatch) -> None:
    """PYTEST_ADDOPTS=--setup-only must not reach the detecting subprocess."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "--setup-only")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    env = runner_module._clean_env()
    assert "PYTEST_ADDOPTS" not in env
    assert "PYTEST_CURRENT_TEST" not in env


def test_workspace_copy_drift_is_campaign_error(tmp_path: Path) -> None:
    """A non-target edit between identity capture and copy must fail closed."""
    manifest = {"tests/__init__.py": _sha256_bytes(b"original")}
    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "__init__.py").write_bytes(b"drifted")
    with pytest.raises(CampaignError, match="does not match the captured source identity"):
        runner_module._verify_workspace_copy(workspace, manifest)


# ---------------------------------------------------------------------------
# Round-12 regressions: fail-closed outcomes, identity binding, production
# drift differentials, metadata strength
# ---------------------------------------------------------------------------


def _consistent_survivor_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    """Turn the M13 kill into a production-consistent survivor record.

    The structured dump must describe a PASSED detecting run inside the mutated
    workspace; the runner classifies missing reports as infrastructure failure,
    so an empty dump is not a valid survivor fixture.
    """
    spec = next(s for s in MUTANT_CATALOG if s.mutant_id == "M13")
    record = next(r for r in artifact["mutants"] if r["id"] == "M13")
    dump = dict(record["mutant_result"]["visibility_dump"])
    workspace_path = dump["workspace_path"]
    node = spec.detecting_test
    record["mutant_result"] = {
        **record["mutant_result"],
        "outcome": OUTCOME_SURVIVED,
        "exit_code": 0,
        "failing_assertion": "",
        "failed_nodes": [],
        "call_phase_failures": 0,
        "setup_teardown_failures": 0,
        "visibility": "OK",
        "visibility_dump": {
            "workspace_origin_ok": True,
            "mutated_source_visible": True,
            "loaded_module_file": str(Path(workspace_path) / spec.file),
            "workspace_path": workspace_path,
            "reports": [
                {"nodeid": node, "when": "setup", "outcome": "passed", "longrepr_head": ""},
                {"nodeid": node, "when": "call", "outcome": "passed", "longrepr_head": ""},
                {"nodeid": node, "when": "teardown", "outcome": "passed", "longrepr_head": ""},
            ],
        },
        "target_report_failure_detail": "",
    }
    record["record_digest"] = _record_digest(record)
    return artifact


def test_release_acceptance_admits_admissible_optional_survivor(
    campaign_artifact: dict[str, Any],
) -> None:
    """F03: an admissible M13 survivor must not fail release acceptance."""
    artifact = _consistent_survivor_artifact(copy.deepcopy(campaign_artifact))
    assert_campaign_acceptance(artifact)
    assert validate_artifact(artifact)["verdict"] == "COMPLETE"


def test_contradictory_survivor_evidence_is_rejected(
    campaign_artifact: dict[str, Any],
) -> None:
    """R14-N01: structured survivor evidence must agree with the verdict."""

    def failed_report(record: dict[str, Any]) -> list[dict[str, Any]]:
        spec = next(s for s in MUTANT_CATALOG if s.mutant_id == "M13")
        return [
            {
                "nodeid": spec.detecting_test,
                "when": "call",
                "outcome": "failed",
                "longrepr_head": "AssertionError: killed",
                "exception_type": "AssertionError",
            }
        ]

    variants = {
        "contradictory reports": lambda record: record["mutant_result"]["visibility_dump"].update(
            {"reports": failed_report(record)}
        ),
        "missing call_phase_failures": lambda record: record["mutant_result"].pop(
            "call_phase_failures"
        ),
        "boolean zero": lambda record: record["mutant_result"].update(
            {"call_phase_failures": False}
        ),
        "missing setup_teardown_failures": lambda record: record["mutant_result"].pop(
            "setup_teardown_failures"
        ),
        "boolean setup zero": lambda record: record["mutant_result"].update(
            {"setup_teardown_failures": False}
        ),
        "foreign report identity": lambda record: record["mutant_result"]["visibility_dump"][
            "reports"
        ].append(
            {
                "nodeid": "tests/unit/test_unrelated.py::test_foreign",
                "when": "call",
                "outcome": "passed",
                "longrepr_head": "",
            }
        ),
        "non-OK visibility": lambda record: record["mutant_result"].update({"visibility": "STALE"}),
        "missing reports": lambda record: record["mutant_result"]["visibility_dump"].update(
            {"reports": []}
        ),
    }
    for label, mutate in variants.items():
        artifact = _consistent_survivor_artifact(copy.deepcopy(campaign_artifact))
        record = next(r for r in artifact["mutants"] if r["id"] == "M13")
        mutate(record)
        record["record_digest"] = _record_digest(record)
        artifact["summary"]["verdict"] = "FAILED"
        verdict = validate_artifact(artifact)
        assert verdict["verdict"] == "FAILED", label
        with pytest.raises(AssertionError):
            assert_campaign_acceptance(artifact)


def test_release_acceptance_rejects_optional_non_survivor_outcomes(
    campaign_artifact: dict[str, Any],
) -> None:
    """F01: NOT_RUN / missing / null / unknown outcomes are never admissible."""
    for mutation in (
        {"outcome": OUTCOME_NOT_RUN, "exit_code": None},
        {"outcome": None, "exit_code": None},
        {"outcome": "MADE_UP", "exit_code": 0},
    ):
        artifact = copy.deepcopy(campaign_artifact)
        record = next(r for r in artifact["mutants"] if r["id"] == "M13")
        record["mutant_result"] = {**record["mutant_result"], **mutation}
        record["record_digest"] = _record_digest(record)
        artifact["summary"]["verdict"] = "FAILED"
        verdict = validate_artifact(artifact)
        assert verdict["verdict"] == "FAILED", mutation
        with pytest.raises(AssertionError):
            assert_campaign_acceptance(artifact)


def test_optional_failure_evidence_never_yields_complete(
    campaign_artifact: dict[str, Any],
) -> None:
    """R14-N02: INVALID/INFRASTRUCTURE on an optional mutant stays diagnostic
    evidence; it must never produce a COMPLETE campaign, in the validator or in
    the release-acceptance contract."""
    for outcome in (OUTCOME_INVALID, OUTCOME_INFRASTRUCTURE):
        artifact = copy.deepcopy(campaign_artifact)
        record = next(r for r in artifact["mutants"] if r["id"] == "M13")
        record["mutant_result"] = {**record["mutant_result"], "outcome": outcome}
        record["record_digest"] = _record_digest(record)
        artifact["summary"]["verdict"] = "FAILED"
        verdict = validate_artifact(artifact)
        assert verdict["verdict"] == "FAILED", outcome
        assert any("recorded failure evidence" in p for p in verdict["problems"]), (
            outcome,
            verdict["problems"],
        )
        with pytest.raises(AssertionError):
            assert_campaign_acceptance(artifact)


def test_record_without_outcome_key_is_rejected(
    campaign_artifact: dict[str, Any],
) -> None:
    """F01: a missing outcome key is never admissible evidence."""
    artifact = copy.deepcopy(campaign_artifact)
    record = next(r for r in artifact["mutants"] if r["id"] == "M13")
    record["mutant_result"] = {
        key: value for key, value in record["mutant_result"].items() if key != "outcome"
    }
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    with pytest.raises(AssertionError):
        assert_campaign_acceptance(artifact)


def test_survivor_with_nonzero_exit_is_contradictory(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    record = next(r for r in artifact["mutants"] if r["id"] == "M13")
    record["mutant_result"] = {
        **record["mutant_result"],
        "outcome": OUTCOME_SURVIVED,
        "exit_code": 1,
    }
    record["record_digest"] = _record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("SURVIVED outcome contradicts exit code" in p for p in verdict["problems"])


def test_executable_file_outside_identity_snapshot_is_rejected(tmp_path: Path) -> None:
    """F02a: the manifest must be a subset of the identity snapshot. An
    executable file the identity excludes (here a .log suffix) cannot be bound,
    so the campaign aborts instead of copying unrecorded bytes."""
    export_root = tmp_path / "export"
    _copy_workspace(ROOT, export_root, _workspace_manifest(ROOT))
    probe = export_root / "tests" / "fixture_scope_probe.log"
    probe.write_text("outside the identity walk\n", encoding="utf-8")
    with pytest.raises(CampaignError, match="outside the snapshot"):
        run_campaign(export_root, None)
    assert not (export_root / "reports" / "mutation").exists()


def test_identity_inventory_matches_its_own_digest(tmp_path: Path) -> None:
    """F02a: digest and inventory come from ONE byte snapshot, so the digest is
    exactly reproducible from the inventory (no second capture to race)."""
    from scripts.evidence.identity import capture_identity_with_inventory

    root = tmp_path / "src"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    identity, inventory = capture_identity_with_inventory(root)
    recomputed = hashlib.sha256()
    for relative in sorted(inventory):
        recomputed.update(relative.encode("utf-8"))
        recomputed.update(b"\0")
        recomputed.update(inventory[relative].encode("ascii"))
        recomputed.update(b"\n")
    assert recomputed.hexdigest() == identity.source_digest
    assert len(inventory) == identity.source_file_count


def test_symlinked_directory_in_source_tree_is_rejected(tmp_path: Path) -> None:
    """F02b: a directory symlink could expose mutable files outside the verified
    inventory, so the campaign refuses to copy at all."""
    export_root = tmp_path / "export"
    _copy_workspace(ROOT, export_root, _workspace_manifest(ROOT))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mutable.py").write_text("MUTABLE = True\n", encoding="utf-8")
    (export_root / "tests" / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(CampaignError, match="symbolic links"):
        run_campaign(export_root, None)


def test_manifest_omission_race_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F02a: an inventory-covered executable file that disappears during
    manifest construction must abort instead of producing a workspace that
    silently diverges from the recorded identity."""
    export_root = tmp_path / "export"
    _copy_workspace(ROOT, export_root, _workspace_manifest(ROOT))
    victim = export_root / "tests" / "conftest.py"
    assert victim.is_file()
    real_iter = runner_module._iter_tree_files
    state = {"removed": False}

    def removing_iter(root: Path) -> list[str]:
        if not state["removed"] and root == export_root:
            state["removed"] = True
            victim.unlink()
        return real_iter(root)

    monkeypatch.setattr(runner_module, "_iter_tree_files", removing_iter)
    with pytest.raises(CampaignError, match="missing on disk"):
        run_campaign(export_root, None)


def test_unexpected_workspace_file_fails_file_set_equality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F02b production path: a file appearing during the copy must be rejected."""
    export_root = tmp_path / "export"
    _copy_workspace(ROOT, export_root, _workspace_manifest(ROOT))
    real_copy = runner_module._copy_workspace

    def copy_with_extra(root: Path, destination: Path, manifest: dict[str, str]) -> None:
        real_copy(root, destination, manifest)
        # A genuinely NEW file (not present in the manifest) changes fixture
        # behavior/collection if accepted.
        (destination / "tests" / "extra_probe.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(runner_module, "_copy_workspace", copy_with_extra)
    with pytest.raises(CampaignError, match="file set"):
        run_campaign(export_root, None)
