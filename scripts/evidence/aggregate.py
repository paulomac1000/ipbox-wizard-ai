"""Aggregate producer evidence into a capability-level report.

Completeness comes from a canonical expectation (canonical inventory and pytest
collection), never from the artifact being judged. Every artifact is read through
one confined path resolver, and every dimension is computed independently.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from scripts.mutation.validate import (
    ArtifactValidationError as MutationArtifactValidationError,
)
from scripts.mutation.validate import validate_artifact as validate_mutation_artifact
from tests.llm.models import BENCHMARK_MODELS
from tests.llm.vcr.publication import (
    GenerationInvalidError,
    publication_lock,
    read_generation,
)

from . import SCHEMA_VERSION, execution
from .contracts import contract_names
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
    ExecutionMode,
    Milestone,
    MilestoneState,
    Provenance,
)
from .identity import SourceIdentity, capture_identity, same_source
from .junitxml import ERROR, FAILED, SKIPPED, JUnitError, JUnitReport, parse_junit, select_test
from .producers import (
    IDENTITY_AFTER_FILE,
    RECEIPTS_DIRECTORY,
    RUN_FILE,
    EvidenceError,
    ProducerReceipt,
    _read_json,
    artifact_identity,
    artifact_path,
    confined_metadata_path,
    load_identity_after,
    load_receipts,
    load_run_context,
    python_identity,
    verify_receipt_artifacts,
)
from .registry import CAPABILITIES, Capability
from .suite_policy import SUITE_POLICIES, SuitePolicy, suite_policy

REQUIRED_PRODUCERS = contract_names()
PLAYBACK_MANIFEST = "playback-manifest.json"
PLAYBACK_MANIFEST_VERSION = "playback-manifest/1"
LLM_SCENARIO_PREFIX = "tests/llm/test_scenarios.py::test_ipbox_scenario["

RELEASE_MILESTONES = (
    Milestone.INFRASTRUCTURE_READY,
    Milestone.CAPABILITY_EVALUATED,
    Milestone.REGRESSION_BASELINE_ACCEPTED,
)

CLAIM_BOUNDARIES = (
    "Historical decision-protocol replay is not current live model quality evaluation.",
    "Replay is not document extraction, agent behaviour, tool-use or prompt-injection safety.",
    "A unit test is not an end-to-end agent evaluation and a mock is not a model call.",
    "The in-repo Python oracle shares engine sources and is not an independent tax oracle.",
    "Reported cost covers accepted cassettes only, not every billed transport attempt.",
    "External agent platforms remain unverified; API-harness replay does not certify them.",
    "Evidence binds artifacts to a revision by hash; it is not a signed build attestation.",
    "Recording provenance is delivered by #12 and durable attempt accounting by #13; the "
    "report cost still covers accepted cassettes only, not every billed attempt.",
)


@dataclass(frozen=True, slots=True)
class ScenarioInventory:
    scenario_ids: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.scenario_ids)


@dataclass(frozen=True, slots=True)
class ExpectedInventory:
    unit: tuple[str, ...]
    free: tuple[str, ...]


@dataclass
class ProblemSet:
    integrity: list[str] = field(default_factory=list)
    execution: list[str] = field(default_factory=list)
    failure: list[str] = field(default_factory=list)

    def blocking(self) -> list[str]:
        rows = [f"integrity: {item}" for item in self.integrity]
        rows.extend(f"execution: {item}" for item in self.execution)
        rows.extend(f"failure: {item}" for item in self.failure)
        return rows

    def empty(self) -> bool:
        return not (self.integrity or self.execution or self.failure)


@dataclass(frozen=True, slots=True)
class MatrixVerdict:
    complete: bool
    expected: int
    observed: int
    missing_models: tuple[str, ...]
    missing_tests: tuple[str, ...]
    failed_tests: tuple[str, ...]
    skipped_tests: tuple[str, ...]
    collection_errors: tuple[str, ...]
    integrity_problems: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PlaybackEvidence:
    reports: dict[str, JUnitReport]
    problems: tuple[str, ...]
    cassette_root: str | None
    cassette_set_digest: str | None
    junit_paths: dict[str, str] = field(default_factory=dict)
    accepted_generation_id: str | None = None


@dataclass(frozen=True, slots=True)
class SuiteEvaluation:
    suite_id: str
    expected: int
    observed: int
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    failed: int
    skipped: tuple[str, ...]
    complete: bool
    reason: str | None = None


def scenario_inventory(root: Path | None = None, *_args: Any, **_kwargs: Any) -> ScenarioInventory:
    """Load the canonical scenario inventory from the selected source root."""
    base = (root or Path(__file__).resolve().parents[2]).resolve()
    directory = base / "tests/llm/scenarios"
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


def model_inventory(root: Path) -> tuple[str, ...]:
    """Load BENCHMARK_MODELS from the selected checkout, not the package checkout."""
    resolved = root.resolve()
    if resolved == Path(__file__).resolve().parents[2]:
        return _validated_models(tuple(BENCHMARK_MODELS), resolved)
    path = resolved / "tests/llm/models.py"
    if not path.is_file():
        raise EvidenceError(f"{path}: selected root has no model inventory")
    spec = importlib.util.spec_from_file_location("_evidence_selected_models", path)
    if spec is None or spec.loader is None:
        raise EvidenceError(f"cannot load model inventory from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    models = getattr(module, "BENCHMARK_MODELS", None)
    return _validated_models(models, path)


def _validated_models(models: object, source: Path) -> tuple[str, ...]:
    if isinstance(models, str) or not isinstance(models, tuple) or not models:
        raise EvidenceError(f"{source}: BENCHMARK_MODELS must be a non-empty tuple")
    if not all(isinstance(model, str) and model.strip() for model in models):
        raise EvidenceError(f"{source}: BENCHMARK_MODELS contains an invalid id")
    if len(set(models)) != len(models):
        raise EvidenceError(f"{source}: BENCHMARK_MODELS contains duplicates")
    return models


def expected_playback_id(scenario_id: str) -> str:
    return f"{LLM_SCENARIO_PREFIX}{scenario_id}]"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clean_env() -> dict[str, str]:
    return execution.clean_environment()


def parse_collected_ids(stdout: str, root: Path) -> tuple[str, ...]:
    """Keep only node ids whose module file exists; warning text is ignored."""
    ids: list[str] = []
    seen: set[str] = set()
    for raw in stdout.splitlines():
        line = raw.strip()
        if "::" not in line or line.startswith("="):
            continue
        module = line.split("::", 1)[0]
        if not (root / module).is_file():
            continue
        if line in seen:
            continue
        seen.add(line)
        ids.append(line)
    return tuple(ids)


def collect_expected_ids(root: Path, target: str) -> tuple[str, ...]:
    """Collect expected test IDs from pytest itself, independent of any artifact."""
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            target,
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:warnings",
        ],
        cwd=root,
        env=_clean_env(),
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise EvidenceError(f"pytest collection for {target} failed: {completed.returncode}")
    ids = parse_collected_ids(completed.stdout, root)
    if not ids:
        raise EvidenceError(f"pytest collection for {target} produced no test ids")
    return ids


def _generation_identity_problems(
    cassette_root: str | None, accepted_generation_id: str
) -> list[str]:
    """Return integrity problems for generation-identity binding (#14).

    The digest read and the marker read share the publication lock so the
    two observations cannot straddle a concurrent promotion/rollback.
    """
    if not cassette_root:
        return ["playback evidence names an accepted generation without a cassette tree"]
    root_path = Path(cassette_root)
    try:
        with publication_lock(root_path, shared=True):
            actual_digest = cassette_set_digest(root_path)
            info = read_generation(root_path)
    except GenerationInvalidError as exc:
        return [f"accepted generation is not verifiable: {exc}"]
    except OSError as exc:
        return [f"accepted generation check failed: {exc}"]
    if actual_digest is None:
        return ["cassette tree is missing at the recorded location"]
    if info is None:
        return ["playback evidence names an accepted generation but the cassette tree holds none"]
    if actual_digest != info.collection_digest:
        return ["accepted generation digest does not match the recorded tree"]
    if info.generation_id != accepted_generation_id:
        return ["playback evidence was bound to a different accepted generation"]
    return []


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


def _declared_paths(receipt: ProducerReceipt) -> list[str]:
    return [
        str(artifact["path"])
        for artifact in receipt.artifacts
        if isinstance(artifact.get("path"), str)
    ]


def load_playback(
    run_dir: Path,
    run_id: str,
    inventory: ScenarioInventory,
    manifest_relative: str,
    models: tuple[str, ...],
) -> PlaybackEvidence:
    problems: list[str] = []
    reports: dict[str, JUnitReport] = {}
    junit_paths: dict[str, str] = {}
    cassette_root: str | None = None
    cassette_digest: str | None = None
    try:
        manifest_path = artifact_path(run_dir, manifest_relative)
    except EvidenceError as exc:
        return PlaybackEvidence({}, (str(exc),), None, None)
    if not manifest_path.is_file():
        return PlaybackEvidence(
            {}, (f"playback manifest {manifest_relative!r} is missing",), None, None
        )
    payload = _read_json(manifest_path)
    if payload.get("schema_version") != PLAYBACK_MANIFEST_VERSION:
        return PlaybackEvidence({}, ("playback manifest has an unsupported schema",), None, None)
    if payload.get("run_id") != run_id:
        return PlaybackEvidence({}, ("playback manifest belongs to another run",), None, None)
    root_value = payload.get("cassette_root")
    digest_value = payload.get("cassette_set_digest")
    if isinstance(root_value, str) and root_value.strip():
        cassette_root = root_value
    else:
        problems.append("playback manifest does not identify the cassette tree")
    if (
        isinstance(digest_value, str)
        and len(digest_value) == 64
        and all(character in "0123456789abcdef" for character in digest_value)
    ):
        cassette_digest = digest_value
    else:
        problems.append("playback manifest does not fingerprint the cassette set")
    generation_value = payload.get("accepted_generation_id")
    accepted_generation_id = (
        generation_value if isinstance(generation_value, str) and generation_value else None
    )
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        problems.append("playback manifest has no entries")
        return PlaybackEvidence(
            reports,
            tuple(problems),
            cassette_root,
            cassette_digest,
            junit_paths,
            accepted_generation_id,
        )
    expected_ids = {expected_playback_id(scenario_id) for scenario_id in inventory.scenario_ids}
    seen_models: set[str] = set()
    seen_files: set[str] = set()
    seen_inodes: dict[tuple[int, int], str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            problems.append("playback manifest entry is not an object")
            continue
        model = entry.get("model")
        junit_name = entry.get("junit")
        if not isinstance(model, str) or model not in models:
            problems.append(f"playback manifest has unknown model {model!r}")
            continue
        if model in seen_models:
            problems.append(f"playback manifest duplicates model {model!r}")
            continue
        seen_models.add(model)
        if not isinstance(junit_name, str) or Path(junit_name).name != junit_name:
            problems.append(f"playback manifest has unsafe junit path for {model!r}")
            continue
        if junit_name in seen_files:
            problems.append(f"playback manifest reuses result {junit_name!r}")
            continue
        seen_files.add(junit_name)
        try:
            path = artifact_path(run_dir, junit_name)
        except EvidenceError as exc:
            problems.append(f"playback {model}: {exc}")
            continue
        expected_digest = entry.get("sha256")
        expected_bytes = entry.get("bytes")
        if not isinstance(expected_digest, str) or len(expected_digest) != 64:
            problems.append(f"playback {model}: manifest has no JUnit digest")
            continue
        if type(expected_bytes) is not int or expected_bytes < 1:
            problems.append(f"playback {model}: manifest has no JUnit size")
            continue
        if not path.is_file():
            problems.append(f"playback {model}: JUnit file is missing")
            continue
        inode = artifact_identity(path)
        if inode in seen_inodes:
            problems.append(
                f"playback {model}: JUnit aliases {seen_inodes[inode]!r} on the same file"
            )
            continue
        seen_inodes[inode] = junit_name
        if path.stat().st_nlink != 1:
            problems.append(f"playback {model}: JUnit is hardlinked")
            continue
        if _sha256(path) != expected_digest or path.stat().st_size != expected_bytes:
            problems.append(f"playback {model}: JUnit digest does not match the manifest")
            continue
        try:
            report = parse_junit(path)
        except JUnitError as exc:
            problems.append(f"playback {model}: {exc}")
            continue
        if set(report.by_id) != expected_ids:
            problems.append(
                f"playback {model}: matrix mismatch "
                f"missing={len(expected_ids - set(report.by_id))} "
                f"extra={len(set(report.by_id) - expected_ids)}"
            )
        reports[model] = report
        junit_paths[model] = junit_name
    missing_models = sorted(set(models) - seen_models)
    if missing_models:
        problems.append(f"playback manifest is missing models: {missing_models}")
    return PlaybackEvidence(
        reports,
        tuple(problems),
        cassette_root,
        cassette_digest,
        junit_paths,
        accepted_generation_id,
    )


def evaluate_matrix(
    playback: PlaybackEvidence,
    inventory: ScenarioInventory,
    models: tuple[str, ...],
) -> MatrixVerdict:
    expected_ids = {expected_playback_id(scenario_id) for scenario_id in inventory.scenario_ids}
    missing_models: list[str] = []
    missing_tests: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    collection: list[str] = []
    integrity = list(playback.problems)
    for model in models:
        report = playback.reports.get(model)
        if report is None:
            missing_models.append(model)
            continue
        collection.extend(f"{model}: {name}" for name in report.collection_errors)
        observed = set(report.by_id)
        for test_id in sorted(expected_ids - observed):
            missing_tests.append(f"{model}: {test_id}")
        for test_id, outcome in report.by_id.items():
            if outcome.outcome in {FAILED, ERROR}:
                failed.append(f"{model}: {test_id}")
            elif outcome.outcome == SKIPPED:
                skipped.append(f"{model}: {test_id}")
    for test_id in missing_tests:
        integrity.append(f"missing playback test {test_id}")
    complete = not (missing_models or missing_tests or failed or skipped or collection or integrity)
    return MatrixVerdict(
        complete=complete,
        expected=len(models) * inventory.count,
        observed=sum(report.total for report in playback.reports.values()),
        missing_models=tuple(missing_models),
        missing_tests=tuple(missing_tests),
        failed_tests=tuple(failed),
        skipped_tests=tuple(skipped),
        collection_errors=tuple(collection),
        integrity_problems=tuple(integrity),
    )


def _execution_problems(
    name: str,
    report: JUnitReport,
    expected_ids: tuple[str, ...],
    allowed_skips: frozenset[str],
    problems: ProblemSet,
) -> None:
    expected = set(expected_ids)
    observed = set(report.by_id)
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    if missing:
        problems.execution.append(f"{name}: {len(missing)} expected test(s) did not execute")
    if extra:
        problems.execution.append(f"{name}: {len(extra)} unexpected test(s) executed")
    failed = [
        test_id for test_id, outcome in report.by_id.items() if outcome.outcome in {FAILED, ERROR}
    ]
    if failed:
        problems.failure.append(f"{name}: {len(failed)} failing or erroring test(s)")
    skipped = sorted(
        test_id for test_id, outcome in report.by_id.items() if outcome.outcome == SKIPPED
    )
    disallowed = [test_id for test_id in skipped if test_id not in allowed_skips]
    if disallowed:
        problems.execution.append(f"{name}: {len(disallowed)} disallowed skipped test(s)")
    if report.passed == 0:
        problems.execution.append(f"{name}: no test passed in this run")
    problems.integrity.extend(
        f"{name}: collection error {item}" for item in report.collection_errors
    )


def _capability_row(
    capability: Capability,
    *,
    unit: JUnitReport,
    matrix: MatrixVerdict,
    policy: SuitePolicy,
    compatibility: Compatibility,
    integrity_broken: bool,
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
    matrix_blocked = matrix_required and bool(matrix.collection_errors)

    observed_kinds: list[str] = []
    if observed:
        observed_kinds.append(EvidenceKind.UNIT.value)
    if matrix_required and matrix.complete:
        observed_kinds.append(EvidenceKind.REPLAY.value)
    if EvidenceKind.LIVE.value in observed_kinds:
        raise EvidenceError(f"{capability.capability_id}: LIVE cannot be observed offline")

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
        if integrity_broken:
            provenance = Provenance.INVALID
        elif matrix_required and not matrix.complete and not observed:
            provenance = Provenance.UNKNOWN
        elif any_evidence:
            provenance = Provenance.VERIFIED
        else:
            provenance = Provenance.UNKNOWN
        reason = None
        if execution is not Execution.PASS:
            reason = _execution_reason(execution, coverage, missing)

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
        "observed_evidence_kinds": sorted(set(observed_kinds)),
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


def _execution_reason(execution: Execution, coverage: Coverage, missing: list[str]) -> str:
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


def _suite_evaluation(
    policy: SuitePolicy,
    *,
    matrix: MatrixVerdict,
    unit: JUnitReport,
    free: JUnitReport,
    expected: ExpectedInventory,
) -> SuiteEvaluation:
    if policy.activation is not Activation.ACTIVE:
        return SuiteEvaluation(
            suite_id=policy.suite_id,
            expected=0,
            observed=0,
            missing=(),
            extra=(),
            failed=0,
            skipped=(),
            complete=False,
            reason=policy.reason,
        )
    if policy.suite_id == "deterministic.unit":
        expected_ids = set(expected.unit)
        observed_ids = set(unit.by_id)
        missing = tuple(sorted(expected_ids - observed_ids))
        extra = tuple(sorted(observed_ids - expected_ids))
        skipped = tuple(
            test_id for test_id, outcome in unit.by_id.items() if outcome.outcome == SKIPPED
        )
        free_expected = set(expected.free)
        free_observed = set(free.by_id)
        free_missing = tuple(sorted(free_expected - free_observed))
        free_extra = tuple(sorted(free_observed - free_expected))
        allowed_free_skips = {
            test_id for test_id in expected.free if test_id.startswith(LLM_SCENARIO_PREFIX)
        }
        free_disallowed = tuple(
            test_id
            for test_id, outcome in free.by_id.items()
            if outcome.outcome == SKIPPED and test_id not in allowed_free_skips
        )
        complete = (
            not missing
            and not extra
            and unit.failed == 0
            and not skipped
            and not free_missing
            and not free_extra
            and free.failed == 0
            and not free_disallowed
        )
        return SuiteEvaluation(
            suite_id=policy.suite_id,
            expected=len(expected_ids) + len(free_expected),
            observed=unit.total + free.total,
            missing=(*missing, *free_missing),
            extra=(*extra, *free_extra),
            failed=unit.failed + free.failed,
            skipped=(*skipped, *free_disallowed),
            complete=complete,
            reason=None
            if complete
            else "unit or free-suite execution differs from the collected inventory",
        )
    if policy.suite_id == "llm.replay.decision_protocol":
        return SuiteEvaluation(
            suite_id=policy.suite_id,
            expected=matrix.expected,
            observed=matrix.observed,
            missing=matrix.missing_tests,
            extra=(),
            failed=len(matrix.failed_tests),
            skipped=matrix.skipped_tests,
            complete=matrix.complete,
            reason=None if matrix.complete else "replay matrix is incomplete",
        )
    return SuiteEvaluation(
        suite_id=policy.suite_id,
        expected=0,
        observed=0,
        missing=(),
        extra=(),
        failed=0,
        skipped=(),
        complete=False,
        reason="no evaluation adapter exists for this active suite",
    )


def _milestones(
    policy: SuitePolicy,
    *,
    capabilities: list[dict[str, Any]],
    evaluation: SuiteEvaluation,
    integrity_ok: bool,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    suite_capabilities = [
        row
        for row in capabilities
        if row["suite_id"] == policy.suite_id and not row["not_implemented"]
    ]
    for milestone in Milestone:
        if policy.activation is not Activation.ACTIVE:
            state = (
                MilestoneState.PENDING_APPROVAL
                if policy.activation is Activation.PENDING_APPROVAL
                else MilestoneState.NOT_APPLICABLE
            )
            reason: str | None = policy.reason
        elif milestone is Milestone.RELIABILITY_EVALUATED:
            state = MilestoneState.PENDING_APPROVAL
            reason = (
                f"reliability evaluation is owned by issue #{policy.reliability_owner_issue or 18}"
            )
        elif milestone is Milestone.INFRASTRUCTURE_READY:
            ready = integrity_ok and evaluation.expected > 0
            state = MilestoneState.ACHIEVED if ready else MilestoneState.NOT_ACHIEVED
            reason = None if ready else "producer artifacts or the expected inventory are missing"
        elif milestone is Milestone.CAPABILITY_EVALUATED:
            evaluated = bool(suite_capabilities) and all(
                row["execution"] == Execution.PASS.value for row in suite_capabilities
            )
            state = MilestoneState.ACHIEVED if evaluated else MilestoneState.NOT_ACHIEVED
            reason = (
                None if evaluated else "not every implemented capability was directly evaluated"
            )
        elif milestone is Milestone.REGRESSION_BASELINE_ACCEPTED:
            accepted = evaluation.complete and integrity_ok
            state = MilestoneState.ACHIEVED if accepted else MilestoneState.NOT_ACHIEVED
            reason = None if accepted else "the suite baseline is not complete and verified"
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


def _compatibility(run_identity: SourceIdentity, current: SourceIdentity) -> Compatibility:
    if run_identity.source != current.source:
        return Compatibility.INCOMPATIBLE
    if run_identity.source == "git" and (
        run_identity.commit_sha != current.commit_sha or run_identity.tree_sha != current.tree_sha
    ):
        return Compatibility.STALE
    if run_identity.source_digest == current.source_digest:
        return Compatibility.CURRENT
    return Compatibility.STALE


def _parse_declared_junit(
    run_dir: Path,
    receipt: ProducerReceipt,
    problems: ProblemSet,
) -> JUnitReport:
    junit_artifacts = [
        str(artifact["path"])
        for artifact in receipt.artifacts
        if str(artifact.get("path", "")).endswith(".xml")
    ]
    if len(junit_artifacts) != 1:
        raise EvidenceError(f"{receipt.name}: receipt must declare exactly one JUnit artifact")
    try:
        path = artifact_path(run_dir, junit_artifacts[0])
        return parse_junit(path)
    except (EvidenceError, JUnitError) as exc:
        raise EvidenceError(f"{receipt.name}: {exc}") from exc


def _validate_mutation_campaign(
    run_dir: Path,
    receipt: ProducerReceipt,
    run_identity: SourceIdentity,
    problems: ProblemSet,
) -> dict[str, Any] | None:
    """Require, validate and revision-bind the mutation campaign artifact."""
    json_artifacts = [
        str(artifact["path"])
        for artifact in receipt.artifacts
        if str(artifact.get("path", "")).endswith(".json")
    ]
    if json_artifacts != ["mutation-campaign.json"]:
        problems.integrity.append(
            "unit-tests: receipt must declare exactly mutation-campaign.json as its JSON artifact"
        )
        return None
    try:
        payload = _read_json(artifact_path(run_dir, json_artifacts[0]))
    except EvidenceError as exc:
        problems.integrity.append(f"unit-tests: {exc}")
        return None
    try:
        verdict = validate_mutation_artifact(payload)
    except MutationArtifactValidationError as exc:
        problems.integrity.append(f"unit-tests: mutation campaign artifact rejected: {exc}")
        return None
    baseline = payload.get("baseline") or {}
    if not isinstance(baseline, dict):
        problems.integrity.append("unit-tests: mutation campaign baseline is not an object")
        return None
    baseline_commit = baseline.get("commit_sha")
    run_digest = getattr(run_identity, "source_digest", None)
    if run_identity.source == "git":
        if baseline.get("source") != "git":
            problems.integrity.append(
                "unit-tests: mutation campaign identity source is not git while the "
                "run identity is git"
            )
        if run_identity.commit_sha and baseline_commit != run_identity.commit_sha:
            problems.integrity.append(
                "unit-tests: mutation campaign baseline commit does not match the run revision"
            )
        run_tree = getattr(run_identity, "tree_sha", None)
        if run_tree and baseline.get("tree_sha") != run_tree:
            problems.integrity.append(
                "unit-tests: mutation campaign baseline tree does not match the run tree"
            )
    else:
        # Filesystem identity (git-free archive): the campaign must also be
        # filesystem-based.
        if baseline.get("source") != "filesystem":
            problems.integrity.append(
                "unit-tests: mutation campaign identity source is not filesystem while "
                "the run identity is filesystem"
            )
    # Source digest binding applies to BOTH identity modes: #19 captures the
    # digest over tracked + non-ignored untracked content in git mode and over
    # the filesystem walk in archive mode.
    if run_digest and baseline.get("source_digest") != run_digest:
        problems.integrity.append(
            "unit-tests: mutation campaign baseline source digest does not match "
            "the run source digest"
        )
    if not baseline.get("source_digest"):
        problems.integrity.append(
            "unit-tests: mutation campaign baseline is missing the source digest"
        )
    if verdict["verdict"] != "COMPLETE":
        problems.integrity.append(
            f"unit-tests: mutation campaign verdict is {verdict['verdict']!r} "
            f"({verdict['mandatory_killed']}/{verdict['mandatory_total']} mandatory killed)"
        )
    return {
        "verdict": verdict["verdict"],
        "mandatory_killed": verdict["mandatory_killed"],
        "mandatory_total": verdict["mandatory_total"],
        "problems": verdict["problems"],
    }


def _validate_benchmark_summary(
    run_dir: Path,
    receipt: ProducerReceipt,
    inventory: ScenarioInventory,
    expected_models: tuple[str, ...],
    problems: ProblemSet,
) -> dict[str, Any]:
    json_artifacts = [
        str(artifact["path"])
        for artifact in receipt.artifacts
        if str(artifact.get("path", "")).endswith(".json")
    ]
    if len(json_artifacts) != 1:
        raise EvidenceError("benchmark-report: receipt must declare exactly one JSON artifact")
    try:
        payload = _read_json(artifact_path(run_dir, json_artifacts[0]))
    except EvidenceError as exc:
        raise EvidenceError(f"benchmark-report: {exc}") from exc
    scenario_count = payload.get("scenario_count")
    if type(scenario_count) is not int or scenario_count != inventory.count:
        problems.integrity.append(
            "benchmark summary scenario_count disagrees with the canonical inventory"
        )
    cassette_root = payload.get("cassette_root")
    if not isinstance(cassette_root, str) or not cassette_root.strip():
        problems.integrity.append("benchmark summary does not identify the cassette tree")
    rows = payload.get("models")
    if not isinstance(rows, list):
        raise EvidenceError("benchmark summary models must be a list")
    row_models = [row.get("model") for row in rows if isinstance(row, dict)]
    if not all(isinstance(model, str) and model.strip() for model in row_models):
        problems.integrity.append("benchmark summary contains an invalid model id")
    row_models = [model for model in row_models if isinstance(model, str)]
    if len(row_models) != len(expected_models):
        problems.integrity.append("benchmark summary model count disagrees with the inventory")
    if len(set(row_models)) != len(row_models):
        problems.integrity.append("benchmark summary contains duplicate models")
    if set(row_models) != set(expected_models):
        problems.integrity.append("benchmark summary model set disagrees with the inventory")
    for row in rows:
        if not isinstance(row, dict):
            problems.integrity.append("benchmark summary row is not an object")
            continue
        model = row.get("model")
        if row.get("recorded") != scenario_count:
            problems.integrity.append(f"benchmark summary recorded count is wrong for {model!r}")
        if row.get("missing"):
            problems.integrity.append(f"benchmark summary reports missing cassettes for {model!r}")
        if row.get("orphan_files"):
            problems.integrity.append(f"benchmark summary reports orphan files for {model!r}")
        if row.get("orphan_manifest_entries"):
            problems.integrity.append(f"benchmark summary reports orphan entries for {model!r}")
        if row.get("integrity_errors"):
            problems.integrity.append(f"benchmark summary reports integrity errors for {model!r}")
        if row.get("complete_and_valid") is not True:
            problems.integrity.append(f"benchmark summary marks {model!r} incomplete")
        cost = row.get("actual_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, int | float):
            problems.integrity.append(f"benchmark summary cost is invalid for {model!r}")
        else:
            try:
                numeric = float(cost)
            except (OverflowError, ValueError):
                problems.integrity.append(f"benchmark summary cost is not finite for {model!r}")
            else:
                if not math.isfinite(numeric) or numeric < 0:
                    problems.integrity.append(f"benchmark summary cost is invalid for {model!r}")
    if payload.get("all_complete_and_valid") is not True:
        problems.integrity.append("benchmark summary is not complete and valid")
    return payload


def _contradiction_problems(receipts: dict[str, ProducerReceipt], problems: ProblemSet) -> None:
    for name in REQUIRED_PRODUCERS:
        receipt = receipts.get(name)
        if receipt is not None and receipt.exit_code != 0:
            problems.failure.append(f"{name}: producer exited {receipt.exit_code} (non-passing)")


def _execution_mode(receipts: dict[str, ProducerReceipt]) -> ExecutionMode:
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
    problems: ProblemSet,
    matrix: MatrixVerdict,
    suite_rows: list[dict[str, Any]],
    source_stable: bool,
    compatibility: Compatibility,
) -> EvidenceStatus:
    if problems.failure:
        return EvidenceStatus.FAIL
    if problems.integrity or not source_stable:
        return EvidenceStatus.INVALID
    if problems.execution:
        return EvidenceStatus.INCOMPLETE
    if not matrix.complete:
        return EvidenceStatus.BLOCKED
    if any(
        row["activation"] == Activation.ACTIVE.value and not row["complete"] for row in suite_rows
    ):
        return EvidenceStatus.INCOMPLETE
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
    problems: ProblemSet,
    source_stable: bool,
) -> list[str]:
    gates: list[str] = []
    if not source_stable:
        gates.append("source content changed during the run")
    gates.extend(problems.blocking())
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
                f"capability {row['capability_id']} is not implemented "
                f"(owner issue #{row['future_owner_issue']})"
            )
    return gates


def _artifact_rows(
    run_dir: Path,
    receipts: dict[str, ProducerReceipt],
    playback: PlaybackEvidence,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for receipt in receipts.values():
        for artifact in receipt.artifacts:
            relative = artifact.get("path")
            if not isinstance(relative, str) or relative in seen:
                continue
            if artifact.get("present") is not True:
                continue
            try:
                path = artifact_path(run_dir, relative)
            except EvidenceError:
                continue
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
    for junit_name in playback.junit_paths.values():
        if junit_name in seen:
            continue
        try:
            path = artifact_path(run_dir, junit_name)
        except EvidenceError:
            continue
        if not path.is_file():
            continue
        seen.add(junit_name)
        rows.append(
            {
                "path": junit_name,
                "producer": "playback-all",
                "sha256": _sha256(path),
                "bytes": path.stat().st_size,
            }
        )
    return sorted(rows, key=lambda row: row["path"])


def _summary(capabilities: list[dict[str, Any]], playback: PlaybackEvidence) -> dict[str, Any]:
    def count(dimension: str, value: str) -> int:
        return sum(1 for row in capabilities if row[dimension] == value)

    observed_kinds = sorted(
        {kind for row in capabilities for kind in row["observed_evidence_kinds"]}
    )
    if observed_kinds and EvidenceKind.LIVE.value in observed_kinds:
        raise EvidenceError("offline evidence cannot contain LIVE observations")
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
        "evidence_kinds_declared": sorted(
            {kind for row in capabilities for kind in row["evidence_kinds"]}
        ),
        "evidence_kinds_observed": observed_kinds,
        "playback_cassette_root": playback.cassette_root,
    }


class OwnershipRegistry:
    """One canonical resolved-path and inode owner for every evidence input."""

    def __init__(self) -> None:
        self.paths: dict[str, str] = {}
        self.inodes: dict[tuple[int, int], str] = {}

    def claim(self, path: Path, owner: str, problems: ProblemSet) -> None:
        resolved = str(path.resolve())
        inode = artifact_identity(path)
        previous = self.paths.get(resolved)
        if previous is not None and previous != owner:
            problems.integrity.append(
                f"evidence path {resolved} is owned by {previous!r} and {owner!r}"
            )
            return
        previous_inode = self.inodes.get(inode)
        if previous_inode is not None and previous_inode != owner:
            problems.integrity.append(
                f"evidence inode {resolved} is owned by {previous_inode!r} and {owner!r}"
            )
            return
        self.paths[resolved] = owner
        self.inodes[inode] = owner


def is_cross_checkout(root: Path) -> bool:
    """Any root other than this verifier checkout is cross-checkout."""
    return root.resolve() != Path(__file__).resolve().parents[2].resolve()


def build_report(run_dir: Path, root: Path) -> dict[str, Any]:
    """Build and validate one run-scoped evidence report."""
    resolved_run = run_dir.resolve()
    context = load_run_context(resolved_run)
    if root.resolve() != context.root.resolve():
        raise EvidenceError(
            f"aggregation root {root} differs from the recorded run root {context.root}"
        )
    run_identity = context.identity
    identity_after = load_identity_after(resolved_run)
    source_stable = same_source(run_identity, identity_after)
    cross_checkout = is_cross_checkout(root)
    inventory = scenario_inventory(root)
    models = model_inventory(root)
    receipts = load_receipts(resolved_run)
    problems = ProblemSet()
    if not source_stable:
        problems.integrity.append("source content changed during the run")

    missing_producers = [name for name in REQUIRED_PRODUCERS if name not in receipts]
    problems.integrity.extend(f"missing producer receipt: {name}" for name in missing_producers)
    run_python = python_identity()
    registry = OwnershipRegistry()
    for metadata_name in (RUN_FILE, IDENTITY_AFTER_FILE):
        registry.claim(
            confined_metadata_path(resolved_run, metadata_name),
            f"metadata:{metadata_name}",
            problems,
        )
    for receipt_name in receipts:
        registry.claim(
            confined_metadata_path(resolved_run, f"{RECEIPTS_DIRECTORY}/{receipt_name}.json"),
            f"receipt:{receipt_name}",
            problems,
        )
    for receipt in receipts.values():
        problems.integrity.extend(
            verify_receipt_artifacts(
                resolved_run,
                receipt,
                context.run_id,
                run_identity,
                root=root,
                run_python=run_python,
                run_started_at=context.started_at,
                run_finished_at=identity_after.captured_at,
            )
        )
        for artifact in receipt.artifacts:
            relative = artifact.get("path")
            if not isinstance(relative, str) or artifact.get("present") is not True:
                continue
            try:
                path = artifact_path(resolved_run, relative)
            except EvidenceError:
                continue
            if path.is_file():
                registry.claim(path, f"artifact:{receipt.name}:{relative}", problems)

    try:
        expected = ExpectedInventory(
            unit=collect_expected_ids(root, "tests/unit"),
            free=collect_expected_ids(root, "tests"),
        )
    except EvidenceError as exc:
        problems.integrity.append(str(exc))
        expected = ExpectedInventory(unit=(), free=())

    for required in (
        "unit-tests",
        "free-suite",
        "cassette-policy",
        "vcr-precommit",
        "benchmark-report",
        "playback-all",
    ):
        if required not in receipts:
            raise EvidenceError(f"missing producer receipt: {required}")
    unit_report = _parse_declared_junit(resolved_run, receipts["unit-tests"], problems)
    free_report = _parse_declared_junit(resolved_run, receipts["free-suite"], problems)
    mutation_campaign = _validate_mutation_campaign(
        resolved_run, receipts["unit-tests"], run_identity, problems
    )
    if expected.unit:
        _execution_problems("unit-tests", unit_report, expected.unit, frozenset(), problems)
    if expected.free:
        allowed_skips = frozenset(
            test_id for test_id in expected.free if test_id.startswith(LLM_SCENARIO_PREFIX)
        )
        _execution_problems("free-suite", free_report, expected.free, allowed_skips, problems)

    benchmark = _validate_benchmark_summary(
        resolved_run, receipts["benchmark-report"], inventory, models, problems
    )
    manifest_paths = [
        str(artifact["path"])
        for artifact in receipts["playback-all"].artifacts
        if str(artifact.get("path", "")).endswith(".json")
    ]
    if len(manifest_paths) != 1:
        problems.integrity.append(
            "playback-all: receipt must declare exactly one playback manifest"
        )
        playback = PlaybackEvidence({}, (), None, None)
    else:
        playback = load_playback(resolved_run, context.run_id, inventory, manifest_paths[0], models)
    for model, junit_name in playback.junit_paths.items():
        try:
            registry.claim(
                artifact_path(resolved_run, junit_name),
                f"playback:{model}",
                problems,
            )
        except EvidenceError as exc:
            problems.integrity.append(f"playback {model}: {exc}")
    matrix = evaluate_matrix(playback, inventory, models)
    problems.integrity.extend(matrix.integrity_problems)
    problems.failure.extend(f"playback: {item}" for item in matrix.failed_tests)
    problems.execution.extend(f"playback: {item}" for item in matrix.skipped_tests)
    if playback.cassette_root is not None and playback.cassette_root != benchmark.get(
        "cassette_root"
    ):
        problems.integrity.append("playback and benchmark report disagree about the cassette tree")
    if playback.cassette_root is not None:
        actual_digest = cassette_set_digest(Path(playback.cassette_root))
        if actual_digest is None:
            problems.integrity.append("cassette tree is missing at the recorded location")
        elif actual_digest != playback.cassette_set_digest:
            problems.integrity.append("cassette set digest does not match the recorded tree")
        # Evidence identity binding (#14): a manifest that names an accepted
        # generation must match the generation actually committed in that
        # tree — a same-digest tree with a different (or missing) marker is
        # a different accepted state and can never back this evidence.
        # The digest and marker are read atomically inside _generation_identity_problems.
        if playback.accepted_generation_id is not None:
            problems.integrity.extend(
                _generation_identity_problems(
                    playback.cassette_root, playback.accepted_generation_id
                )
            )
    _contradiction_problems(receipts, problems)

    current_identity = capture_identity(root)
    compatibility = _compatibility(run_identity, current_identity)
    producer_tree_proven = all(
        (
            receipt.identity_before.source != "git"
            or (
                receipt.identity_before.worktree_matches_commit is True
                and receipt.identity_after.worktree_matches_commit is True
            )
        )
        for receipt in receipts.values()
    )
    clean_tree_proven = (
        run_identity.dirty is False
        and current_identity.dirty is False
        and run_identity.worktree_matches_commit is True
        and current_identity.worktree_matches_commit is True
    )
    playback_root = playback.cassette_root
    external_cassette_tree = playback_root is None or (
        Path(playback_root).resolve() != (root / "tests/llm/vcr/cassettes").resolve()
    )

    integrity_broken = bool(problems.integrity)
    capabilities = [
        _capability_row(
            capability,
            unit=unit_report,
            matrix=matrix,
            policy=suite_policy(capability.suite_id),
            compatibility=compatibility,
            integrity_broken=integrity_broken,
        )
        for capability in CAPABILITIES
    ]

    suite_rows: list[dict[str, Any]] = []
    for policy in SUITE_POLICIES:
        evaluation = _suite_evaluation(
            policy,
            matrix=matrix,
            unit=unit_report,
            free=free_report,
            expected=expected,
        )
        milestones = _milestones(
            policy,
            capabilities=capabilities,
            evaluation=evaluation,
            integrity_ok=not problems.integrity,
        )
        suite_rows.append(
            {
                "suite_id": policy.suite_id,
                "activation": policy.activation.value,
                "required": policy.required,
                "reason": policy.reason,
                "expected_executions": evaluation.expected,
                "observed_executions": evaluation.observed,
                "missing_tests": len(evaluation.missing),
                "extra_tests": len(evaluation.extra),
                "failed_tests": evaluation.failed,
                "skipped_tests": len(evaluation.skipped),
                "complete": evaluation.complete,
                "evaluation_reason": evaluation.reason,
                "required_milestones": [item.value for item in policy.required_milestones],
                "milestones": milestones,
            }
        )

    accepted_cost = 0.0
    seen_cost_models: set[str] = set()
    for row in benchmark.get("models", []):
        if not isinstance(row, dict):
            continue
        model = row.get("model")
        if not isinstance(model, str) or model in seen_cost_models:
            continue
        seen_cost_models.add(model)
        if row.get("complete_and_valid") is not True:
            continue
        cost = row.get("actual_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, int | float):
            continue
        try:
            numeric = float(cost)
        except (OverflowError, ValueError):
            continue
        if math.isfinite(numeric) and numeric >= 0:
            accepted_cost += numeric
    cost_valid = not (problems.integrity or problems.failure or problems.execution)
    if not math.isfinite(accepted_cost):
        cost_valid = False
    accepted_cost = round(accepted_cost, 6) if cost_valid else None

    status = _status(capabilities, problems, matrix, suite_rows, source_stable, compatibility)

    def _required_achieved(row: dict[str, Any]) -> bool:
        states = {item["milestone"]: item["state"] for item in row["milestones"]}
        required = row.get("required_milestones", [])
        return bool(required) and all(
            states.get(name) == MilestoneState.ACHIEVED.value for name in required
        )

    required_milestones_achieved = all(
        _required_achieved(row)
        for row in suite_rows
        if row["activation"] == Activation.ACTIVE.value
    )
    release_admissible = (
        status is EvidenceStatus.COMPLETE
        and compatibility is Compatibility.CURRENT
        and clean_tree_proven
        and producer_tree_proven
        and not external_cassette_tree
        and not integrity_broken
        and not problems.failure
        and not problems.execution
        and cost_valid
        and not cross_checkout
        and required_milestones_achieved
        and all(
            row["provenance"] == Provenance.VERIFIED.value
            for row in capabilities
            if not row["not_implemented"]
        )
    )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_kind": "capability_evidence_report",
        "evidence_status": status.value,
        "release_admissible": release_admissible,
        "run": {
            "run_id": context.run_id,
            "root": str(context.root),
            "started_at": context.started_at,
            "finished_at": identity_after.captured_at,
            "execution_mode": _execution_mode(receipts).value,
            "python": run_python,
            "identity": run_identity.to_dict(),
            "identity_after": identity_after.to_dict(),
            "source_stable_during_run": source_stable,
            "clean_tree_proven": clean_tree_proven,
            "producer_tree_proven": producer_tree_proven,
            "external_cassette_tree": external_cassette_tree,
            "cross_checkout": cross_checkout,
            "evaluated_against_current_tree": compatibility.value,
        },
        "matrix": {
            "cassette_root": playback.cassette_root,
            "cassette_set_digest": playback.cassette_set_digest,
            "expected_models": list(models),
            "expected_scenarios": inventory.count,
            "expected_executions": matrix.expected,
            "observed_executions": matrix.observed,
            "missing_models": list(matrix.missing_models),
            "missing_tests": list(matrix.missing_tests),
            "failed_tests": list(matrix.failed_tests),
            "skipped_tests": list(matrix.skipped_tests),
            "collection_errors": list(matrix.collection_errors),
            "complete": matrix.complete,
        },
        "execution_inventory": {
            "unit_expected": len(expected.unit),
            "unit_observed": unit_report.total,
            "free_expected": len(expected.free),
            "free_observed": free_report.total,
            "free_allowed_skips": sum(
                1 for test_id in expected.free if test_id.startswith(LLM_SCENARIO_PREFIX)
            ),
        },
        "mutation_campaign": mutation_campaign,
        "capabilities": capabilities,
        "suites": suite_rows,
        "cost": {
            "scope": "accepted_cassettes_only",
            "valid": cost_valid,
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
        "blocking_problems": problems.blocking(),
        "artifacts": _artifact_rows(resolved_run, receipts, playback),
        "summary": _summary(capabilities, playback),
    }
    validate_report(report)
    return report


def validate_report(report: dict[str, Any]) -> None:
    """Fail closed on a report that cannot be trusted or is semantically overloaded."""
    if report.get("schema_version") != SCHEMA_VERSION:
        raise EvidenceError("report schema_version is not supported")
    if report.get("report_kind") != "capability_evidence_report":
        raise EvidenceError("report_kind is invalid")
    status = report.get("evidence_status")
    if status not in {value.value for value in EvidenceStatus}:
        raise EvidenceError(f"invalid evidence_status {status!r}")
    if status == EvidenceStatus.COMPLETE.value:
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
        if row["provenance"] == Provenance.VERIFIED.value and not row["observed_evidence"]:
            raise EvidenceError(
                f"{row['capability_id']}: VERIFIED provenance requires observed evidence"
            )
        if row["evidence_kinds"] and set(row["evidence_kinds"]) == {EvidenceKind.MOCK.value}:
            raise EvidenceError("MOCK evidence cannot be the only kind for a declared capability")
        if EvidenceKind.LIVE.value in row["observed_evidence_kinds"]:
            raise EvidenceError("offline evidence cannot observe LIVE")
    if report["cost"]["scope"] != "accepted_cassettes_only":
        raise EvidenceError("cost scope must stay limited to accepted cassettes")
    amount = report["cost"].get("amount_usd")
    if report["cost"].get("valid") is True:
        if isinstance(amount, bool) or not isinstance(amount, int | float):
            raise EvidenceError("valid cost must be a finite number")
    elif amount is not None:
        raise EvidenceError("invalid cost must not report an amount")
    for artifact in report["artifacts"]:
        if len(artifact["sha256"]) != 64:
            raise EvidenceError(f"artifact {artifact['path']}: invalid sha256")
    text = json.dumps(report, ensure_ascii=False)
    for secret_name in ("OPENROUTER_API_KEY",):
        secret_value = os.environ.get(secret_name)
        if secret_value and len(secret_value) >= 8 and secret_value in text:
            raise EvidenceError(f"report leaks {secret_name}")
    if report["summary"]["capabilities_total"] != len(report["capabilities"]):
        raise EvidenceError("summary capability count disagrees with capability rows")
    if report["release_admissible"]:
        if report["evidence_status"] != EvidenceStatus.COMPLETE.value:
            raise EvidenceError("release admission requires COMPLETE evidence")
        if report["run"]["clean_tree_proven"] is not True:
            raise EvidenceError("release admission requires a proven clean tree")
