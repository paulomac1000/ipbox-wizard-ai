"""Regression tests for capability-level evaluation evidence reporting."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_evidence_release
from scripts.evidence import PRODUCER_RECEIPT_VERSION, SCHEMA_VERSION, aggregate, cli, execution
from scripts.evidence.aggregate import ScenarioInventory, build_report, validate_report
from scripts.evidence.dimensions import (
    Activation,
    Compatibility,
    Coverage,
    EvidenceStatus,
    Execution,
    Milestone,
    Provenance,
)
from scripts.evidence.identity import IdentityError, capture_identity, same_source
from scripts.evidence.junitxml import JUnitError, parse_junit
from scripts.evidence.producers import (
    EvidenceError,
    artifact_path,
    begin_run,
    finish_run,
    load_identity_after,
    load_receipts,
    python_identity,
    resolve_producer_argv,
    run_producer,
)
from scripts.evidence.registry import CAPABILITIES, validate_registry
from scripts.evidence.suite_policy import SUITE_POLICIES, SuitePolicy, validate_suite_policies
from scripts.mutation.runner import _record_digest as _mutation_record_digest

ROOT = Path(__file__).resolve().parents[2]
_REAL_IS_CROSS_CHECKOUT = aggregate.is_cross_checkout
MODELS = ("m/one", "m/two")
SCENARIOS = ("s1", "s2")
RUN_ID = "20260101T000000Z-abcdef01"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _junit(cases: list[tuple[str, str, str]]) -> str:
    failures = sum(1 for _, _, outcome in cases if outcome == "failure")
    errors = sum(1 for _, _, outcome in cases if outcome == "error")
    skipped = sum(1 for _, _, outcome in cases if outcome == "skipped")
    body: list[str] = []
    for classname, name, outcome in cases:
        inner = ""
        if outcome == "failure":
            inner = "<failure message='boom'/>"
        elif outcome == "error":
            inner = "<error message='boom'/>"
        elif outcome == "skipped":
            inner = "<skipped/>"
        body.append(f"<testcase classname={classname!r} name={name!r}>{inner}</testcase>")
    header = (
        f"<testsuite tests='{len(cases)}' failures='{failures}' "
        f"errors='{errors}' skipped='{skipped}'>"
    )
    return "<?xml version='1.0'?>" + header + "".join(body) + "</testsuite>"


def _contract_argv(name: str, run_dir: Path) -> list[str]:
    if name == "unit-tests":
        return [
            sys.executable,
            "-m",
            "pytest",
            "tests/unit",
            "--cov=python_helper",
            "--cov-report=term-missing",
            "--cov-fail-under=90",
            f"--junitxml={run_dir / 'unit.junit.xml'}",
        ]
    if name == "free-suite":
        return [
            sys.executable,
            "-m",
            "pytest",
            "tests",
            f"--junitxml={run_dir / 'free-suite.junit.xml'}",
            "-q",
        ]
    if name == "cassette-policy":
        return [sys.executable, "scripts/check_cassette_policy.py"]
    if name == "vcr-precommit":
        return [sys.executable, "scripts/vcr_precommit.py", "--all-models"]
    if name == "benchmark-report":
        return [
            sys.executable,
            "scripts/benchmark_report.py",
            f"--output={run_dir / 'benchmark-summary.json'}",
        ]
    if name == "playback-all":
        return ["./scripts/verify_all_models.sh"]
    return ["python", "-c", "pass"]


def _required_cases() -> list[tuple[str, str, str]]:
    cases: dict[tuple[str, str], str] = {}
    for capability in CAPABILITIES:
        for test_id in capability.unit_tests:
            module, name = test_id.split("::")
            classname = module[:-3].replace("/", ".")
            emitted = f"{name}[nan]" if name == "test_money_rejects_nonfinite" else name
            cases[(classname, emitted)] = "passed"
    return [(classname, name, outcome) for (classname, name), outcome in cases.items()]


def _required_ids() -> list[str]:
    return [
        f"{classname.replace('.', '/')}.py::{name}"
        for classname, name, _outcome in _required_cases()
    ]


def _playback_cases(
    scenarios: tuple[str, ...], outcome: str = "passed"
) -> list[tuple[str, str, str]]:
    return [
        ("tests.llm.test_scenarios", f"test_ipbox_scenario[{scenario}]", outcome)
        for scenario in scenarios
    ]


def _expected_collector() -> object:
    def fake_collect(_root: Path, target: str) -> tuple[str, ...]:
        if target == "tests/unit":
            return tuple(_required_ids())
        if target == "tests":
            return tuple(
                [*_required_ids(), *[aggregate.expected_playback_id(item) for item in SCENARIOS]]
            )
        raise AssertionError(f"unexpected collection target {target!r}")

    return fake_collect


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, payload: dict) -> None:
    _write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _run_window(run_dir: Path) -> tuple[str, str]:
    run_payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    started = run_payload["started_at"]
    after_path = run_dir / "identity-after.json"
    if after_path.is_file():
        finished = json.loads(after_path.read_text(encoding="utf-8"))["captured_at"]
    else:
        finished = started
    return started, finished


def _synthetic_mutation_campaign(identity: dict) -> dict:
    """A minimal but fully valid campaign artifact for synthetic evidence runs."""
    from scripts.mutation.catalog import MUTANT_CATALOG
    from scripts.mutation.runner import (
        OUTCOME_KILLED,
        SCHEMA_VERSION,
        _record_digest,
    )

    git = identity.get("source") == "git"
    baseline = {
        "source": identity.get("source", "git"),
        "commit_sha": identity.get("commit_sha") if git else None,
        "tree_sha": identity.get("tree_sha") if git else None,
        "source_digest": identity.get("source_digest") or "synthetic-digest",
        "source_file_count": 1,
    }
    records = []
    for spec in MUTANT_CATALOG:
        workspace_path = identity.get("workspace_path") or "/synthetic"
        loaded_module_file = workspace_path.rstrip("/") + "/" + spec.file
        record = {
            "id": spec.mutant_id,
            "title": spec.title,
            "family": spec.family,
            "file": spec.file,
            "detecting_test": spec.detecting_test,
            "detecting_assertion": spec.detecting_assertion,
            "rationale": spec.rationale,
            "patch": {
                "find_sha256": hashlib.sha256(spec.find.encode()).hexdigest(),
                "replace_sha256": (
                    hashlib.sha256(spec.replace.encode()).hexdigest() if spec.replace else None
                ),
                "applied": True,
                "mutated_file_sha256": "2" * 64,
            },
            "exercise": {
                # Deletion mutants have no replacement marker: the bytes-level
                # change is the proof.
                "mutated_snippet_present": True,
                "baseline_snippet_absent": True,
                "file_changed_vs_baseline": True,
            },
            "workspace_sanity": {"synthetic": {"module_resolves_inside_workspace": True}},
            "baseline_result": {"exit_code": 0, "passed": True, "stdout_tail": "1 passed"},
            "mutant_result": {
                "command": "synthetic",
                "exit_code": 1,
                "outcome": OUTCOME_KILLED,
                "failing_assertion": "E   assert 390 == 325",
                "failed_nodes": [spec.detecting_test],
                "call_phase_failures": 1,
                "setup_teardown_failures": 0,
                "visibility": "OK",
                "visibility_dump": {
                    "workspace_origin_ok": True,
                    "mutated_source_visible": True,
                    "loaded_module_file": loaded_module_file,
                    "workspace_path": workspace_path,
                    "reports": [
                        {
                            "nodeid": spec.detecting_test,
                            "when": "setup",
                            "outcome": "passed",
                            "exception_type": None,
                            "longrepr_head": "",
                        },
                        {
                            "nodeid": spec.detecting_test,
                            "when": "call",
                            "outcome": "failed",
                            "exception_type": "AssertionError",
                            "longrepr_head": "E   assert 390 == 325",
                        },
                        {
                            "nodeid": spec.detecting_test,
                            "when": "teardown",
                            "outcome": "passed",
                            "exception_type": None,
                            "longrepr_head": "",
                        },
                    ],
                },
                "stdout_tail": "1 failed",
                "duration_ms": 1,
            },
            "record_digest": "",
        }
        record["record_digest"] = _record_digest(record)
        records.append(record)
    from scripts.mutation.catalog import catalog_digest

    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": RUN_ID,
        "generated_at": "2026-01-01T00:00:00Z",
        "baseline": baseline,
        "catalog_digest": catalog_digest(),
        "catalog_size": len(MUTANT_CATALOG),
        "mutants": records,
        "summary": {
            "KILLED": len(records),
            "SURVIVED": 0,
            "INVALID": 0,
            "INFRASTRUCTURE_ERROR": 0,
            "NOT_RUN": 0,
            "total": len(records),
            "mandatory_total": 12,
            "mandatory_killed": 12,
            "verdict": "COMPLETE",
            "abort_note": None,
            "unaccounted_mutants": [],
            "cleanup_ok": True,
            "main_tree_unchanged": True,
            "workspace_disposition": "removed",
            "workspace_removed": True,
            "duration_ms": 1,
        },
        "limitations": ["synthetic"],
    }


def _receipt(
    run_dir: Path,
    name: str,
    artifacts: tuple[str, ...],
    *,
    identity: dict,
    run_id: str = RUN_ID,
    exit_code: int = 0,
    argv: list[str] | None = None,
) -> None:
    if name == "unit-tests" and "mutation-campaign.json" not in artifacts:
        artifacts = (*artifacts, "mutation-campaign.json")
        campaign_path = run_dir / "mutation-campaign.json"
        if not campaign_path.exists():
            # The run payload is written by begin_run before receipts; read the
            # recorded root to compute the per-spec loaded module paths.
            run_payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            synthetic_workspace = str(Path(run_payload["root"]).resolve())
            synthetic = _synthetic_mutation_campaign(identity)
            synthetic["summary"]["synthetic_workspace"] = synthetic_workspace
            for record in synthetic["mutants"]:
                dump = record["mutant_result"].get("visibility_dump")
                if isinstance(dump, dict):
                    dump["workspace_path"] = synthetic_workspace
                    dump["loaded_module_file"] = (
                        synthetic_workspace.rstrip("/") + "/" + record["file"]
                    )
                record["record_digest"] = _mutation_record_digest(record)
            _write_json(campaign_path, synthetic)
    rows = []
    for relative in artifacts:
        path = run_dir / relative
        if path.is_file():
            rows.append(
                {
                    "path": relative,
                    "present": True,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "bytes": path.stat().st_size,
                }
            )
        else:
            rows.append({"path": relative, "present": False})
    started, finished = _run_window(run_dir)
    run_payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    selected_root = Path(run_payload["root"])
    recorded_argv = _contract_argv(name, run_dir) if argv is None else argv
    executed_argv = list(recorded_argv)
    if recorded_argv and recorded_argv[0].endswith(".sh"):
        executed_argv = [
            execution.bash_executable(),
            str(selected_root / "scripts/verify_all_models.sh"),
        ]
    payload = {
        "schema_version": PRODUCER_RECEIPT_VERSION,
        "run_id": run_id,
        "name": name,
        "argv": recorded_argv,
        "executed_argv": executed_argv,
        "exit_code": exit_code,
        "started_at": started,
        "finished_at": finished,
        "identity_before": identity,
        "identity_after": identity,
        "source_stable": True,
        "python": python_identity(),
        "contract": name
        if name
        in {
            "unit-tests",
            "free-suite",
            "cassette-policy",
            "vcr-precommit",
            "benchmark-report",
            "playback-all",
        }
        else None,
        "stdout_sha256": "0" * 64,
        "stdout_bytes": 0,
        "stderr_sha256": "0" * 64,
        "stderr_bytes": 0,
        "artifacts": rows,
    }
    _write_json(run_dir / "receipts" / f"{name}.json", payload)


def _benchmark_summary() -> dict:
    return {
        "scenario_count": len(SCENARIOS),
        "cassette_root": "/synthetic",
        "models": [
            {
                "model": model,
                "recorded": len(SCENARIOS),
                "missing": [],
                "orphan_files": [],
                "orphan_manifest_entries": [],
                "integrity_errors": [],
                "actual_cost_usd": 0.5 if index == 0 else 0.25,
                "complete_and_valid": True,
            }
            for index, model in enumerate(MODELS)
        ],
        "all_complete_and_valid": True,
    }


def build_valid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, use_git: bool = True
) -> tuple[Path, Path]:
    monkeypatch.setattr(aggregate, "BENCHMARK_MODELS", MODELS)
    monkeypatch.setattr(aggregate, "model_inventory", lambda _root: MODELS)
    monkeypatch.setattr(aggregate, "is_cross_checkout", lambda _root: False)
    monkeypatch.setattr(
        aggregate,
        "scenario_inventory",
        lambda *args, **kwargs: ScenarioInventory(SCENARIOS),
    )
    monkeypatch.setattr(aggregate, "collect_expected_ids", _expected_collector())
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "README.md", "synthetic source\n")
    script = root / "scripts" / "verify_all_models.sh"
    _write(script, "#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    cassettes = root / "tests/llm/vcr/cassettes"
    _write(cassettes / "m" / "one.yaml", "id: s1\n")
    _write(cassettes / "m" / "two.yaml", "id: s2\n")
    if use_git:
        _git(root, "init", "-q")
        _git(root, "add", ".")
        _git(root, "commit", "-q", "-m", "init")

    run_dir = tmp_path / "run"
    context = begin_run(run_dir, root, run_id=RUN_ID)
    identity = context.identity.to_dict()
    cassette_root = str(cassettes.resolve())
    cassette_digest = aggregate.cassette_set_digest(cassettes)
    assert cassette_digest is not None

    unit_cases = _required_cases()
    free_cases = [*unit_cases, *_playback_cases(SCENARIOS, "skipped")]
    _write(run_dir / "unit.junit.xml", _junit(unit_cases))
    _write(run_dir / "free-suite.junit.xml", _junit(free_cases))
    summary = _benchmark_summary()
    summary["cassette_root"] = cassette_root
    _write_json(run_dir / "benchmark-summary.json", summary)

    entries = []
    for index, model in enumerate(MODELS):
        junit_name = f"playback-{index}.junit.xml"
        _write(run_dir / junit_name, _junit(_playback_cases(SCENARIOS)))
        path = run_dir / junit_name
        entries.append(
            {
                "model": model,
                "junit": junit_name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "bytes": path.stat().st_size,
            }
        )
    _write_json(
        run_dir / "playback-manifest.json",
        {
            "schema_version": "playback-manifest/1",
            "run_id": RUN_ID,
            "cassette_root": cassette_root,
            "cassette_set_digest": cassette_digest,
            "entries": entries,
        },
    )

    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=identity)
    _receipt(run_dir, "free-suite", ("free-suite.junit.xml",), identity=identity)
    _receipt(run_dir, "cassette-policy", (), identity=identity)
    _receipt(run_dir, "vcr-precommit", (), identity=identity)
    _receipt(run_dir, "benchmark-report", ("benchmark-summary.json",), identity=identity)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=identity)
    finish_run(run_dir, root)
    return run_dir, root


def _refresh_playback_manifest(run_dir: Path) -> None:
    path = run_dir / "playback-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    for entry in manifest["entries"]:
        junit = run_dir / entry["junit"]
        entry["sha256"] = hashlib.sha256(junit.read_bytes()).hexdigest()
        entry["bytes"] = junit.stat().st_size
    _write_json(path, manifest)
    if (run_dir / "receipts" / "playback-all.json").is_file():
        _receipt(
            run_dir,
            "playback-all",
            ("playback-manifest.json",),
            identity=_identity(run_dir),
        )


def _set_identity_dirty(run_dir: Path, dirty: bool) -> None:
    for name in ("run.json", "identity-after.json"):
        path = run_dir / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        identity = payload.get("identity", payload)
        identity["dirty"] = dirty
        _write_json(path, payload)
    for path in (run_dir / "receipts").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["identity_before"] = {**payload["identity_before"], "dirty": dirty}
        payload["identity_after"] = {**payload["identity_after"], "dirty": dirty}
        _write_json(path, payload)


def _identity(run_dir: Path) -> dict:
    import json as _json

    payload = _json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    return payload["identity"]


def _capability(report: dict, capability_id: str) -> dict:
    return next(row for row in report["capabilities"] if row["capability_id"] == capability_id)


def _suite(report: dict, suite_id: str) -> dict:
    return next(row for row in report["suites"] if row["suite_id"] == suite_id)


# ---------------------------------------------------------------------------
# Registry and suite policy
# ---------------------------------------------------------------------------


def test_registry_is_one_canonical_source_of_capability_ids() -> None:
    validate_registry()
    ids = [capability.capability_id for capability in CAPABILITIES]
    assert len(ids) == len(set(ids)) == 25
    assert "tax.engine.nexus" in ids
    assert "llm.decision_protocol.replay" in ids
    assert "llm.reliability.drift" in ids


def test_registry_binds_capabilities_to_real_test_functions() -> None:
    for capability in CAPABILITIES:
        for test_id in capability.unit_tests:
            module, name = test_id.split("::")
            # Parametrized node ids keep the parametrization suffix in the JUnit;
            # the bound function is the base name.
            base_name = name.split("[", 1)[0]
            source = (ROOT / module).read_text(encoding="utf-8")
            assert f"def {base_name}(" in source, test_id


def test_registry_never_lets_an_unimplemented_capability_declare_evidence() -> None:
    from dataclasses import replace

    pending = next(capability for capability in CAPABILITIES if capability.not_implemented)
    with pytest.raises(ValueError, match="cannot declare required evidence"):
        replace(pending, unit_tests=("tests/unit/test_calculator_core.py::test_x",))
    with pytest.raises(ValueError, match="needs an owner"):
        replace(pending, future_owner_issue=None)


def test_suite_policy_keeps_only_active_suites_as_required_gates() -> None:
    validate_suite_policies()
    for policy in SUITE_POLICIES:
        if policy.activation is Activation.ACTIVE:
            assert policy.required is True
        else:
            assert policy.required is False
            assert policy.owner_issue is not None
            assert policy.reason.strip()


# ---------------------------------------------------------------------------
# Positive control
# ---------------------------------------------------------------------------


def test_valid_run_is_complete_and_release_admissible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["evidence_status"] == EvidenceStatus.COMPLETE.value
    assert report["release_admissible"] is True
    assert report["matrix"]["complete"] is True
    assert report["matrix"]["observed_executions"] == len(MODELS) * len(SCENARIOS)
    assert report["run"]["source_stable_during_run"] is True
    assert _capability(report, "tax.engine.nexus")["coverage"] == Coverage.DIRECT.value
    assert _capability(report, "tax.engine.nexus")["execution"] == Execution.PASS.value
    assert _capability(report, "llm.decision_protocol.replay")["execution"] == Execution.PASS.value
    assert report["cost"]["scope"] == "accepted_cassettes_only"
    assert report["cost"]["amount_usd"] == 0.75
    assert report["cost"]["ledger_owner_issue"] == 13


# ---------------------------------------------------------------------------
# Evidence integrity
# ---------------------------------------------------------------------------


def test_missing_producer_receipt_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    (run_dir / "receipts" / "unit-tests.json").unlink()
    with pytest.raises(EvidenceError, match="missing producer receipt"):
        build_report(run_dir, root)


@pytest.mark.parametrize(
    "content",
    ["", "not xml", "<testsuite></testsuite>", "<other/>"],
)
def test_empty_or_malformed_report_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _write(run_dir / "unit.junit.xml", content)
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    with pytest.raises(EvidenceError):
        build_report(run_dir, root)


def test_junit_parser_maps_failure_error_and_skipped_tags(tmp_path: Path) -> None:
    path = tmp_path / "outcomes.xml"
    _write(
        path,
        _junit(
            [
                ("tests.unit.test_x", "test_pass", "passed"),
                ("tests.unit.test_x", "test_fail", "failure"),
                ("tests.unit.test_x", "test_error", "error"),
                ("tests.unit.test_x", "test_skip", "skipped"),
            ]
        ),
    )
    report = parse_junit(path)
    assert report.by_id["tests/unit/test_x.py::test_pass"].outcome == "passed"
    assert report.by_id["tests/unit/test_x.py::test_fail"].outcome == "failed"
    assert report.by_id["tests/unit/test_x.py::test_error"].outcome == "error"
    assert report.by_id["tests/unit/test_x.py::test_skip"].outcome == "skipped"
    assert report.failed == 2
    assert report.skipped == 1


def test_duplicate_test_ids_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "dup.xml"
    _write(
        path,
        _junit(
            [
                ("tests.unit.test_x", "test_a", "passed"),
                ("tests.unit.test_x", "test_a", "passed"),
            ]
        ),
    )
    with pytest.raises(JUnitError, match="duplicate test id"):
        parse_junit(path)


def test_artifact_hash_tampering_invalidates_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    (run_dir / "unit.junit.xml").write_text(
        (run_dir / "unit.junit.xml").read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert report["release_admissible"] is False
    assert any("sha256 mismatch" in problem for problem in report["blocking_problems"])


def test_receipt_from_another_run_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        run_id="20260101T000000Z-00000000",
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("belongs to run" in problem for problem in report["blocking_problems"])


def test_source_change_during_run_invalidates_clean_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    after = load_identity_after(run_dir)
    payload = after.to_dict()
    payload["source_digest"] = "0" * 64
    _write_json(run_dir / "identity-after.json", payload)
    report = build_report(run_dir, root)
    assert report["run"]["source_stable_during_run"] is False
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert _capability(report, "tax.engine.nexus")["provenance"] == Provenance.INVALID.value


def test_dirty_run_is_labelled_and_not_release_admissible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _set_identity_dirty(run_dir, True)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.COMPLETE.value
    assert report["run"]["clean_tree_proven"] is False
    assert report["release_admissible"] is False


def test_stale_commit_is_not_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    for name in ("run.json", "identity-after.json"):
        path = run_dir / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        identity = payload.get("identity", payload)
        identity["commit_sha"] = "b" * 40
        _write_json(path, payload)
    report = build_report(run_dir, root)
    assert report["run"]["evaluated_against_current_tree"] == Compatibility.STALE.value
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert report["release_admissible"] is False


def test_artifact_reference_cannot_escape_the_run_directory(tmp_path: Path) -> None:
    with pytest.raises(EvidenceError, match="escapes the run directory"):
        artifact_path(tmp_path, "../outside.json")
    with pytest.raises(EvidenceError, match="escapes the run directory"):
        artifact_path(tmp_path, "/etc/passwd")


# ---------------------------------------------------------------------------
# Completeness
# ---------------------------------------------------------------------------


def test_missing_required_unit_test_blocks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        case for case in _required_cases() if case[1] != "test_nexus_classification_and_aggregation"
    ]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    nexus = _capability(report, "tax.engine.nexus")
    assert nexus["execution"] == Execution.NOT_RUN.value
    assert nexus["coverage"] == Coverage.PARTIAL.value
    assert nexus["reason"] is not None
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert report["release_admissible"] is False


def test_skipped_required_test_is_not_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        (
            classname,
            name,
            "skipped" if name == "test_nexus_classification_and_aggregation" else outcome,
        )
        for classname, name, outcome in _required_cases()
    ]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    nexus = _capability(report, "tax.engine.nexus")
    assert nexus["execution"] == Execution.SKIPPED.value
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value


def test_failed_required_test_fails_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        (
            classname,
            name,
            "failure" if name == "test_nexus_classification_and_aggregation" else outcome,
        )
        for classname, name, outcome in _required_cases()
    ]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert _capability(report, "tax.engine.nexus")["execution"] == Execution.FAIL.value
    assert report["evidence_status"] == EvidenceStatus.FAIL.value


def test_collection_error_blocks_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [*_required_cases(), ("", "tests/unit/test_broken.py", "error")]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert any("collection error" in problem for problem in report["blocking_problems"])


def test_missing_playback_model_blocks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["entries"] = manifest["entries"][:1]
    _write_json(run_dir / "playback-manifest.json", manifest)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert MODELS[1] in report["matrix"]["missing_models"]
    assert _capability(report, "llm.decision_protocol.replay")["execution"] != Execution.PASS.value


def test_missing_playback_scenario_blocks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _write(run_dir / "playback-0.junit.xml", _junit(_playback_cases((SCENARIOS[0],))))
    _refresh_playback_manifest(run_dir)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert report["matrix"]["missing_tests"]


def test_duplicate_playback_result_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    duplicate = _playback_cases((SCENARIOS[0],)) * 2
    _write(run_dir / "playback-0.junit.xml", _junit(duplicate))
    _refresh_playback_manifest(run_dir)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_skipped_playback_test_blocks_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        (classname, name, "skipped" if scenario == SCENARIOS[0] else outcome)
        for (classname, name, outcome), scenario in zip(
            _playback_cases(SCENARIOS), SCENARIOS, strict=True
        )
    ]
    _write(run_dir / "playback-0.junit.xml", _junit(cases))
    _refresh_playback_manifest(run_dir)
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value


def test_nonzero_exit_with_green_report_fails_and_is_not_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir), exit_code=1)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.FAIL.value
    assert any("non-passing" in problem for problem in report["blocking_problems"])


def test_contradictory_benchmark_summary_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    summary = _benchmark_summary()
    summary["all_complete_and_valid"] = False
    summary["models"][0]["complete_and_valid"] = False
    _write_json(run_dir / "benchmark-summary.json", summary)
    _receipt(run_dir, "benchmark-report", ("benchmark-summary.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


# ---------------------------------------------------------------------------
# Semantic evidence and activation policy
# ---------------------------------------------------------------------------


def test_replay_is_never_promoted_to_live_and_unit_is_never_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    replay = _capability(report, "llm.decision_protocol.replay")
    assert "REPLAY" in replay["evidence_kinds"]
    assert "LIVE" not in replay["evidence_kinds"]
    assert report["run"]["execution_mode"] == "mixed_offline"
    extraction = _capability(report, "document.extraction")
    assert extraction["coverage"] == Coverage.NONE.value
    assert extraction["execution"] == Execution.NOT_RUN.value
    assert extraction["future_owner_issue"] == 16


def test_independent_oracle_and_mutation_testing_are_implemented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    oracle = _capability(report, "tax.reference.independent_oracle")
    assert oracle["coverage"] == Coverage.DIRECT.value
    assert oracle["execution"] == Execution.PASS.value
    assert oracle["provenance"] == Provenance.VERIFIED.value
    assert oracle["observed_evidence"]
    mutation = _capability(report, "tax.reference.mutation_testing")
    assert mutation["coverage"] == Coverage.DIRECT.value
    assert mutation["execution"] == Execution.PASS.value
    assert mutation["provenance"] == Provenance.VERIFIED.value
    gate_text = " ".join(report["unresolved_gates"])
    assert "independent_oracle" not in gate_text
    assert "mutation_testing" not in gate_text


def test_inactive_suite_is_never_reported_as_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    for suite_id in ("security.adversarial", "document.extraction", "agent.workflow"):
        row = _suite(report, suite_id)
        assert row["activation"] in {
            Activation.NOT_ACTIVE.value,
            Activation.PENDING_APPROVAL.value,
        }
        assert row["complete"] is False
        assert row["observed_executions"] == 0
        assert all(milestone["state"] != "ACHIEVED" for milestone in row["milestones"])


def test_activated_complete_suite_is_the_only_achieved_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    for suite_id in ("deterministic.unit", "llm.replay.decision_protocol"):
        row = _suite(report, suite_id)
        assert row["activation"] == Activation.ACTIVE.value
        assert row["complete"] is True
        states = {milestone["milestone"]: milestone["state"] for milestone in row["milestones"]}
        assert states["REGRESSION_BASELINE_ACCEPTED"] == "ACHIEVED"
        assert states["RELIABILITY_EVALUATED"] == "PENDING_APPROVAL"


def test_mock_evidence_cannot_satisfy_a_declared_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    report["capabilities"][0]["evidence_kinds"] = ["MOCK"]
    with pytest.raises(EvidenceError, match="MOCK evidence"):
        validate_report(report)


# ---------------------------------------------------------------------------
# Security and robustness
# ---------------------------------------------------------------------------


def test_report_never_contains_the_provider_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    secret = "sk-or-v1-this-must-not-leak"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    report = build_report(run_dir, root)
    assert secret not in json.dumps(report, ensure_ascii=False)


def test_validator_rejects_a_report_leaking_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    secret = "sk-or-v1-this-must-not-leak"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    report = build_report(run_dir, root)
    report["capabilities"][0]["title"] = secret
    with pytest.raises(EvidenceError, match="leaks"):
        validate_report(report)


def test_verifiers_never_execute_live_calls_or_rewrite_cassettes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cassettes = sorted((ROOT / "tests/llm/vcr/cassettes").glob("*/*.yaml"))
    before = {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in cassettes}
    report = build_report(run_dir, root)
    after = {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in cassettes}
    assert before == after
    assert report["run"]["execution_mode"] in {"mixed_offline", "offline_replay"}
    assert all(artifact["path"] for artifact in report["artifacts"])


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


def test_source_digest_includes_untracked_files(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    before = capture_identity(root)
    assert before.dirty is False
    _write(root / "untracked.txt", "new\n")
    after = capture_identity(root)
    assert after.dirty is True
    assert after.source_digest != before.source_digest
    assert after.source_file_count == before.source_file_count + 1


def test_same_source_rejects_a_dirty_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    clean = capture_identity(root)
    dirty = type(clean)(**{**clean.to_dict(), "dirty": True})
    assert same_source(clean, dirty) is False


def test_receipts_and_artifacts_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, _root = build_valid_run(tmp_path, monkeypatch)
    receipts = load_receipts(run_dir)
    assert set(receipts) == {
        "unit-tests",
        "free-suite",
        "cassette-policy",
        "vcr-precommit",
        "benchmark-report",
        "playback-all",
    }


def test_makefile_keeps_the_canonical_gate_and_adds_evidence() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "full: test verify" in makefile
    assert "evidence" in next(line for line in makefile.splitlines() if line.startswith(".PHONY"))
    assert "$(EVIDENCE) generate" in makefile
    assert "$(EVIDENCE) begin" in makefile
    assert "env -i" in makefile


def test_cli_inventory_lists_the_registry() -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_"))
    }
    result = subprocess.run(
        ["python", "-m", "scripts.evidence", "inventory"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "tax.engine.nexus" in result.stdout
    assert "llm.reliability.drift" in result.stdout
    assert os.environ.get("OPENROUTER_API_KEY", "absent") not in result.stdout


# ---------------------------------------------------------------------------
# Reviewer-driven hardening
# ---------------------------------------------------------------------------


def test_modified_playback_report_after_receipt_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    path = run_dir / "playback-0.junit.xml"
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("JUnit digest" in problem for problem in report["blocking_problems"])


def test_reused_playback_result_for_two_models_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["entries"][1]["junit"] = manifest["entries"][0]["junit"]
    _write_json(run_dir / "playback-manifest.json", manifest)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("reuses result" in problem for problem in report["blocking_problems"])


def test_cassette_tree_tamper_invalidates_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cassette = root / "tests/llm/vcr/cassettes/m/one.yaml"
    cassette.write_text("id: tampered\n", encoding="utf-8")
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert any("cassette set digest" in problem for problem in report["blocking_problems"])


def test_external_cassette_tree_is_not_release_admissible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    external = tmp_path / "external-cassettes" / "m"
    external.mkdir(parents=True)
    (external / "one.yaml").write_text("id: s1\n", encoding="utf-8")
    (external / "two.yaml").write_text("id: s2\n", encoding="utf-8")
    external_root = external.parent
    digest = aggregate.cassette_set_digest(external_root)
    assert digest is not None

    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["cassette_root"] = str(external_root)
    manifest["cassette_set_digest"] = digest
    _write_json(run_dir / "playback-manifest.json", manifest)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))

    summary = json.loads((run_dir / "benchmark-summary.json").read_text(encoding="utf-8"))
    summary["cassette_root"] = str(external_root)
    _write_json(run_dir / "benchmark-summary.json", summary)
    _receipt(run_dir, "benchmark-report", ("benchmark-summary.json",), identity=_identity(run_dir))

    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.COMPLETE.value
    assert report["run"]["external_cassette_tree"] is True
    assert report["release_admissible"] is False


def test_free_suite_failure_blocks_a_complete_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [*_required_cases(), ("tests.unit.test_other", "test_unmapped", "failure")]
    _write(run_dir / "free-suite.junit.xml", _junit(cases))
    _receipt(run_dir, "free-suite", ("free-suite.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.FAIL.value
    assert any("failing or erroring" in problem for problem in report["blocking_problems"])


def test_free_suite_without_any_pass_is_not_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [(classname, name, "skipped") for classname, name, _ in _required_cases()]
    _write(run_dir / "free-suite.junit.xml", _junit(cases))
    _receipt(run_dir, "free-suite", ("free-suite.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert any("no test passed" in problem for problem in report["blocking_problems"])


def test_unmapped_unit_failure_blocks_a_complete_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [*_required_cases(), ("tests.unit.test_other", "test_unmapped", "failure")]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.FAIL.value


def test_producer_cannot_receipt_an_output_it_did_not_write(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    stale = run_dir / "stale.junit.xml"
    _write(stale, "stale bytes\n")
    exit_code = run_producer(
        run_dir, root, "noop", [sys.executable, "-c", "pass"], ("stale.junit.xml",)
    )
    assert exit_code == 0
    receipt = load_receipts(run_dir)["noop"]
    assert receipt.artifacts[0]["present"] is False
    assert not stale.exists()


def test_git_status_config_cannot_hide_untracked_content(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "config", "status.showUntrackedFiles", "no")
    _write(root / "untracked.txt", "new\n")
    identity = capture_identity(root)
    assert identity.dirty is True


def test_filesystem_run_is_complete_but_not_release_admissible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch, use_git=False)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.COMPLETE.value
    assert report["run"]["clean_tree_proven"] is False
    assert report["release_admissible"] is False


def test_makefile_orders_aggregation_after_both_producers() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "test: quality evidence-init" in makefile
    assert "verify: evidence-init" in makefile
    assert "evidence: test verify" in makefile
    assert "full: test verify" in makefile


# ---------------------------------------------------------------------------
# F01 producer contract binding
# ---------------------------------------------------------------------------


def test_required_gate_receipt_with_true_command_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "cassette-policy",
        (),
        identity=_identity(run_dir),
        argv=["true"],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("command must start with" in problem for problem in report["blocking_problems"])


def test_required_gate_receipt_with_wrong_scope_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "vcr-precommit",
        (),
        identity=_identity(run_dir),
        argv=["python", "scripts/vcr_precommit.py", "--model", "google/gemini-3-flash-preview"],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--all-models" in problem for problem in report["blocking_problems"])


def test_pytest_selection_flags_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=[
            "python",
            "-m",
            "pytest",
            "tests/unit",
            "--junitxml=unit.junit.xml",
            "-k",
            "nexus",
        ],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("selection arguments" in problem for problem in report["blocking_problems"])


def test_run_producer_refuses_a_wrong_command_for_a_contract_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    with pytest.raises(EvidenceError, match="command must start with"):
        run_producer(run_dir, root, "unit-tests", ["true"])


def test_playback_manifest_must_be_declared_by_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(run_dir, "playback-all", (), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] != EvidenceStatus.COMPLETE.value
    assert any(
        "must declare exactly one playback manifest" in problem or "is not declared" in problem
        for problem in report["blocking_problems"]
    )


# ---------------------------------------------------------------------------
# F02 exact source identity
# ---------------------------------------------------------------------------


def _repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "a.txt", "original\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_assume_unchanged_cannot_hide_source_drift(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    _git(root, "update-index", "--assume-unchanged", "a.txt")
    _write(root / "a.txt", "modified\n")
    identity = capture_identity(root)
    assert identity.dirty is False
    assert identity.worktree_matches_commit is False


def test_skip_worktree_cannot_hide_source_drift(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    _git(root, "update-index", "--skip-worktree", "a.txt")
    _write(root / "a.txt", "modified\n")
    identity = capture_identity(root)
    assert identity.dirty is False
    assert identity.worktree_matches_commit is False


def test_missing_tracked_file_cannot_produce_clean_identity(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "a.txt").unlink()
    with pytest.raises(IdentityError):
        capture_identity(root)


def _set_worktree_match(run_dir: Path, value: bool) -> None:
    for name in ("run.json", "identity-after.json"):
        path = run_dir / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        identity = payload.get("identity", payload)
        identity["worktree_matches_commit"] = value
        _write_json(path, payload)
    for path in (run_dir / "receipts").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["identity_before"] = {
            **payload["identity_before"],
            "worktree_matches_commit": value,
        }
        payload["identity_after"] = {**payload["identity_after"], "worktree_matches_commit": value}
        _write_json(path, payload)


def test_release_requires_a_proven_worktree_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _set_worktree_match(run_dir, False)
    report = build_report(run_dir, root)
    assert report["run"]["clean_tree_proven"] is False
    assert report["release_admissible"] is False


# ---------------------------------------------------------------------------
# F03 independent execution inventory
# ---------------------------------------------------------------------------


def _collector_with_extra_unit(extra: tuple[str, ...]) -> object:
    base = _expected_collector()

    def fake_collect(root: Path, target: str) -> tuple[str, ...]:
        values = base(root, target)  # type: ignore[operator]
        if target == "tests/unit":
            return (*values, *extra)
        return values

    return fake_collect


def test_expected_inventory_is_independent_of_the_delivered_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    monkeypatch.setattr(
        aggregate,
        "collect_expected_ids",
        _collector_with_extra_unit(("tests/unit/test_absent.py::test_absent",)),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INCOMPLETE.value
    assert any("expected test" in problem for problem in report["blocking_problems"])


def test_missing_parameterized_variant_blocks_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [case for case in _required_cases() if case[1] != "test_money_rejects_nonfinite[nan]"]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INCOMPLETE.value
    assert _suite(report, "deterministic.unit")["complete"] is False


def test_disallowed_unit_skip_blocks_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        (
            classname,
            name,
            "skipped" if name == "test_nexus_classification_and_aggregation" else outcome,
        )
        for classname, name, outcome in _required_cases()
    ]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INCOMPLETE.value
    assert any("disallowed skipped" in problem for problem in report["blocking_problems"])


def test_junit_declared_count_mismatch_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "counts.xml"
    _write(
        path,
        "<testsuite tests='2' failures='0' errors='0' skipped='0'>"
        "<testcase classname='tests.unit.test_x' name='test_a'/></testsuite>",
    )
    with pytest.raises(JUnitError, match="tests count"):
        parse_junit(path)


# ---------------------------------------------------------------------------
# F04 confined evidence I/O
# ---------------------------------------------------------------------------


def test_symlinked_playback_report_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    target = tmp_path / "outside.xml"
    target.write_bytes((run_dir / "playback-0.junit.xml").read_bytes())
    (run_dir / "playback-0.junit.xml").unlink()
    (run_dir / "playback-0.junit.xml").symlink_to(target)
    _refresh_playback_manifest(run_dir)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("symlink" in problem for problem in report["blocking_problems"])


def test_hardlinked_playback_reports_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    first = run_dir / "playback-0.junit.xml"
    second = run_dir / "playback-1.junit.xml"
    second.unlink()
    os.link(first, second)
    _refresh_playback_manifest(run_dir)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("aliases" in problem for problem in report["blocking_problems"])


# ---------------------------------------------------------------------------
# F05 truthful dimensions, milestones and activation
# ---------------------------------------------------------------------------


def test_observed_evidence_kinds_never_claim_live_or_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    observed = report["summary"]["evidence_kinds_observed"]
    assert observed == ["REPLAY", "UNIT"]
    assert "LIVE" not in observed and "MOCK" not in observed


def test_durable_provenance_is_covered_and_accounting_remains_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    provenance = _capability(report, "llm.recording.provenance.durable")
    assert provenance["coverage"] != Coverage.NONE.value
    assert provenance["future_owner_issue"] is None
    row = _capability(report, "llm.recording.attempt_accounting.durable")
    assert row["coverage"] == Coverage.NONE.value
    assert row["execution"] == Execution.NOT_RUN.value
    assert row["future_owner_issue"] == 13


def test_milestone_failure_blocks_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [
        case for case in _required_cases() if case[1] != "test_nexus_classification_and_aggregation"
    ]
    _write(run_dir / "unit.junit.xml", _junit(cases))
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    states = {
        milestone["milestone"]: milestone["state"]
        for milestone in _suite(report, "deterministic.unit")["milestones"]
    }
    assert states["REGRESSION_BASELINE_ACCEPTED"] == "NOT_ACHIEVED"
    assert report["release_admissible"] is False


def test_unknown_active_suite_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    extra = SuitePolicy(
        suite_id="future.suite",
        activation=Activation.ACTIVE,
        required=True,
        owner_issue=None,
        reason="synthetic future suite",
        required_milestones=(
            Milestone.INFRASTRUCTURE_READY,
            Milestone.CAPABILITY_EVALUATED,
            Milestone.REGRESSION_BASELINE_ACCEPTED,
        ),
        producers=("unit-tests",),
    )
    monkeypatch.setattr(aggregate, "SUITE_POLICIES", (*SUITE_POLICIES, extra))
    report = build_report(run_dir, root)
    row = _suite(report, "future.suite")
    assert row["complete"] is False
    assert report["evidence_status"] == EvidenceStatus.INCOMPLETE.value
    assert report["release_admissible"] is False


# ---------------------------------------------------------------------------
# F06 run-scoped result and stale-output safety
# ---------------------------------------------------------------------------


def test_begin_clears_a_stale_convenience_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    convenience = tmp_path / "reports" / "evidence-report.json"
    summary = tmp_path / "reports" / "evidence-report.md"
    _write(convenience, "stale")
    _write(summary, "stale")
    monkeypatch.setattr(cli, "CONVENIENCE_REPORT", convenience)
    monkeypatch.setattr(cli, "CONVENIENCE_SUMMARY", summary)
    code = cli.main(["begin", "--run-dir", str(tmp_path / "run")])
    assert code == 0
    assert not convenience.exists()
    assert not summary.exists()


def test_generate_writes_an_authoritative_report_inside_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, _root = build_valid_run(tmp_path, monkeypatch)
    code = cli.main(
        [
            "generate",
            "--run-dir",
            str(run_dir),
            "--root",
            str(_root),
            "--output",
            str(tmp_path / "convenience.json"),
            "--summary",
            str(tmp_path / "convenience.md"),
        ]
    )
    assert code == 0
    authoritative = run_dir / "evidence-report.json"
    assert authoritative.is_file()
    payload = json.loads(authoritative.read_text(encoding="utf-8"))
    convenience = json.loads((tmp_path / "convenience.json").read_text(encoding="utf-8"))
    assert payload["run"]["run_id"] == RUN_ID
    assert payload["run"]["convenience_copy"] is False
    assert convenience["run"]["convenience_copy"] is True


def test_failed_run_leaves_no_authoritative_report(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    finish_run(run_dir, root)
    code = cli.main(
        [
            "generate",
            "--run-dir",
            str(run_dir),
            "--root",
            str(root),
            "--output",
            str(tmp_path / "c.json"),
        ]
    )
    assert code == 2
    assert not (run_dir / "evidence-report.json").exists()


# ---------------------------------------------------------------------------
# F07 benchmark summary consistency
# ---------------------------------------------------------------------------


def _rewrite_benchmark(run_dir: Path, mutate) -> None:
    summary = json.loads((run_dir / "benchmark-summary.json").read_text(encoding="utf-8"))
    mutate(summary)
    _write_json(run_dir / "benchmark-summary.json", summary)
    _receipt(
        run_dir,
        "benchmark-report",
        ("benchmark-summary.json",),
        identity=_identity(run_dir),
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["models"].__setitem__(1, dict(data["models"][0])),
        lambda data: data["models"][0].__setitem__("recorded", 1),
        lambda data: data["models"][0].__setitem__("orphan_files", ["x.yaml"]),
        lambda data: data["models"][0].__setitem__("orphan_manifest_entries", ["x"]),
        lambda data: data["models"][0].__setitem__("actual_cost_usd", -1),
        lambda data: data["models"][0].__setitem__("actual_cost_usd", True),
        lambda data: data["models"].append(dict(data["models"][0])),
    ],
)
def test_inconsistent_benchmark_summary_is_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate,
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _rewrite_benchmark(run_dir, mutate)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_duplicate_json_keys_are_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    (run_dir / "receipts" / "unit-tests.json").write_text(
        '{"schema_version": "producer-receipt/1", "run_id": "a", "run_id": "b"}',
        encoding="utf-8",
    )
    with pytest.raises(EvidenceError, match="duplicate JSON key"):
        build_report(run_dir, root)


# ---------------------------------------------------------------------------
# Second review batch
# ---------------------------------------------------------------------------


def test_reset_clears_convenience_and_quality_depends_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    convenience = tmp_path / "reports" / "evidence-report.json"
    summary = tmp_path / "reports" / "evidence-report.md"
    _write(convenience, "stale")
    _write(summary, "stale")
    monkeypatch.setattr(cli, "CONVENIENCE_REPORT", convenience)
    monkeypatch.setattr(cli, "CONVENIENCE_SUMMARY", summary)
    assert cli.main(["reset"]) == 0
    assert not convenience.exists() and not summary.exists()
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "quality: evidence-reset" in makefile


def test_pytest_addopts_cannot_narrow_the_expected_inventory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo / "test_a.py", "def test_a():\n    assert True\n")
    _write(repo / "test_b.py", "def test_b():\n    assert True\n")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    baseline = aggregate.collect_expected_ids(repo, ".")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k definitely_not_matching")
    narrowed = aggregate.collect_expected_ids(repo, ".")
    monkeypatch.undo()
    assert baseline == narrowed
    assert len(baseline) == 2


def test_raw_worktree_bytes_are_compared_not_filtered(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "a.txt").write_bytes(b"original\r\n")
    identity = capture_identity(root)
    assert identity.worktree_matches_commit is False


def test_newline_in_filename_is_compared_correctly(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "line\nbreak.txt", "content\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    assert capture_identity(root).worktree_matches_commit is True


def test_free_suite_failure_blocks_the_unit_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    cases = [*_required_cases(), ("tests.unit.test_other", "test_unmapped", "failure")]
    _write(run_dir / "free-suite.junit.xml", _junit(cases))
    _receipt(run_dir, "free-suite", ("free-suite.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert _suite(report, "deterministic.unit")["complete"] is False


def test_invalid_cost_does_not_crash_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _rewrite_benchmark(run_dir, lambda data: data["models"][0].__setitem__("actual_cost_usd", None))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_nested_junit_totals_are_validated(tmp_path: Path) -> None:
    path = tmp_path / "nested.xml"
    _write(
        path,
        "<testsuite tests='2' failures='0' errors='0' skipped='0'>"
        "<testsuite tests='1' failures='0' errors='0' skipped='0'>"
        "<testcase classname='tests.unit.test_x' name='test_a'/>"
        "</testsuite></testsuite>",
    )
    with pytest.raises(JUnitError, match="nested testsuite"):
        parse_junit(path)


def test_non_ascii_junit_count_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "unicode.xml"
    _write(
        path,
        "<testsuite tests='\u00b2' failures='0' errors='0' skipped='0'>"
        "<testcase classname='tests.unit.test_x' name='test_a'/></testsuite>",
    )
    with pytest.raises(JUnitError, match="ASCII integer"):
        parse_junit(path)


@pytest.mark.parametrize(
    "extra",
    [
        "--deselect=tests/unit/test_capability_evidence.py::test_registry",
        ["--deselect", "tests/unit/test_capability_evidence.py::test_registry"],
    ],
)
def test_attached_or_split_deselect_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    argv = _unit_argv(run_dir, extra=[extra] if isinstance(extra, str) else extra)
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir), argv=argv)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_cassette_root_override_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "cassette-policy",
        (),
        identity=_identity(run_dir),
        argv=[
            "python",
            "scripts/check_cassette_policy.py",
            "--cassette-root",
            str(tmp_path),
        ],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("forbidden argument" in p for p in report["blocking_problems"])


def test_benchmark_report_requires_an_output_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "benchmark-report",
        ("benchmark-summary.json",),
        identity=_identity(run_dir),
        argv=["python", "scripts/benchmark_report.py"],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--output" in p for p in report["blocking_problems"])


def test_producer_missing_required_artifact_returns_failure(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    _write(root / "scripts" / "benchmark_report.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    code = run_producer(
        run_dir,
        root,
        "benchmark-report",
        [
            sys.executable,
            "scripts/benchmark_report.py",
            f"--output={run_dir / 'benchmark-summary.json'}",
        ],
    )
    assert code == 1
    receipt = load_receipts(run_dir)["benchmark-report"]
    assert receipt.artifacts[0]["present"] is False


def test_python_executable_mismatch_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "cassette-policy",
        (),
        identity=_identity(run_dir),
        argv=["python3.99", "scripts/check_cassette_policy.py"],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_scenario_inventory_uses_the_selected_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write(
        root / "tests/llm/scenarios/only_one.yaml",
        "meta:\n  id: only_one\n",
    )
    inventory = aggregate.scenario_inventory(root)
    assert inventory.scenario_ids == ("only_one",)


def test_null_manifest_entries_do_not_crash_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["entries"] = None
    _write_json(run_dir / "playback-manifest.json", manifest)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_local_provenance_maps_parsed_response_tampering() -> None:
    local = next(
        capability
        for capability in CAPABILITIES
        if capability.capability_id == "llm.recording.provenance"
    )
    assert (
        "tests/unit/test_vcr_and_client.py::test_playback_rejects_tampered_parsed_response"
        in local.unit_tests
    )


# ---------------------------------------------------------------------------
# Third review batch
# ---------------------------------------------------------------------------


def _unit_argv(
    run_dir: Path, *, coverage: bool = True, extra: list[str] | None = None
) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        "pytest",
        "tests/unit",
        f"--junitxml={run_dir / 'unit.junit.xml'}",
    ]
    if coverage:
        argv.extend(["--cov=python_helper", "--cov-fail-under=90"])
    if extra:
        argv.extend(extra)
    return argv


def test_unit_producer_requires_the_coverage_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=_unit_argv(run_dir, coverage=False),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--cov=python_helper" in p for p in report["blocking_problems"])


@pytest.mark.parametrize("flag", ["--run-llm", "--vcr-mode=none", "--no-cov"])
def test_live_or_disabled_coverage_flags_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "free-suite",
        ("free-suite.junit.xml",),
        identity=_identity(run_dir),
        argv=[
            "python",
            "-m",
            "pytest",
            "tests",
            f"--junitxml={run_dir / 'free-suite.junit.xml'}",
            flag,
        ],
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_undeclared_producer_option_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=_unit_argv(run_dir, extra=["--random-order"]),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("undeclared option" in p for p in report["blocking_problems"])


def test_output_option_must_point_inside_the_run(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "benchmark_report.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    with pytest.raises(EvidenceError, match="must point to"):
        run_producer(
            run_dir,
            root,
            "benchmark-report",
            [sys.executable, "scripts/benchmark_report.py", "--output=/tmp/elsewhere.json"],
        )


def test_python_producer_runs_under_the_recording_interpreter(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    code = run_producer(
        run_dir, root, "cassette-policy", ["python", "scripts/check_cassette_policy.py"]
    )
    assert code == 0
    receipt = load_receipts(run_dir)["cassette-policy"]
    assert receipt.argv[0] == sys.executable


def test_foreign_python_executable_is_refused(tmp_path: Path) -> None:
    fake = tmp_path / "bin" / "python"
    fake.parent.mkdir()
    fake.symlink_to("/bin/true")
    with pytest.raises(EvidenceError, match="differs from the recording interpreter"):
        resolve_producer_argv([str(fake)], tmp_path)


def test_run_metadata_symlink_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    outside = tmp_path / "run.json"
    outside.write_bytes((run_dir / "run.json").read_bytes())
    (run_dir / "run.json").unlink()
    (run_dir / "run.json").symlink_to(outside)
    with pytest.raises(EvidenceError, match="symlink"):
        build_report(run_dir, root)


def test_hardlinked_artifact_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    outside = tmp_path / "outside-unit.xml"
    outside.write_bytes((run_dir / "unit.junit.xml").read_bytes())
    (run_dir / "unit.junit.xml").unlink()
    os.link(outside, run_dir / "unit.junit.xml")
    _receipt(run_dir, "unit-tests", ("unit.junit.xml",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("hardlinked" in p for p in report["blocking_problems"])


def test_executable_bit_mismatch_breaks_clean_tree(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "a.txt").chmod(0o755)
    assert capture_identity(root).worktree_matches_commit is False


def test_symlink_swap_breaks_clean_tree(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    (root / "a.txt").unlink()
    (root / "other.txt").write_bytes(b"original\n")
    (root / "a.txt").symlink_to("other.txt")
    assert capture_identity(root).worktree_matches_commit is False


def test_policy_required_milestones_gate_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    policies = tuple(
        replace(
            policy,
            required_milestones=(*policy.required_milestones, Milestone.RELIABILITY_EVALUATED),
        )
        if policy.suite_id == "deterministic.unit"
        else policy
        for policy in SUITE_POLICIES
    )
    monkeypatch.setattr(aggregate, "SUITE_POLICIES", policies)
    report = build_report(run_dir, root)
    assert report["release_admissible"] is False
    row = _suite(report, "deterministic.unit")
    states = {item["milestone"]: item["state"] for item in row["milestones"]}
    assert states["RELIABILITY_EVALUATED"] == "PENDING_APPROVAL"
    assert "RELIABILITY_EVALUATED" in row["required_milestones"]


def test_completed_run_cannot_be_reopened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    with pytest.raises(EvidenceError, match="already finalized"):
        begin_run(run_dir, root, run_id=RUN_ID)
    with pytest.raises(EvidenceError, match="already finalized"):
        finish_run(run_dir, root)
    with pytest.raises(EvidenceError, match="already finalized"):
        run_producer(
            run_dir, root, "cassette-policy", ["python", "scripts/check_cassette_policy.py"]
        )


def test_invalid_benchmark_rows_do_not_report_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _rewrite_benchmark(
        run_dir,
        lambda data: data["models"].__setitem__(1, dict(data["models"][0])),
    )
    report = build_report(run_dir, root)
    assert report["cost"]["valid"] is False
    assert report["cost"]["amount_usd"] is None


def test_release_checker_revalidates_the_selected_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    code = cli.main(
        [
            "generate",
            "--run-dir",
            str(run_dir),
            "--root",
            str(root),
            "--output",
            str(tmp_path / "c.json"),
            "--summary",
            str(tmp_path / "c.md"),
        ]
    )
    assert code == 0
    commit = _identity(run_dir)["commit_sha"]
    ok, _ = check_evidence_release.check(root, head_sha=commit, run_dir=run_dir)
    assert ok
    bad, message = check_evidence_release.check(root, head_sha="b" * 40, run_dir=run_dir)
    assert bad is False and "does not match HEAD" in message


def test_release_checker_rejects_an_unproven_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    commit = _identity(run_dir)["commit_sha"]
    ok, message = check_evidence_release.check(root, head_sha=commit, run_dir=run_dir)
    assert ok is False and "missing" in message


def test_ci_runs_the_evidence_release_gate() -> None:
    workflow = (ROOT / ".github/workflows/deterministic-ci.yml").read_text(encoding="utf-8")
    assert "Evidence lifecycle and release admission" in workflow
    assert "scripts/check_evidence_release.py" in workflow
    assert "env -i" in workflow
    assert (ROOT / "scripts/check_evidence_release.py").is_file()


# ---------------------------------------------------------------------------
# Fourth review batch
# ---------------------------------------------------------------------------


def test_duplicate_or_alternate_coverage_threshold_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=_unit_argv(run_dir, extra=["--cov-fail-under=10"]),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--cov-fail-under" in p for p in report["blocking_problems"])


def test_absolute_supported_python_basename_normalizes(tmp_path: Path) -> None:
    from scripts.evidence.contracts import normalize_argv

    assert normalize_argv(["/venv/bin/python3.11", "x"])[0] == "python"
    assert normalize_argv(["/venv/bin/python", "x"])[0] == "python"


def test_reset_uses_the_selected_root(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    stale = root / "reports" / "evidence-report.json"
    _write(stale, "stale")
    assert cli.main(["reset", "--root", str(root)]) == 0
    assert not stale.exists()


def test_output_cannot_overwrite_the_authoritative_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, _root = build_valid_run(tmp_path, monkeypatch)
    code = cli.main(
        [
            "generate",
            "--run-dir",
            str(run_dir),
            "--root",
            str(_root),
            "--output",
            str(run_dir / "evidence-report.json"),
            "--summary",
            str(tmp_path / "s.md"),
        ]
    )
    assert code == 2
    assert not (run_dir / "evidence-report.json").exists()


def test_cost_overflow_is_reported_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)

    def overflow(data: dict) -> None:
        data["models"][0]["actual_cost_usd"] = 1e308
        data["models"][1]["actual_cost_usd"] = 1e308

    _rewrite_benchmark(run_dir, overflow)
    report = build_report(run_dir, root)
    assert report["cost"]["valid"] is False
    assert report["cost"]["amount_usd"] is None
    assert report["release_admissible"] is False


def test_pytest_warning_text_is_not_a_test_id(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "test_warn.py",
        "import warnings\n"
        "def test_ok():\n"
        "    warnings.warn('See tests/test_warn.py::test_fake')\n"
        "    assert True\n",
    )
    ids = aggregate.collect_expected_ids(repo, ".")
    assert "test_warn.py::test_ok" in ids
    assert all("test_fake" not in item for item in ids)


def test_finish_rejects_an_active_producer_lease(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    _write(run_dir / "producer-leases" / "late.json", "{}")
    with pytest.raises(EvidenceError, match="active producers"):
        finish_run(run_dir, root)


def test_relative_output_resolves_against_the_selected_root(tmp_path: Path) -> None:
    from scripts.evidence.producers import bind_output_paths

    root = tmp_path / "root"
    run_dir = root / "reports" / "evidence" / "run"
    _write(run_dir / "benchmark-summary.json", "{}")
    bind_output_paths(
        "benchmark-report",
        [
            sys.executable,
            "scripts/benchmark_report.py",
            "--output=reports/evidence/run/benchmark-summary.json",
        ],
        run_dir,
        root,
    )


def test_playback_receives_the_selected_run_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(
        root / "scripts" / "check_cassette_policy.py",
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['EVIDENCE_RUN_DIR'], 'env.txt').write_text("
        "os.environ.get('EVIDENCE_RUN_ID', ''), encoding='utf-8')\n",
    )
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    code = run_producer(
        run_dir,
        root,
        "cassette-policy",
        [sys.executable, "scripts/check_cassette_policy.py"],
        ("env.txt",),
    )
    assert code == 0
    assert (run_dir / "env.txt").read_text(encoding="utf-8") == RUN_ID


def test_raw_bytes_are_compared_even_with_git_normalization(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / ".gitattributes", "* text eol=lf\n")
    _write(root / "a.txt", "original\n")
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "true")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    (root / "a.txt").write_bytes(b"original\r\n")
    assert capture_identity(root).worktree_matches_commit is False


# ---------------------------------------------------------------------------
# Fifth review batch
# ---------------------------------------------------------------------------


def test_single_coverage_target_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=_unit_argv(run_dir, extra=["--cov=tests"]),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--cov" in p for p in report["blocking_problems"])


def test_shell_wrapper_cannot_impersonate_a_python_producer(tmp_path: Path) -> None:
    from scripts.evidence.contracts import contract_problems, normalize_argv

    problems = contract_problems("cassette-policy", ["bash", "/tmp/python", "-c", "print('fake')"])
    assert any("command must start with" in item for item in problems)
    assert normalize_argv(["bash", "x"])[0] == "bash"


def test_duplicate_producer_lease_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    _write(run_dir / "producer-leases" / "cassette-policy.json", "{}")
    with pytest.raises(EvidenceError, match="lease already exists"):
        run_producer(
            run_dir, root, "cassette-policy", [sys.executable, "scripts/check_cassette_policy.py"]
        )


def test_receipt_without_tree_proof_blocks_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    for path in (run_dir / "receipts").glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["identity_before"] = {
            **payload["identity_before"],
            "worktree_matches_commit": False,
        }
        payload["identity_after"] = {
            **payload["identity_after"],
            "worktree_matches_commit": False,
        }
        _write_json(path, payload)
    report = build_report(run_dir, root)
    assert report["run"]["producer_tree_proven"] is False
    assert report["release_admissible"] is False


def test_same_artifact_claimed_by_two_producers_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "free-suite",
        ("free-suite.junit.xml", "benchmark-summary.json"),
        identity=_identity(run_dir),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("is owned by" in p for p in report["blocking_problems"])


# ---------------------------------------------------------------------------
# Sixth review batch
# ---------------------------------------------------------------------------


def test_foreign_absolute_playback_script_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    evil = tmp_path / "evil" / "scripts" / "verify_all_models.sh"
    evil.parent.mkdir(parents=True)
    _write(evil, "#!/bin/sh\nexit 0\n")
    evil.chmod(0o755)
    from scripts.evidence.contracts import contract_problems

    assert contract_problems("playback-all", [str(evil)]) == []
    with pytest.raises(EvidenceError, match="not the canonical script"):
        resolve_producer_argv([str(evil)], root)


def test_huge_integer_cost_does_not_crash_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _rewrite_benchmark(
        run_dir,
        lambda data: data["models"][0].__setitem__("actual_cost_usd", 10**400),
    )
    report = build_report(run_dir, root)
    assert report["cost"]["valid"] is False
    assert report["cost"]["amount_usd"] is None


def test_release_checker_rejects_malformed_report_shapes(tmp_path: Path) -> None:
    base = tmp_path / "reports" / "evidence" / "run"
    base.mkdir(parents=True)
    (base / "evidence-report.json").write_text("[]", encoding="utf-8")
    ok, message = check_evidence_release.check(tmp_path, head_sha="a" * 40)
    assert ok is False and "not an object" in message
    (base / "evidence-report.json").write_text('{"run": null}', encoding="utf-8")
    ok, message = check_evidence_release.check(tmp_path, head_sha="a" * 40)
    assert ok is False and "run section" in message


def test_collection_parser_ignores_warning_text(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root / "tests" / "test_probe.py", "def test_ok():\n    pass\n")
    stdout = (
        "tests/test_probe.py::test_ok\n"
        "  /tmp/x.py:1: UserWarning: See tests/test_probe.py::test_fake\n"
        "1 test collected in 0.01s\n"
    )
    ids = aggregate.parse_collected_ids(stdout, root)
    assert ids == ("tests/test_probe.py::test_ok",)


def test_abandoned_lease_blocks_finalization(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    _write(run_dir / "producer-leases" / "dead.json", '{"pid": 999999999}')
    with pytest.raises(EvidenceError, match="active producers"):
        finish_run(run_dir, root)


def test_bare_coverage_option_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "unit-tests",
        ("unit.junit.xml",),
        identity=_identity(run_dir),
        argv=_unit_argv(run_dir, extra=["--cov"]),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("--cov" in p for p in report["blocking_problems"])


def test_external_playback_script_in_a_receipt_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, _root = build_valid_run(tmp_path, monkeypatch)
    evil = tmp_path / "evil" / "scripts" / "verify_all_models.sh"
    evil.parent.mkdir(parents=True)
    _write(evil, "#!/bin/sh\nexit 0\n")
    evil.chmod(0o755)
    _receipt(
        run_dir,
        "playback-all",
        ("playback-manifest.json",),
        identity=_identity(run_dir),
        argv=[str(evil)],
    )
    report = build_report(run_dir, _root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("not the canonical script" in p for p in report["blocking_problems"])


def test_sequential_duplicate_producer_receipt_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    args = [sys.executable, "scripts/check_cassette_policy.py"]
    assert run_producer(run_dir, root, "cassette-policy", args) == 0
    with pytest.raises(EvidenceError, match="receipt already exists"):
        run_producer(run_dir, root, "cassette-policy", args)


def test_hardlinked_receipt_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    outside = tmp_path / "outside-receipt.json"
    receipt = run_dir / "receipts" / "unit-tests.json"
    outside.write_bytes(receipt.read_bytes())
    receipt.unlink()
    os.link(outside, receipt)
    with pytest.raises(EvidenceError, match="hardlinked"):
        build_report(run_dir, root)


def test_manifest_junit_cannot_reuse_a_receipt_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["entries"][0]["junit"] = "unit.junit.xml"
    _write_json(run_dir / "playback-manifest.json", manifest)
    _refresh_playback_manifest(run_dir)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("is owned by" in p for p in report["blocking_problems"])


def test_nested_or_symlinked_canonical_script_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "scripts").mkdir()
    nested = root / "reports" / "foreign" / "scripts" / "verify_all_models.sh"
    nested.parent.mkdir(parents=True)
    _write(nested, "#!/bin/sh\nexit 0\n")
    nested.chmod(0o755)
    from scripts.evidence.contracts import contract_problems

    assert contract_problems("playback-all", [str(nested)]) == []
    with pytest.raises(EvidenceError, match="not the canonical script"):
        resolve_producer_argv([str(nested)], root)

    canonical = root / "scripts" / "verify_all_models.sh"
    outside = tmp_path / "outside.sh"
    _write(outside, "#!/bin/sh\nexit 0\n")
    outside.chmod(0o755)
    canonical.symlink_to(outside)
    with pytest.raises(EvidenceError, match="passes through a symlink"):
        resolve_producer_argv([str(canonical)], root)


def test_lexical_path_alias_across_groups_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "cassette-policy",
        ("./playback-0.junit.xml",),
        identity=_identity(run_dir),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("is owned by" in p for p in report["blocking_problems"])


def test_receipt_cannot_claim_run_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _receipt(
        run_dir,
        "cassette-policy",
        ("run.json",),
        identity=_identity(run_dir),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("is owned by" in p for p in report["blocking_problems"])


def test_model_inventory_is_loaded_from_the_selected_root(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    _write(
        root / "tests/llm/models.py",
        'MODEL_PROFILES = {"selected/one": object()}\nBENCHMARK_MODELS = tuple(MODEL_PROFILES)\n',
    )
    assert aggregate.model_inventory(root) == ("selected/one",)


# ---------------------------------------------------------------------------
# Eighth review batch
# ---------------------------------------------------------------------------


def test_release_checker_handles_invalid_utf8(tmp_path: Path) -> None:
    base = tmp_path / "reports" / "evidence" / "run"
    base.mkdir(parents=True)
    (base / "evidence-report.json").write_bytes(b"\xff\xfe")
    ok, message = check_evidence_release.check(tmp_path, head_sha="a" * 40)
    assert ok is False and "cannot read" in message


def test_model_inventory_rejects_string_and_duplicates(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    _write(root / "tests/llm/models.py", "BENCHMARK_MODELS = 'abc'\n")
    with pytest.raises(EvidenceError, match="non-empty tuple"):
        aggregate.model_inventory(root)
    _write(
        root / "tests/llm/models.py",
        "BENCHMARK_MODELS = ('a', 'a')\n",
    )
    with pytest.raises(EvidenceError, match="duplicates"):
        aggregate.model_inventory(root)


def test_invalid_benchmark_model_id_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    _rewrite_benchmark(
        run_dir,
        lambda data: data["models"][0].__setitem__("model", []),
    )
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value


def test_rejected_playback_entry_is_not_listed_as_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    manifest = json.loads((run_dir / "playback-manifest.json").read_text(encoding="utf-8"))
    manifest["entries"][0]["sha256"] = "abc"
    _write_json(run_dir / "playback-manifest.json", manifest)
    _receipt(run_dir, "playback-all", ("playback-manifest.json",), identity=_identity(run_dir))
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert not any(artifact["sha256"] == "abc" for artifact in report["artifacts"])


def test_normalization_uses_the_last_scripts_segment() -> None:
    from scripts.evidence.contracts import normalize_argv

    assert (
        normalize_argv(["/work/scripts/checkout/scripts/verify_all_models.sh"])[0]
        == "scripts/verify_all_models.sh"
    )


def test_bare_output_option_is_rejected(tmp_path: Path) -> None:
    from scripts.evidence.producers import bind_output_paths

    root = tmp_path / "root"
    run_dir = root / "reports" / "evidence" / "run"
    _write(run_dir / "benchmark-summary.json", "{}")
    with pytest.raises(EvidenceError, match="attached value"):
        bind_output_paths(
            "benchmark-report",
            [sys.executable, "scripts/benchmark_report.py", "--output"],
            run_dir,
            root,
        )


def test_protected_artifact_path_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    with pytest.raises(EvidenceError, match="protected run state"):
        run_producer(
            run_dir,
            root,
            "cassette-policy",
            [sys.executable, "scripts/check_cassette_policy.py"],
            ("run.json",),
        )


def test_symlinked_script_ancestor_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    foreign = tmp_path / "foreign" / "scripts"
    foreign.mkdir(parents=True)
    script = foreign / "verify_all_models.sh"
    _write(script, "#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    (root / "scripts").rmdir()
    (root / "scripts").symlink_to(foreign)
    with pytest.raises(EvidenceError, match="passes through a symlink"):
        resolve_producer_argv(["./scripts/verify_all_models.sh"], root)


@pytest.mark.parametrize(
    "artifact", ["producer-leases/x.json", ".lifecycle.lock", "receipts/x.json"]
)
def test_protected_lifecycle_artifact_is_rejected(tmp_path: Path, artifact: str) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    with pytest.raises(EvidenceError, match="protected run state"):
        run_producer(
            run_dir,
            root,
            "cassette-policy",
            [sys.executable, "scripts/check_cassette_policy.py"],
            (artifact,),
        )


def test_cross_checkout_is_detected(tmp_path: Path) -> None:
    other = tmp_path / "other"
    _write(other / "scripts/evidence/aggregate.py", "")
    assert aggregate.is_cross_checkout(other) is True
    assert aggregate.is_cross_checkout(ROOT) is False


def test_untrusted_environment_is_removed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(
        root / "scripts" / "check_cassette_policy.py",
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['EVIDENCE_RUN_DIR'], 'env.txt').write_text("
        "os.environ.get('BASH_ENV', 'clean'), encoding='utf-8')\n",
    )
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("BASH_ENV", "evil.sh")
    try:
        assert (
            run_producer(
                run_dir,
                root,
                "cassette-policy",
                [sys.executable, "scripts/check_cassette_policy.py"],
                ("env.txt",),
            )
            == 0
        )
    finally:
        monkeypatch.undo()
    assert (run_dir / "env.txt").read_text(encoding="utf-8") == "clean"


def test_empty_and_duplicate_output_option_is_rejected(tmp_path: Path) -> None:
    from scripts.evidence.producers import bind_output_paths

    root = tmp_path / "root"
    run_dir = root / "reports" / "evidence" / "run"
    _write(run_dir / "benchmark-summary.json", "{}")
    with pytest.raises(EvidenceError, match="once with an attached value"):
        bind_output_paths(
            "benchmark-report",
            [
                sys.executable,
                "scripts/benchmark_report.py",
                "--output=",
                f"--output={run_dir / 'benchmark-summary.json'}",
            ],
            run_dir,
            root,
        )


def test_dot_prefixed_protected_artifact_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "scripts" / "check_cassette_policy.py", "raise SystemExit(0)\n")
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    before = (run_dir / "run.json").read_bytes()
    with pytest.raises(EvidenceError, match="protected run state"):
        run_producer(
            run_dir,
            root,
            "cassette-policy",
            [sys.executable, "scripts/check_cassette_policy.py"],
            ("./run.json",),
        )
    assert (run_dir / "run.json").read_bytes() == before


def test_bash_functions_and_pythonpath_are_removed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(
        root / "scripts" / "check_cassette_policy.py",
        "import json\n"
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['EVIDENCE_RUN_DIR'], 'env.txt').write_text("
        "json.dumps(dict(os.environ)), encoding='utf-8')\n",
    )
    run_dir = tmp_path / "run"
    begin_run(run_dir, root, run_id=RUN_ID)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("BASH_FUNC_python%%", "() { :; }")
    monkeypatch.setenv("PYTHONPATH", "/evil")
    try:
        assert (
            run_producer(
                run_dir,
                root,
                "cassette-policy",
                [sys.executable, "scripts/check_cassette_policy.py"],
                ("env.txt",),
            )
            == 0
        )
    finally:
        monkeypatch.undo()
    payload = json.loads((run_dir / "env.txt").read_text(encoding="utf-8"))
    assert "BASH_FUNC_python%%" not in payload
    assert "PYTHONPATH" not in payload
    assert payload["PYTHON"] == sys.executable


def test_verifier_and_git_environments_are_sanitized() -> None:
    from scripts.evidence import identity
    from scripts.evidence.aggregate import _clean_env

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("PYTHONPATH", "/evil")
    monkeypatch.setenv("BASH_FUNC_python%%", "() { :; }")
    monkeypatch.setenv("GIT_DIR", "/evil")
    try:
        cleaned = _clean_env()
        git_env = identity._git_env()
    finally:
        monkeypatch.undo()
    assert "PYTHONPATH" not in cleaned
    assert "BASH_FUNC_python%%" not in cleaned
    assert "GIT_DIR" not in git_env


def test_playback_script_binds_the_explicit_interpreter() -> None:
    script = (ROOT / "scripts/verify_all_models.sh").read_text(encoding="utf-8")
    assert '"${PYTHON:-python}"' in script


def test_cross_checkout_report_generation_blocks_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    monkeypatch.setattr(aggregate, "is_cross_checkout", _REAL_IS_CROSS_CHECKOUT)
    report = build_report(run_dir, root)
    assert report["run"]["cross_checkout"] is True
    assert report["release_admissible"] is False


def test_trusted_executables_are_absolute() -> None:
    assert execution.git_executable().startswith("/")
    assert execution.bash_executable().startswith("/")
    assert execution.producer_path().split(":")[1:] == ["/usr/bin", "/bin"]


def test_receipt_executed_script_must_use_trusted_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    path = run_dir / "receipts" / "playback-all.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["executed_argv"] = ["/bin/bash", "/tmp/evil.sh"]
    _write_json(path, payload)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("executed command does not match" in p for p in report["blocking_problems"])


def test_run_root_must_match_the_recorded_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(EvidenceError, match="differs from the recorded run root"):
        run_producer(
            run_dir,
            other,
            "cassette-policy",
            [sys.executable, "scripts/check_cassette_policy.py"],
        )
    with pytest.raises(EvidenceError, match="differs from the recorded run root"):
        finish_run(run_dir, other)
    with pytest.raises(EvidenceError, match="differs from the recorded run root"):
        build_report(run_dir, other)


def test_python_executed_command_must_match_the_canonical_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    path = run_dir / "receipts" / "unit-tests.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["executed_argv"] = ["/bin/true", "scripts/unit"]
    _write_json(path, payload)
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any("executed command does not match" in p for p in report["blocking_problems"])


def test_authoritative_entry_points_start_sanitized() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "EVIDENCE := env -i" in makefile
    assert "EVIDENCE_PYTHON" in makefile
    assert "PYTHONNOUSERSITE=1" in makefile
    workflow = (ROOT / ".github/workflows/deterministic-ci.yml").read_text(encoding="utf-8")
    assert "scripts/check_evidence_release.py" in workflow
    assert "env -i" in workflow
    assert "env -i" in workflow


def test_env_launcher_blocks_python_startup_injection(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    marker = tmp_path / "marker"
    _write(
        hook / "sitecustomize.py",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n",
    )
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("PYTHONPATH", str(hook))
    try:
        hostile = [sys.executable, "-c", "pass"]
        subprocess.run(hostile, check=True, env={**os.environ, "PYTHONPATH": str(hook)})
        assert marker.exists(), "positive control failed: sitecustomize was not loaded"
        marker.unlink()
        subprocess.run(
            [
                "env",
                "-i",
                f"PATH={execution.producer_path()}",
                "PYTHONNOUSERSITE=1",
                sys.executable,
                "-c",
                "pass",
            ],
            check=True,
        )
        assert not marker.exists(), "sanitized launcher still loaded a startup hook"
    finally:
        monkeypatch.undo()


def test_git_replacement_objects_cannot_forge_exact_revision(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _write(root / "a.txt", "A\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "A")
    commit_a = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()
    _write(root / "a.txt", "B\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "B")
    commit_b = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()
    _git(root, "replace", commit_a, commit_b)
    _git(root, "checkout", "--detach", commit_a)
    _git(root, "reset", "--hard")
    identity = capture_identity(root)
    assert identity.commit_sha == commit_a
    assert identity.worktree_matches_commit is False


def test_filesystem_identity_ignores_coverage_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    _write(root / "a.txt", "a\n")
    before = capture_identity(root)
    _write(root / ".coverage", "data")
    _write(root / ".coverage.fedora.pid.abc", "data")
    _write(root / "coverage.xml", "<coverage/>")
    after = capture_identity(root)
    assert before.source_digest == after.source_digest
    assert before.source_file_count == after.source_file_count


# ---------------------------------------------------------------------------
# Mutation campaign artifact binding (issue #15)
# ---------------------------------------------------------------------------


def _unit_run_with_campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    run_dir, root = build_valid_run(tmp_path, monkeypatch)
    return run_dir, root


def test_missing_mutation_campaign_artifact_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = _unit_run_with_campaign(tmp_path, monkeypatch)
    (run_dir / "mutation-campaign.json").unlink()
    # The receipt already hashed the file; simulate a fresh receipt build with
    # the artifact absent by rebuilding the receipt rows.
    report = build_report(run_dir, root)
    assert report["evidence_status"] in {
        EvidenceStatus.INVALID.value,
        EvidenceStatus.INCOMPLETE.value,
    }


def test_tampered_mutation_campaign_artifact_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = _unit_run_with_campaign(tmp_path, monkeypatch)
    payload = json.loads((run_dir / "mutation-campaign.json").read_text(encoding="utf-8"))
    payload["mutants"][0]["mutant_result"]["outcome"] = "SURVIVED"
    (run_dir / "mutation-campaign.json").write_text(json.dumps(payload), encoding="utf-8")
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any(
        "mutation campaign artifact rejected" in problem for problem in report["blocking_problems"]
    )


def test_foreign_revision_mutation_campaign_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = _unit_run_with_campaign(tmp_path, monkeypatch)
    payload = json.loads((run_dir / "mutation-campaign.json").read_text(encoding="utf-8"))
    payload["baseline"]["commit_sha"] = "1" * 40
    (run_dir / "mutation-campaign.json").write_text(json.dumps(payload), encoding="utf-8")
    report = build_report(run_dir, root)
    assert report["evidence_status"] == EvidenceStatus.INVALID.value
    assert any(
        "does not match the run revision" in problem for problem in report["blocking_problems"]
    )


def test_mutation_campaign_verdict_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir, root = _unit_run_with_campaign(tmp_path, monkeypatch)
    report = build_report(run_dir, root)
    assert report["mutation_campaign"] is not None
    assert report["mutation_campaign"]["verdict"] == "COMPLETE"
