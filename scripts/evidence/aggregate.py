"""Aggregate producer evidence into a capability-level report.

The aggregator derives completeness from canonical expectations, reconciles
contradictory producers, and refuses to promote replay, mock or unit evidence to a
live or end-to-end claim. Every dimension is computed independently.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tests.llm.models import BENCHMARK_MODELS

from . import SCHEMA_VERSION
from .dimensions import (
    NON_CONFIRMED_COVERAGE,
    NON_CONFIRMED_EXECUTION,
    Activation,
    Applicability,
    Compatibility,
    Coverage,
    EvidenceKind,
    EvidenceStatus,
    Execution,
    Milestone,
    MilestoneState,
    Provenance,
)
from .identity import SourceIdentity, capture_identity, same_source
from .junitxml import ERROR, FAILED, SKIPPED, JUnitError, JUnitReport, parse_junit, select_test
from .producers import (
    EvidenceError,
    ProducerReceipt,
    load_identity_after,
    load_receipts,
    load_run_context,
    verify_receipt_artifacts,
)
from .registry import CAPABILITIES, DECISION_REPLAY_SUITE, Capability
from .suite_policy import SUITE_POLICIES, SuitePolicy, suite_policy

REQUIRED_PRODUCERS = ("unit-tests", "free-suite", "cassette-policy", "vcr-precommit")
REPLAY_PRODUCERS = ("benchmark-report", "playback-all")
PLAYBACK_MANIFEST = "playback-manifest.json"
PLAYBACK_MANIFEST_VERSION = "playback-manifest/1"

CLAIM_BOUNDARIES = (
    "Historical decision-protocol replay is not current live model quality evaluation.",
    "Replay is not document extraction, agent behaviour, tool-use or prompt-injection safety.",
    "A unit test is not an end-to-end agent evaluation and a mock is not a model call.",
    "The in-repo Python oracle shares engine sources and is not an independent tax oracle.",
    "Reported cost covers accepted cassettes only, not every billed transport attempt.",
    "External agent platforms remain unverified; API-harness replay does not certify them.",
    "Evidence binds artifacts to a revision by hash; it is not a signed build attestation.",
)


@dataclass(frozen=True, slots=True)
class ScenarioInventory:
    scenario_ids: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.scenario_ids)


def scenario_inventory(root: Path) -> ScenarioInventory:
    directory = root / "tests/llm/scenarios"
    ids: list[str] = []
    for path in sorted(directory.glob("*.yaml")):
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        scenario_id = str(((payload or {}).get("meta") or {}).get("id", ""))
        if not scenario_id:
            raise EvidenceError(f"{path}: missing meta.id")
        if scenario_id != path.stem:
            raise EvidenceError(f"{path}: meta.id must equal the filename stem")
        if scenario_id in ids:
            raise EvidenceError(f"duplicate scenario id {scenario_id!r}")
        ids.append(scenario_id)
    if not ids:
        raise EvidenceError("canonical scenario inventory is empty")
    return ScenarioInventory(tuple(ids))


def expected_playback_id(scenario_id: str) -> str:
    return f"tests/llm/test_scenarios.py::test_ipbox_scenario[{scenario_id}]"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise EvidenceError(f"{path} must contain a JSON object")
    return payload


class PlaybackEvidence:
    """Validated per-model playback reports derived from the playback manifest."""

    def __init__(self) -> None:
        self.reports: dict[str, JUnitReport] = {}
        self.problems: list[str] = []
        self.cassette_root: str | None = None
        self.cassette_set_digest: str | None = None

    @property
    def present(self) -> bool:
        return bool(self.reports)


def cassette_set_digest(cassette_root: Path) -> str | None:
    """Recompute the cassette bytes digest so a swapped tree cannot verify."""
    if not cassette_root.is_dir():
        return None
    digest = hashlib.sha256()
    count = 0
    for path in sorted(cassette_root.glob("*/*.yaml")):
        relative = path.relative_to(cassette_root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256(path).encode("ascii"))
        digest.update(b"\n")
        count += 1
    return digest.hexdigest() if count else None


def load_playback(run_dir: Path, run_id: str, inventory: ScenarioInventory) -> PlaybackEvidence:
    evidence = PlaybackEvidence()
    manifest_path = run_dir / PLAYBACK_MANIFEST
    if not manifest_path.is_file():
        evidence.problems.append("playback manifest is missing")
        return evidence
    payload = _read_json(manifest_path)
    if payload.get("schema_version") != PLAYBACK_MANIFEST_VERSION:
        evidence.problems.append("playback manifest has an unsupported schema")
        return evidence
    if payload.get("run_id") != run_id:
        evidence.problems.append("playback manifest belongs to a different run")
        return evidence
    cassette_root = payload.get("cassette_root")
    cassette_digest = payload.get("cassette_set_digest")
    if not isinstance(cassette_root, str) or not cassette_root.strip():
        evidence.problems.append("playback manifest does not identify the cassette tree")
    else:
        evidence.cassette_root = cassette_root
    if (
        not isinstance(cassette_digest, str)
        or len(cassette_digest) != 64
        or any(character not in "0123456789abcdef" for character in cassette_digest)
    ):
        evidence.problems.append("playback manifest does not fingerprint the cassette set")
    else:
        evidence.cassette_set_digest = cassette_digest
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        evidence.problems.append("playback manifest has no entries")
        return evidence
    expected_ids = {expected_playback_id(scenario_id) for scenario_id in inventory.scenario_ids}
    seen_models: set[str] = set()
    seen_files: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            evidence.problems.append("playback manifest entry is not an object")
            continue
        model = entry.get("model")
        junit_name = entry.get("junit")
        if not isinstance(model, str) or model not in BENCHMARK_MODELS:
            evidence.problems.append(f"playback manifest has unknown model {model!r}")
            continue
        if model in seen_models:
            evidence.problems.append(f"playback manifest duplicates model {model!r}")
            continue
        seen_models.add(model)
        if not isinstance(junit_name, str) or Path(junit_name).name != junit_name:
            evidence.problems.append(f"playback manifest has unsafe junit path for {model!r}")
            continue
        if junit_name in seen_files:
            evidence.problems.append(f"playback manifest reuses result {junit_name!r}")
            continue
        seen_files.add(junit_name)
        path = run_dir / junit_name
        expected_digest = entry.get("sha256")
        expected_bytes = entry.get("bytes")
        if not isinstance(expected_digest, str) or len(expected_digest) != 64:
            evidence.problems.append(f"playback {model}: manifest has no JUnit digest")
            continue
        if type(expected_bytes) is not int or expected_bytes < 1:
            evidence.problems.append(f"playback {model}: manifest has no JUnit size")
            continue
        if not path.is_file():
            evidence.problems.append(f"playback {model}: JUnit file is missing")
            continue
        if _sha256(path) != expected_digest or path.stat().st_size != expected_bytes:
            evidence.problems.append(f"playback {model}: JUnit digest does not match the receipt")
            continue
        try:
            report = parse_junit(path)
        except JUnitError as exc:
            evidence.problems.append(f"playback {model}: {exc}")
            continue
        observed = set(report.by_id)
        if observed != expected_ids:
            missing = sorted(expected_ids - observed)
            extra = sorted(observed - expected_ids)
            evidence.problems.append(
                f"playback {model}: matrix mismatch missing={len(missing)} extra={len(extra)}"
            )
        evidence.reports[model] = report
    missing_models = sorted(set(BENCHMARK_MODELS) - seen_models)
    if missing_models:
        evidence.problems.append(f"playback manifest is missing models: {missing_models}")
    return evidence


@dataclass(frozen=True, slots=True)
class MatrixVerdict:
    complete: bool
    missing_models: tuple[str, ...]
    missing_tests: tuple[str, ...]
    failed_tests: tuple[str, ...]
    skipped_tests: tuple[str, ...]
    collection_errors: tuple[str, ...]
    problems: tuple[str, ...]

    @property
    def blocked(self) -> bool:
        return bool(self.collection_errors)


def evaluate_matrix(
    playback: PlaybackEvidence,
    inventory: ScenarioInventory,
) -> MatrixVerdict:
    expected_ids = {expected_playback_id(scenario_id) for scenario_id in inventory.scenario_ids}
    missing_models: list[str] = []
    missing_tests: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    collection: list[str] = []
    problems: list[str] = list(playback.problems)
    for model in BENCHMARK_MODELS:
        report = playback.reports.get(model)
        if report is None:
            missing_models.append(model)
            continue
        collection.extend(f"{model}: collection error {name}" for name in report.collection_errors)
        observed = set(report.by_id)
        for test_id in sorted(expected_ids - observed):
            missing_tests.append(f"{model}: {test_id}")
        for test_id, outcome in report.by_id.items():
            if outcome.outcome in {FAILED, ERROR}:
                failed.append(f"{model}: {test_id}")
            elif outcome.outcome == SKIPPED:
                skipped.append(f"{model}: {test_id}")
    problems.extend(f"missing playback test: {test_id}" for test_id in missing_tests)
    problems.extend(f"failed playback test: {test_id}" for test_id in failed)
    problems.extend(f"skipped playback test: {test_id}" for test_id in skipped)
    complete = not (missing_models or missing_tests or failed or skipped or collection)
    return MatrixVerdict(
        complete=complete,
        missing_models=tuple(missing_models),
        missing_tests=tuple(missing_tests),
        failed_tests=tuple(failed),
        skipped_tests=tuple(skipped),
        collection_errors=tuple(collection),
        problems=tuple(problems),
    )


def _capability_row(
    capability: Capability,
    *,
    unit: JUnitReport,
    matrix: MatrixVerdict,
    policy: SuitePolicy,
    compatibility: Compatibility,
    receipt_problems: list[str],
) -> dict[str, Any]:
    missing: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    observed: list[dict[str, str]] = []
    for required_id in capability.unit_tests:
        resolved, outcome = select_test(unit, required_id)
        if outcome is None:
            missing.append(resolved)
            continue
        observed.append({"test_id": resolved, "outcome": outcome.outcome})
        if outcome.outcome in {FAILED, ERROR}:
            failed.append(resolved)
        elif outcome.outcome == SKIPPED:
            skipped.append(resolved)

    matrix_required = capability.requires_full_matrix
    matrix_ok = (not matrix_required) or matrix.complete
    matrix_blocked = matrix_required and matrix.blocked

    if capability.not_implemented:
        coverage = Coverage.NONE
        execution = Execution.NOT_RUN
        provenance = Provenance.UNKNOWN
        reason = (
            f"not implemented in #19; evidence producer owned by issue "
            f"#{capability.future_owner_issue}"
        )
    else:
        any_evidence = bool(observed) or (matrix_required and matrix.complete)
        if failed or (matrix_required and matrix.failed_tests):
            execution = Execution.FAIL
            coverage = Coverage.PARTIAL
        elif matrix_blocked:
            execution = Execution.BLOCKED
            coverage = Coverage.PARTIAL
        elif skipped or (matrix_required and matrix.skipped_tests):
            execution = Execution.SKIPPED
            coverage = Coverage.PARTIAL
        elif missing or (matrix_required and not matrix_ok):
            execution = Execution.NOT_RUN
            coverage = Coverage.PARTIAL if any_evidence else Coverage.NONE
        else:
            execution = Execution.PASS
            coverage = Coverage.DIRECT
        if receipt_problems:
            provenance = Provenance.INVALID
        elif matrix_required and not matrix.complete and not observed:
            provenance = Provenance.UNKNOWN
        elif any_evidence:
            provenance = Provenance.VERIFIED
        else:
            provenance = Provenance.UNKNOWN
        reason = None
        if execution is not Execution.PASS:
            reason = _execution_reason(execution, coverage, missing, matrix)

    if reason is None and (
        coverage in NON_CONFIRMED_COVERAGE
        or execution in NON_CONFIRMED_EXECUTION
        or policy.activation is not Activation.ACTIVE
    ):
        reason = "capability is not an active, directly executed gate in this report"

    return {
        "capability_id": capability.capability_id,
        "title": capability.title,
        "invariant": capability.invariant,
        "suite_id": capability.suite_id,
        "applicability": capability.applicability.value,
        "applicability_reason": capability.applicability_reason,
        "coverage": coverage.value,
        "execution": execution.value,
        "evidence_kinds": [kind.value for kind in capability.evidence_kinds],
        "provenance": provenance.value,
        "activation": policy.activation.value,
        "compatibility": compatibility.value,
        "required_unit_tests": list(capability.unit_tests),
        "requires_full_matrix": capability.requires_full_matrix,
        "observed_evidence": observed,
        "missing_evidence": missing,
        "failed_evidence": failed,
        "skipped_evidence": skipped,
        "reason": reason,
        "limitations": list(capability.limitations),
        "future_owner_issue": capability.future_owner_issue,
        "not_implemented": capability.not_implemented,
    }


def _execution_reason(
    execution: Execution,
    coverage: Coverage,
    missing: list[str],
    matrix: MatrixVerdict,
) -> str:
    if execution is Execution.FAIL:
        return "at least one required producer test failed"
    if execution is Execution.BLOCKED:
        return "required evidence is blocked by a collection or infrastructure error"
    if execution is Execution.SKIPPED:
        return "at least one required test was skipped"
    if execution is Execution.NOT_RUN:
        if missing:
            return f"required tests did not execute: {len(missing)} missing"
        return "required evidence is not present in this run"
    if coverage is Coverage.NONE:
        return "no required evidence exists"
    return "coverage is not direct"


def _milestones(
    policy: SuitePolicy,
    *,
    capabilities: list[dict[str, Any]],
    matrix: MatrixVerdict,
    receipts_ok: bool,
    provenance_ok: bool,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    suite_capabilities = [row for row in capabilities if row["suite_id"] == policy.suite_id]
    for milestone in Milestone:
        if policy.activation is not Activation.ACTIVE:
            state = (
                MilestoneState.PENDING_APPROVAL
                if policy.activation is Activation.PENDING_APPROVAL
                else MilestoneState.NOT_APPLICABLE
            )
            reason = policy.reason
        elif milestone is Milestone.RELIABILITY_EVALUATED:
            state = MilestoneState.PENDING_APPROVAL
            reason = (
                f"reliability evaluation is owned by issue #{policy.reliability_owner_issue or 18}"
            )
        elif milestone is Milestone.INFRASTRUCTURE_READY:
            state = MilestoneState.ACHIEVED if receipts_ok else MilestoneState.NOT_ACHIEVED
            reason = None if receipts_ok else "producer artifacts are missing or invalid"
        elif milestone is Milestone.CAPABILITY_EVALUATED:
            evaluated = bool(suite_capabilities) and all(
                row["execution"] == Execution.PASS.value
                for row in suite_capabilities
                if not row["not_implemented"]
            )
            state = MilestoneState.ACHIEVED if evaluated else MilestoneState.NOT_ACHIEVED
            reason = None if evaluated else "not every declared capability was directly evaluated"
        elif milestone is Milestone.REGRESSION_BASELINE_ACCEPTED:
            accepted = matrix.complete and provenance_ok
            state = MilestoneState.ACHIEVED if accepted else MilestoneState.NOT_ACHIEVED
            reason = (
                None if accepted else "complete matrix with verified provenance was not accepted"
            )
        else:
            state = MilestoneState.NOT_ACHIEVED
            reason = "milestone is not part of this baseline"
        rows.append(
            {
                "milestone": milestone.value,
                "state": state.value,
                "reason": reason,
                "owner_issue": policy.owner_issue,
            }
        )
    return rows


def _compatibility(
    run_identity: SourceIdentity,
    current: SourceIdentity,
) -> Compatibility:
    if run_identity.source != current.source:
        return Compatibility.INCOMPATIBLE
    if run_identity.source == "git" and (
        run_identity.commit_sha != current.commit_sha or run_identity.tree_sha != current.tree_sha
    ):
        return Compatibility.STALE
    if run_identity.source_digest == current.source_digest:
        return Compatibility.CURRENT
    return Compatibility.STALE


def _suite_completeness(
    policy: SuitePolicy,
    *,
    matrix: MatrixVerdict,
    playback: PlaybackEvidence,
    unit: JUnitReport,
    inventory: ScenarioInventory,
) -> dict[str, Any]:
    if policy.activation is not Activation.ACTIVE:
        # An inactive suite is never evaluated here; reporting unit-test counts would
        # present it as if it had been run and completed.
        return {
            "suite_id": policy.suite_id,
            "activation": policy.activation.value,
            "required": policy.required,
            "expected_models": 0,
            "expected_scenarios_per_model": 0,
            "expected_executions": 0,
            "observed_executions": 0,
            "missing_models": [],
            "missing_tests": 0,
            "failed_tests": 0,
            "skipped_tests": 0,
            "collection_errors": [],
            "complete": False,
            "reason": policy.reason,
        }
    if policy.suite_id == DECISION_REPLAY_SUITE:
        expected = len(BENCHMARK_MODELS) * inventory.count
        observed = sum(report.total for report in playback.reports.values())
        return {
            "suite_id": policy.suite_id,
            "activation": policy.activation.value,
            "required": policy.required,
            "expected_models": len(BENCHMARK_MODELS),
            "expected_scenarios_per_model": inventory.count,
            "expected_executions": expected,
            "observed_executions": observed,
            "missing_models": list(matrix.missing_models),
            "missing_tests": len(matrix.missing_tests),
            "failed_tests": len(matrix.failed_tests),
            "skipped_tests": len(matrix.skipped_tests),
            "collection_errors": list(matrix.collection_errors),
            "complete": matrix.complete,
            "reason": policy.reason,
        }
    return {
        "suite_id": policy.suite_id,
        "activation": policy.activation.value,
        "required": policy.required,
        "expected_models": 0,
        "expected_scenarios_per_model": 0,
        "expected_executions": unit.total,
        "observed_executions": unit.total,
        "missing_models": [],
        "missing_tests": 0,
        "failed_tests": unit.failed,
        "skipped_tests": unit.skipped,
        "collection_errors": list(unit.collection_errors),
        "complete": unit.failed == 0 and not unit.collection_errors,
        "reason": policy.reason,
    }


def build_report(run_dir: Path, root: Path) -> dict[str, Any]:
    """Build and validate the evidence report for one isolated run directory."""
    resolved_run = run_dir.resolve()
    context = load_run_context(resolved_run)
    run_identity = context.identity
    identity_after = load_identity_after(resolved_run)
    source_stable = same_source(run_identity, identity_after)
    inventory = scenario_inventory(root)
    receipts = load_receipts(resolved_run)

    problems: list[str] = []
    for receipt in receipts.values():
        problems.extend(
            verify_receipt_artifacts(resolved_run, receipt, context.run_id, run_identity)
        )
    missing_producers = [
        name for name in (*REQUIRED_PRODUCERS, *REPLAY_PRODUCERS) if name not in receipts
    ]
    problems.extend(f"missing producer receipt: {name}" for name in missing_producers)

    unit_report = _parse_declared_junit(resolved_run, receipts, "unit-tests", problems)
    free_report = _parse_declared_junit(resolved_run, receipts, "free-suite", problems)
    if _require_no_hidden_failures("unit-tests", unit_report, problems):
        problems.append("unit-tests: no test passed in this run")
    if _require_no_hidden_failures("free-suite", free_report, problems):
        problems.append("free-suite: no test passed in this run")
    benchmark = _parse_benchmark_summary(resolved_run, receipts, problems, inventory)
    playback = load_playback(resolved_run, context.run_id, inventory)
    matrix = evaluate_matrix(playback, inventory)
    problems.extend(matrix.problems)
    if playback.cassette_root is not None and playback.cassette_root != benchmark.get(
        "cassette_root"
    ):
        problems.append("playback and benchmark report disagree about the cassette tree")
    if playback.cassette_root is not None:
        actual_digest = cassette_set_digest(Path(playback.cassette_root))
        if actual_digest is None:
            problems.append("cassette tree is missing at the recorded location")
        elif actual_digest != playback.cassette_set_digest:
            problems.append("cassette set digest does not match the recorded tree")
    _contradiction_checks(receipts, problems)
    if not source_stable:
        problems.append("source content changed during the run; clean execution is unproven")

    current_identity = capture_identity(root)
    compatibility = _compatibility(run_identity, current_identity)
    receipts_ok = not missing_producers and not problems
    provenance_ok = receipts_ok and source_stable

    capabilities = [
        _capability_row(
            capability,
            unit=unit_report,
            matrix=matrix,
            policy=suite_policy(capability.suite_id),
            compatibility=compatibility,
            receipt_problems=problems,
        )
        for capability in CAPABILITIES
    ]

    if not source_stable:
        for row in capabilities:
            row["provenance"] = Provenance.INVALID.value
            row["compatibility"] = Compatibility.STALE.value
            row["reason"] = row["reason"] or "source changed during the run"
    if problems and source_stable:
        for row in capabilities:
            if row["provenance"] == Provenance.VERIFIED.value:
                row["provenance"] = Provenance.INVALID.value

    suites = [
        _suite_completeness(
            policy,
            matrix=matrix,
            playback=playback,
            unit=unit_report,
            inventory=inventory,
        )
        for policy in SUITE_POLICIES
    ]
    milestone_rows = {
        policy.suite_id: _milestones(
            policy,
            capabilities=capabilities,
            matrix=matrix,
            receipts_ok=receipts_ok,
            provenance_ok=provenance_ok,
        )
        for policy in SUITE_POLICIES
    }

    status = _status(capabilities, problems, matrix, source_stable, compatibility)
    clean_tree_proven = run_identity.dirty is False and current_identity.dirty is False
    playback_root = playback.cassette_root
    external_cassette_tree = playback_root is None or (
        Path(playback_root).resolve() != (root / "tests/llm/vcr/cassettes").resolve()
    )
    release_admissible = (
        status is EvidenceStatus.COMPLETE
        and compatibility is Compatibility.CURRENT
        and clean_tree_proven
        and not external_cassette_tree
        and all(
            row["provenance"] == Provenance.VERIFIED.value
            for row in capabilities
            if not row["not_implemented"]
        )
    )

    cost_rows = benchmark.get("models", [])
    accepted_cost = round(
        sum(
            float(row.get("actual_cost_usd", 0.0))
            for row in cost_rows
            if row.get("complete_and_valid")
        ),
        6,
    )
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_kind": "capability_evidence_report",
        "evidence_status": status.value,
        "release_admissible": release_admissible,
        "run": {
            "run_id": context.run_id,
            "started_at": context.started_at,
            "finished_at": identity_after.captured_at,
            "execution_mode": _execution_mode(receipts).value,
            "python": _python_identity(),
            "identity": run_identity.to_dict(),
            "identity_after": identity_after.to_dict(),
            "source_stable_during_run": source_stable,
            "clean_tree_proven": clean_tree_proven,
            "external_cassette_tree": external_cassette_tree,
            "evaluated_against_current_tree": compatibility.value,
        },
        "matrix": {
            "cassette_root": playback.cassette_root,
            "cassette_set_digest": playback.cassette_set_digest,
            "expected_models": list(BENCHMARK_MODELS),
            "expected_scenarios": inventory.count,
            "expected_executions": len(BENCHMARK_MODELS) * inventory.count,
            "observed_executions": sum(report.total for report in playback.reports.values()),
            "missing_models": list(matrix.missing_models),
            "missing_tests": list(matrix.missing_tests),
            "failed_tests": list(matrix.failed_tests),
            "skipped_tests": list(matrix.skipped_tests),
            "collection_errors": list(matrix.collection_errors),
            "complete": matrix.complete,
        },
        "capabilities": capabilities,
        "suites": [
            {
                **row,
                "milestones": milestone_rows[row["suite_id"]],
            }
            for row in suites
        ],
        "cost": {
            "scope": "accepted_cassettes_only",
            "amount_usd": accepted_cost,
            "excludes": [
                "rejected or billed transport attempts",
                "retries and failed HTTP responses",
                "future paid live campaigns",
            ],
            "ledger_owner_issue": 13,
        },
        "claim_boundaries": list(CLAIM_BOUNDARIES),
        "unresolved_gates": _unresolved_gates(capabilities, matrix, problems, source_stable),
        "blocking_problems": problems,
        "artifacts": _artifact_rows(resolved_run, receipts),
        "summary": _summary(capabilities),
    }
    validate_report(report)
    return report


def _require_no_hidden_failures(
    name: str,
    report: JUnitReport,
    problems: list[str],
) -> bool:
    """Block on any failure the capability mapping might not cover.

    Returns True when no test passed at all, which is never a passing suite.
    """
    if report.failed:
        problems.append(f"{name}: {report.failed} failing or erroring test(s)")
    return report.passed == 0


def _parse_declared_junit(
    run_dir: Path,
    receipts: dict[str, ProducerReceipt],
    name: str,
    problems: list[str],
) -> JUnitReport:
    receipt = receipts.get(name)
    if receipt is None:
        raise EvidenceError(f"missing producer receipt: {name}")
    junit_artifacts = [a for a in receipt.artifacts if str(a.get("path", "")).endswith(".xml")]
    if not junit_artifacts:
        raise EvidenceError(f"{name}: receipt declares no JUnit artifact")
    path = run_dir / str(junit_artifacts[0]["path"])
    try:
        report = parse_junit(path)
    except JUnitError as exc:
        raise EvidenceError(f"{name}: {exc}") from exc
    if report.collection_errors:
        problems.append(f"{name}: collection errors {list(report.collection_errors)}")
    return report


def _parse_benchmark_summary(
    run_dir: Path,
    receipts: dict[str, ProducerReceipt],
    problems: list[str],
    inventory: ScenarioInventory,
) -> dict[str, Any]:
    receipt = receipts.get("benchmark-report")
    if receipt is None:
        raise EvidenceError("missing producer receipt: benchmark-report")
    artifacts = [a for a in receipt.artifacts if str(a.get("path", "")).endswith(".json")]
    if not artifacts:
        raise EvidenceError("benchmark-report: receipt declares no JSON artifact")
    payload = _read_json(run_dir / str(artifacts[0]["path"]))
    if payload.get("scenario_count") != inventory.count:
        problems.append("benchmark summary scenario_count disagrees with the canonical inventory")
    rows = payload.get("models")
    if not isinstance(rows, list):
        raise EvidenceError("benchmark summary models must be a list")
    models = {row.get("model") for row in rows if isinstance(row, dict)}
    if models != set(BENCHMARK_MODELS):
        problems.append("benchmark summary model set disagrees with BENCHMARK_MODELS")
    for row in rows:
        if not isinstance(row, dict):
            problems.append("benchmark summary row is not an object")
            continue
        if row.get("complete_and_valid") is not True:
            problems.append(f"benchmark summary marks {row.get('model')!r} incomplete")
        if row.get("missing"):
            problems.append(f"benchmark summary reports missing cassettes for {row.get('model')!r}")
        if row.get("integrity_errors"):
            problems.append(f"benchmark summary reports integrity errors for {row.get('model')!r}")
    if payload.get("all_complete_and_valid") is not True:
        problems.append("benchmark summary is not complete and valid")
    return payload


def _contradiction_checks(receipts: dict[str, ProducerReceipt], problems: list[str]) -> None:
    for name in ("unit-tests", "free-suite"):
        receipt = receipts.get(name)
        if receipt is None:
            continue
        junit_artifacts = [a for a in receipt.artifacts if str(a.get("path", "")).endswith(".xml")]
        if not junit_artifacts:
            continue
        if receipt.exit_code != 0:
            # A nonzero exit is authoritative even when the report looks green.
            problems.append(f"{name}: producer exited {receipt.exit_code} (non-passing)")
    for name in REQUIRED_PRODUCERS:
        receipt = receipts.get(name)
        if receipt is not None and receipt.exit_code != 0:
            problems.append(f"{name}: producer exited {receipt.exit_code} (non-passing)")
    for name in REPLAY_PRODUCERS:
        receipt = receipts.get(name)
        if receipt is not None and receipt.exit_code != 0:
            problems.append(f"{name}: producer exited {receipt.exit_code} (non-passing)")


def _python_identity() -> dict[str, str]:
    import platform

    return {
        "implementation": platform.python_implementation(),
        "version": platform.python_version(),
    }


def _execution_mode(receipts: dict[str, ProducerReceipt]) -> Any:
    from .dimensions import ExecutionMode

    names = set(receipts)
    if {"unit-tests", "playback-all"} <= names:
        return ExecutionMode.MIXED_OFFLINE
    if "playback-all" in names:
        return ExecutionMode.OFFLINE_REPLAY
    if "unit-tests" in names:
        return ExecutionMode.LOCAL_UNIT
    return ExecutionMode.UNKNOWN


def _status(
    capabilities: list[dict[str, Any]],
    problems: list[str],
    matrix: MatrixVerdict,
    source_stable: bool,
    compatibility: Compatibility,
) -> EvidenceStatus:
    if problems or not source_stable:
        failing = ("non-passing", "failing", "failed")
        if any(marker in problem for problem in problems for marker in failing):
            return EvidenceStatus.FAIL
        if matrix.failed_tests:
            return EvidenceStatus.FAIL
        return EvidenceStatus.INVALID
    if any(row["provenance"] == Provenance.INVALID.value for row in capabilities):
        return EvidenceStatus.INVALID
    if matrix.failed_tests:
        return EvidenceStatus.FAIL
    if not matrix.complete:
        return EvidenceStatus.BLOCKED
    if any(
        row["execution"] in {Execution.FAIL.value, Execution.BLOCKED.value}
        for row in capabilities
        if not row["not_implemented"]
    ):
        return EvidenceStatus.FAIL
    if any(
        row["execution"] != Execution.PASS.value
        for row in capabilities
        if not row["not_implemented"]
    ):
        return EvidenceStatus.INCOMPLETE
    if compatibility is not Compatibility.CURRENT:
        return EvidenceStatus.INCOMPLETE
    return EvidenceStatus.COMPLETE


def _unresolved_gates(
    capabilities: list[dict[str, Any]],
    matrix: MatrixVerdict,
    problems: list[str],
    source_stable: bool,
) -> list[str]:
    gates: list[str] = []
    if not source_stable:
        gates.append("source content changed during the run")
    gates.extend(problems)
    if not matrix.complete:
        gates.append("required decision-replay matrix is incomplete")
    for policy in SUITE_POLICIES:
        if policy.activation is not Activation.ACTIVE:
            gates.append(
                f"suite {policy.suite_id} is {policy.activation.value} "
                f"(owner issue #{policy.owner_issue})"
            )
    for row in capabilities:
        if row["not_implemented"]:
            gates.append(
                f"capability {row['capability_id']} is not implemented (owner issue "
                f"#{row['future_owner_issue']})"
            )
    return gates


def _artifact_rows(run_dir: Path, receipts: dict[str, ProducerReceipt]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for receipt in receipts.values():
        for artifact in receipt.artifacts:
            relative = artifact.get("path")
            if (
                not isinstance(relative, str)
                or relative in seen
                or artifact.get("present") is not True
            ):
                continue
            path = run_dir / relative
            if not path.is_file():
                continue
            seen.add(relative)
            rows.append(
                {
                    "path": relative,
                    "producer": receipt.name,
                    "sha256": _sha256(path),
                    "bytes": path.stat().st_size,
                }
            )
    for path in sorted(run_dir.glob("playback-*.junit.xml")):
        relative = path.name
        if relative in seen:
            continue
        rows.append(
            {
                "path": relative,
                "producer": "playback-all",
                "sha256": _sha256(path),
                "bytes": path.stat().st_size,
            }
        )
    return sorted(rows, key=lambda row: row["path"])


def _summary(capabilities: list[dict[str, Any]]) -> dict[str, Any]:
    def count(dimension: str, value: str) -> int:
        return sum(1 for row in capabilities if row[dimension] == value)

    return {
        "capabilities_total": len(capabilities),
        "coverage_direct": count("coverage", Coverage.DIRECT.value),
        "coverage_partial": count("coverage", Coverage.PARTIAL.value),
        "coverage_none": count("coverage", Coverage.NONE.value),
        "execution_pass": count("execution", Execution.PASS.value),
        "execution_not_run": count("execution", Execution.NOT_RUN.value),
        "not_implemented": sum(1 for row in capabilities if row["not_implemented"]),
        "applicable": count("applicability", Applicability.APPLICABLE.value),
        "not_applicable": count("applicability", Applicability.NOT_APPLICABLE.value),
        "future_owners": sorted(
            {
                row["future_owner_issue"]
                for row in capabilities
                if row["future_owner_issue"] is not None
            }
        ),
        "evidence_kinds_present": sorted(
            {kind for row in capabilities for kind in row["evidence_kinds"]}
        ),
    }


def validate_report(report: dict[str, Any]) -> None:
    """Fail closed on a report that cannot be trusted or is semantically overloaded."""
    if report.get("schema_version") != SCHEMA_VERSION:
        raise EvidenceError("report schema_version is not supported")
    if report.get("report_kind") != "capability_evidence_report":
        raise EvidenceError("report_kind is invalid")
    if EvidenceStatus(str(report.get("evidence_status"))) is EvidenceStatus.COMPLETE:
        if report["run"]["source_stable_during_run"] is not True:
            raise EvidenceError("COMPLETE report cannot have unstable source")
        if report["matrix"]["complete"] is not True:
            raise EvidenceError("COMPLETE report cannot have an incomplete matrix")
        if report.get("blocking_problems"):
            raise EvidenceError("COMPLETE report cannot carry blocking problems")
        if report["run"]["evaluated_against_current_tree"] != Compatibility.CURRENT.value:
            raise EvidenceError("COMPLETE report must match the current tree exactly")
    for row in report["capabilities"]:
        if (
            row["coverage"] in {value.value for value in NON_CONFIRMED_COVERAGE}
            and not row["reason"]
        ):
            raise EvidenceError(f"{row['capability_id']}: non-confirmed coverage needs a reason")
        if (
            row["execution"] in {value.value for value in NON_CONFIRMED_EXECUTION}
            and not row["reason"]
        ):
            raise EvidenceError(f"{row['capability_id']}: non-confirmed execution needs a reason")
        if row["activation"] != Activation.ACTIVE.value and not row["reason"]:
            raise EvidenceError(f"{row['capability_id']}: inactive capability needs a reason")
        if (
            row["provenance"] == Provenance.VERIFIED.value
            and not row["observed_evidence"]
            and not (row["requires_full_matrix"] and report["matrix"]["complete"])
        ):
            raise EvidenceError(
                f"{row['capability_id']}: VERIFIED provenance requires observed evidence"
            )
        if row["evidence_kinds"] and EvidenceKind.MOCK.value in row["evidence_kinds"]:
            raise EvidenceError("MOCK evidence cannot be the only kind for a declared capability")
    if report["cost"]["scope"] != "accepted_cassettes_only":
        raise EvidenceError("cost scope must stay limited to accepted cassettes")
    for artifact in report["artifacts"]:
        if len(artifact["sha256"]) != 64:
            raise EvidenceError(f"artifact {artifact['path']}: invalid sha256")
    text = json.dumps(report, ensure_ascii=False)
    for secret_name in ("OPENROUTER_API_KEY",):
        secret_value = _environment_secret(secret_name)
        if secret_value and secret_value in text:
            raise EvidenceError(f"report leaks {secret_name}")
    if report["summary"]["capabilities_total"] != len(report["capabilities"]):
        raise EvidenceError("summary capability count disagrees with capability rows")


def _environment_secret(name: str) -> str | None:
    import os

    value = os.environ.get(name)
    if value and len(value) >= 8:
        return value
    return None
