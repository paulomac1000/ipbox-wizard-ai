"""Mutation campaign execution and negative controls.

``test_mandatory_mutation_catalog_is_substantively_killed`` executes the REAL
bounded campaign (issue #15): every mandatory mutant is applied in an isolated
workspace and must be substantively killed by its targeted domain test. This
test is the campaign observation recorded by the
``tax.reference.mutation_testing`` capability - it is not a check of runner
implementation only.

The remaining tests are negative controls: synthetic workspaces and doctored
artifacts prove the machinery never counts infra errors as kills, never accepts
tampered or foreign-revision evidence, and never lets ordinary unit-test
results pose as a campaign.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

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
    OUTCOME_SURVIVED,
    CampaignError,
    _apply_mutation,
    _classify_mutant_run,
    _copy_workspace,
    _exercise_probe,
    _MutationNotApplicableError,
    _run_detecting_test,
    _sha256_bytes,
    _workspace_sanity,
    run_campaign,
)
from scripts.mutation.validate import ArtifactValidationError, validate_artifact

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_PATH = ROOT / "reports" / "mutation" / "mutation-campaign.json"
CAMPAIGN_BUDGET_SECONDS = 300


# ---------------------------------------------------------------------------
# The real campaign (this is the evidence, not a mock)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def campaign_artifact() -> dict[str, Any]:
    """Run the bounded campaign once per test module and persist the artifact."""
    artifact = run_campaign(ROOT, ARTIFACT_PATH)
    assert ARTIFACT_PATH.is_file()
    return artifact


def test_catalog_is_complete_and_frozen() -> None:
    validate_catalog()
    assert {spec.mutant_id for spec in MUTANT_CATALOG} == set(MANDATORY_MUTANT_IDS)


def test_mandatory_mutation_catalog_is_substantively_killed(
    campaign_artifact: dict[str, Any],
) -> None:
    artifact = campaign_artifact
    assert artifact["summary"]["duration_ms"] < CAMPAIGN_BUDGET_SECONDS * 1000, (
        "campaign exceeded the bounded runtime budget"
    )
    verdict = validate_artifact(artifact, expected_commit_sha=artifact["baseline"]["commit_sha"])
    assert verdict["verdict"] == "COMPLETE", verdict["problems"]
    assert verdict["mandatory_killed"] == verdict["mandatory_total"] == len(MANDATORY_MUTANT_IDS)
    for record in artifact["mutants"]:
        assert record["mutant_result"]["outcome"] == OUTCOME_KILLED, record["id"]
        assert record["patch"]["applied"] is True
        assert record["exercise"]["baseline_snippet_absent"] is True
        assert all(
            entry["module_resolves_inside_workspace"]
            for entry in record["workspace_sanity"].values()
        ), record["id"]
        assert record["mutant_result"]["exit_code"] == 1
        assert record["baseline_result"]["passed"] is True, record["id"]
    assert artifact["summary"]["main_tree_unchanged"] is True
    assert artifact["summary"]["workspace_disposition"] == "removed"
    # The persisted artifact must describe the same campaign as the evidence.
    persisted = json.loads(ARTIFACT_PATH.read_text(encoding="utf-8"))
    assert persisted["run_id"] == artifact["run_id"]
    assert {m["id"] for m in persisted["mutants"]} == set(MANDATORY_MUTANT_IDS)


# ---------------------------------------------------------------------------
# Runner mechanics - live synthetic sandbox controls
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
        spec, applied, exercise, sanity, None, "", mutant_proc, tail, 0
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_SURVIVED


def test_sandbox_syntax_error_mutant_is_invalid_not_killed(tmp_path: Path) -> None:
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    sanity = {"toy": _workspace_sanity(workspace, "toy")}
    assert sanity["toy"]["module_resolves_inside_workspace"] is True
    # A genuinely unparsable mutant: unbalanced parenthesis.
    spec = _toy_spec(
        "T02", "return left + right", "return (left + right", "tests/test_toy.py::test_add"
    )
    baseline_sha = _sha256_bytes((workspace / spec.file).read_bytes())
    applied = _apply_mutation(workspace, spec)
    exercise = _exercise_probe(workspace, spec, baseline_sha)
    mutant_proc, tail = _run_detecting_test(workspace, spec.detecting_test)
    record = runner_module._mutant_record(
        spec, applied, exercise, sanity, None, "", mutant_proc, tail, 0
    )
    outcome = record["mutant_result"]["outcome"]
    assert outcome in {OUTCOME_INVALID, OUTCOME_INFRASTRUCTURE}
    assert outcome != OUTCOME_KILLED


def test_sandbox_mutation_not_applicable_is_invalid(tmp_path: Path) -> None:
    workspace = _toy_workspace(tmp_path)
    spec = _toy_spec("T03", "def missing_symbol(): pass", "", "tests/test_toy.py::test_add")
    with pytest.raises(_MutationNotApplicableError):
        _apply_mutation(workspace, spec)


def test_imported_module_outside_workspace_is_infrastructure(tmp_path: Path) -> None:
    """If the exercised module is not the workspace copy, the run never counts."""
    workspace = _toy_workspace(tmp_path)
    _sandbox_baseline(workspace)
    spec = _toy_spec(
        "T04", "return left + right", "return left - right", "tests/test_toy.py::test_add"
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
        None,
        "",
        subprocess.CompletedProcess(args=[], returncode=1),
        "1 failed",
        0,
    )
    assert record["mutant_result"]["outcome"] == OUTCOME_INFRASTRUCTURE


def test_infrastructure_failures_are_never_kills() -> None:
    """Captured real exit codes: no-collector and internal errors never count."""
    spec = MUTANT_CATALOG[0]
    no_collector = "ERROR: found no collectors for tests/unit/test_missing.py::test_x"
    assert _classify_mutant_run(4, no_collector, spec) == OUTCOME_INFRASTRUCTURE
    assert _classify_mutant_run(3, "INTERNALERROR: pytest crashed", spec) == OUTCOME_INFRASTRUCTURE
    # A collection import error attributable to the mutated module is INVALID.
    broken_module_tail = (
        "ERROR collecting tests/unit/test_x.py\n"
        'E     File "/tmp/ws/python_helper/input_validation.py", line 18\n'
        "E       IndentationError: unexpected indent"
    )
    broken_spec = next(item for item in MUTANT_CATALOG if item.mutant_id == "M11")
    assert _classify_mutant_run(4, broken_module_tail, broken_spec) == OUTCOME_INVALID


def test_workspace_copy_excludes_cassettes(tmp_path: Path) -> None:
    workspace = tmp_path / "copy"
    _copy_workspace(ROOT, workspace)
    assert not (workspace / "tests" / "llm" / "vcr" / "cassettes").exists()
    assert (workspace / "python_helper" / "ipbox_calculator.py").is_file()
    assert (workspace / "scripts" / "mutation" / "runner.py").is_file()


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
# Validator - negative evidence controls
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
    record["record_digest"] = runner_module._record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)


def test_validator_reports_failed_for_consistent_survivor(
    campaign_artifact: dict[str, Any],
) -> None:
    """An honestly reported survivor yields a recomputed FAILED verdict."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["mutant_result"]["outcome"] = OUTCOME_SURVIVED
    record["mutant_result"]["exit_code"] = 0
    record["record_digest"] = runner_module._record_digest(record)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"


def test_validator_rejects_unapplied_mutation(campaign_artifact: dict[str, Any]) -> None:
    """An unapplied mutation under a COMPLETE verdict is rejected; an honest
    FAILED summary yields problems naming the unapplied mutant."""
    artifact = copy.deepcopy(campaign_artifact)
    record = artifact["mutants"][0]
    record["patch"]["applied"] = False
    record["record_digest"] = runner_module._record_digest(record)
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
    record["record_digest"] = runner_module._record_digest(record)
    with pytest.raises(ArtifactValidationError, match="disagrees"):
        validate_artifact(artifact)
    artifact["summary"]["verdict"] = "FAILED"
    verdict = validate_artifact(artifact)
    assert verdict["verdict"] == "FAILED"
    assert any("proof-of-exercise" in problem for problem in verdict["problems"])


def test_validator_rejects_foreign_catalog(campaign_artifact: dict[str, Any]) -> None:
    artifact = copy.deepcopy(campaign_artifact)
    artifact["catalog_digest"] = "deadbeef"
    with pytest.raises(ArtifactValidationError, match="different catalog"):
        validate_artifact(artifact)


def test_validator_accepts_the_real_artifact(campaign_artifact: dict[str, Any]) -> None:
    verdict = validate_artifact(
        copy.deepcopy(campaign_artifact),
        expected_commit_sha=campaign_artifact["baseline"]["commit_sha"],
    )
    assert verdict["verdict"] == "COMPLETE"


def test_campaign_artifact_is_gitignored() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "reports/" in gitignore
