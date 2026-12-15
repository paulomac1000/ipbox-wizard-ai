"""Fail-closed validator for mutation-campaign artifacts.

The validator recomputes everything it can and never trusts the artifact's own
summary fields:

* schema and catalog identity (digest must match the frozen catalog);
* baseline identity presence and, when supplied, agreement with an
  independently established expected revision;
* per-record integrity digests (tamper detection);
* one-to-one correspondence between records and catalog specifications;
* semantic consistency of each record: applied patch, proof-of-exercise,
  passing baseline, and a kill that is backed by exit code 1 with a recorded
  failing assertion of the exact detecting test;
* mandatory-mutant completeness and verdict derivation.

Rejected inputs include: artifacts from another baseline revision, tampered
records, duplicate mutant ids, incomplete catalogs, survivors claimed as
complete, records whose kill evidence contradicts their claimed outcome, and
anything that is not a campaign artifact — an ordinary test runner cannot
fake a campaign.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .catalog import (
    MANDATORY_MUTANT_IDS,
    MUTANT_CATALOG,
    MutantSpec,
    catalog_digest,
    validate_catalog,
)
from .runner import (
    OUTCOME_INFRASTRUCTURE,
    OUTCOME_INVALID,
    OUTCOME_KILLED,
    OUTCOME_SURVIVED,
    SCHEMA_VERSION,
    _classify_from_reports,
    _node_matches,
    _record_digest,
)


def _resolved_inside(path_text: str, root_text: str) -> bool:
    """Resolved filesystem containment (not a string-prefix check)."""
    try:
        return Path(path_text).resolve().is_relative_to(Path(root_text).resolve())
    except (OSError, ValueError):
        return False


class ArtifactValidationError(ValueError):
    """The artifact is not an admissible mutation-campaign record."""


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _spec_by_id(catalog: tuple[MutantSpec, ...]) -> dict[str, MutantSpec]:
    return {spec.mutant_id: spec for spec in catalog}


def validate_artifact(
    artifact: dict[str, Any],
    catalog: tuple[MutantSpec, ...] = MUTANT_CATALOG,
    *,
    expected_commit_sha: str | None = None,
) -> dict[str, Any]:
    """Validate one campaign artifact and return the recomputed verdict fields."""
    if not isinstance(artifact, dict) or artifact.get("schema_version") != SCHEMA_VERSION:
        raise ArtifactValidationError(
            f"not a mutation campaign artifact (schema_version != {SCHEMA_VERSION!r}); "
            "ordinary unit-test results are never campaign evidence"
        )
    validate_catalog(catalog)
    if artifact.get("catalog_digest") != catalog_digest(catalog):
        raise ArtifactValidationError(
            "catalog digest mismatch: artifact was produced from a different catalog"
        )

    summary = artifact.get("summary")
    if summary is not None and not isinstance(summary, dict):
        raise ArtifactValidationError("artifact summary is not an object")
    baseline = artifact.get("baseline")
    if not isinstance(baseline, dict) or not baseline.get("source_digest"):
        raise ArtifactValidationError(
            "baseline identity (source_digest, plus commit/tree for git) is required"
        )
    if baseline.get("source") == "git" and not (
        baseline.get("commit_sha") and baseline.get("tree_sha")
    ):
        raise ArtifactValidationError("git baseline identity requires commit_sha and tree_sha")
    if expected_commit_sha is not None and baseline.get("commit_sha") != expected_commit_sha:
        raise ArtifactValidationError(
            f"baseline commit {baseline.get('commit_sha')} is not the expected revision "
            f"{expected_commit_sha}: results from another revision are inadmissible"
        )

    mutants = artifact.get("mutants")
    if not isinstance(mutants, list) or not mutants:
        raise ArtifactValidationError("mutants list is missing or empty")
    for position, entry in enumerate(mutants):
        if not isinstance(entry, dict):
            raise ArtifactValidationError(
                f"mutants[{position}] is not an object: {type(entry).__name__}"
            )
        for field in ("patch", "exercise", "baseline_result", "mutant_result"):
            value = entry.get(field)
            if value is not None and not isinstance(value, dict):
                raise ArtifactValidationError(
                    f"mutants[{position}].{field} is not an object: {type(value).__name__}"
                )
        sanity = entry.get("workspace_sanity")
        if sanity is not None and not isinstance(sanity, dict):
            raise ArtifactValidationError(f"mutants[{position}].workspace_sanity is not an object")

    specs = _spec_by_id(catalog)
    seen: set[str] = set()
    killed: set[str] = set()
    problems: list[str] = []
    for record in mutants:
        mutant_id = record.get("id")
        if mutant_id in seen:
            raise ArtifactValidationError(f"duplicate mutant id {mutant_id!r}")
        seen.add(mutant_id)
        spec = specs.get(mutant_id)
        if spec is None:
            raise ArtifactValidationError(f"{mutant_id}: record has no catalog entry")
        if record.get("record_digest") != _record_digest(record):
            raise ArtifactValidationError(
                f"{mutant_id}: record integrity digest mismatch (tampered artifact)"
            )
        problems_before_record = len(problems)
        # Catalog correspondence.
        for field in ("file", "detecting_test", "detecting_assertion", "title", "family"):
            if record.get(field) != getattr(spec, field):
                problems.append(f"{mutant_id}: {field} does not match the catalog entry")
        patch = record.get("patch") or {}
        if patch.get("applied") is not True:
            problems.append(f"{mutant_id}: mutation was not applied")
            continue
        if patch.get("find_sha256") != _sha256_bytes(spec.find.encode("utf-8")):
            problems.append(f"{mutant_id}: find digest does not match the catalog snippet")
        if spec.replace:
            expected_replace_digest = _sha256_bytes(spec.replace.encode("utf-8"))
            if patch.get("replace_sha256") != expected_replace_digest:
                problems.append(f"{mutant_id}: replace digest does not match the catalog snippet")
        exercise = record.get("exercise") or {}
        # Deletion mutants (replace == "") have no snippet to look for: the
        # exercise proof is the changed bytes, not a replacement marker.
        mutated_expected = (
            True if spec.replace else exercise.get("file_changed_vs_baseline") is True
        )
        if not (
            exercise.get("baseline_snippet_absent") is True
            and exercise.get("file_changed_vs_baseline") is True
            and exercise.get("mutated_snippet_present") is mutated_expected
        ):
            problems.append(f"{mutant_id}: proof-of-exercise is missing or contradictory")
            continue
        sanity = record.get("workspace_sanity") or {}
        if (
            not isinstance(sanity, dict)
            or not sanity
            or not all(
                isinstance(entry, dict) and entry.get("module_resolves_inside_workspace") is True
                for entry in sanity.values()
            )
        ):
            problems.append(f"{mutant_id}: workspace did not provide the exercised module")
            continue
        baseline_result = record.get("baseline_result") or {}
        if baseline_result.get("passed") is not True or baseline_result.get("exit_code") != 0:
            problems.append(f"{mutant_id}: baseline run did not pass cleanly")
        mutant_result = record.get("mutant_result") or {}
        outcome = mutant_result.get("outcome")
        exit_code = mutant_result.get("exit_code")
        failing_assertion = mutant_result.get("failing_assertion")
        if not isinstance(failing_assertion, str):
            problems.append(
                f"{mutant_id}: failing_assertion must be a string, got {failing_assertion!r}"
            )
            continue
        if mutant_result.get("visibility") is not None and not isinstance(
            mutant_result.get("visibility"), str
        ):
            problems.append(f"{mutant_id}: visibility must be a string")
            continue
        if outcome == OUTCOME_KILLED:
            if exit_code != 1:
                problems.append(f"{mutant_id}: KILLED outcome contradicts exit code {exit_code!r}")
            # The runner's classifier only emits KILLED with a recorded
            # assertion/failure line; require it here as well.
            if not failing_assertion.strip():
                problems.append(f"{mutant_id}: KILLED outcome without a recorded failing assertion")
            failed_nodes_raw = mutant_result.get("failed_nodes") or []
            failed_nodes_usable = (
                isinstance(failed_nodes_raw, list)
                and bool(failed_nodes_raw)
                and all(
                    isinstance(node, str) and _node_matches(node, spec.detecting_test)
                    for node in failed_nodes_raw
                )
            )
            if not failed_nodes_usable:
                problems.append(
                    f"{mutant_id}: KILLED outcome without failing string reports for the "
                    "detecting test"
                )
                # Normalize so later reconciliation cannot raise on malformed types.
                failed_nodes = []
            else:
                failed_nodes = failed_nodes_raw
            if mutant_result.get("visibility") != "OK":
                problems.append(
                    f"{mutant_id}: KILLED outcome without in-process visibility of the "
                    "mutated source"
                )
            call_failures = mutant_result.get("call_phase_failures")
            if not isinstance(call_failures, int) or isinstance(call_failures, bool):
                problems.append(
                    f"{mutant_id}: call_phase_failures must be an integer, got {call_failures!r}"
                )
            elif call_failures < 1:
                problems.append(
                    f"{mutant_id}: KILLED outcome without a call-phase failure of the "
                    "detecting test"
                )
            setup_teardown = mutant_result.get("setup_teardown_failures")
            if not isinstance(setup_teardown, int) or isinstance(setup_teardown, bool):
                problems.append(
                    f"{mutant_id}: setup_teardown_failures must be an integer, got "
                    f"{setup_teardown!r}"
                )
            elif setup_teardown != 0:
                problems.append(
                    f"{mutant_id}: fixture/teardown failures ({setup_teardown!r}) contradict "
                    "a substantive kill"
                )
            # The captured structured reports must themselves reclassify as a
            # substantive kill — evidence and verdict must agree.
            dump = mutant_result.get("visibility_dump")
            if not isinstance(dump, dict):
                problems.append(f"{mutant_id}: visibility dump is missing or malformed")
            else:
                if dump.get("workspace_origin_ok") is not True:
                    problems.append(f"{mutant_id}: visibility dump contradicts workspace origin")
                if dump.get("mutated_source_visible") is not True:
                    problems.append(
                        f"{mutant_id}: visibility dump contradicts mutated-source visibility"
                    )
                loaded_file = dump.get("loaded_module_file")
                workspace_path = dump.get("workspace_path")
                expected_module_resolved = None
                loaded_resolved = None
                if isinstance(workspace_path, str) and workspace_path:
                    try:
                        expected_module_resolved = Path(workspace_path, spec.file).resolve()
                    except (OSError, ValueError):
                        expected_module_resolved = None
                if isinstance(loaded_file, str) and loaded_file:
                    try:
                        loaded_resolved = Path(loaded_file).resolve()
                    except (OSError, ValueError):
                        loaded_resolved = None
                if (
                    loaded_resolved is None
                    or not isinstance(workspace_path, str)
                    or not workspace_path
                    or not _resolved_inside(loaded_file, workspace_path)
                    or expected_module_resolved is None
                    or loaded_resolved != expected_module_resolved
                ):
                    problems.append(
                        f"{mutant_id}: loaded module does not correspond to the mutated "
                        f"catalog file {spec.file!r}"
                    )
                reports = dump.get("reports")
                if not isinstance(reports, list) or not reports:
                    problems.append(
                        f"{mutant_id}: structured reports are missing from the visibility dump"
                    )
                else:
                    malformed_reports = [
                        r
                        for r in reports
                        if not isinstance(r, dict)
                        or not isinstance(r.get("nodeid"), str)
                        or not isinstance(r.get("longrepr_head"), str)
                        or r.get("when") not in ("setup", "call", "teardown")
                        or r.get("outcome") not in ("passed", "failed", "skipped")
                        or (
                            r.get("outcome") == "failed"
                            and not isinstance(r.get("exception_type"), str)
                        )
                    ]
                    if malformed_reports:
                        problems.append(
                            f"{mutant_id}: malformed structured reports in the visibility dump"
                        )
                    else:
                        recomputed = _classify_from_reports(exit_code, reports, spec)
                        if recomputed != OUTCOME_KILLED:
                            problems.append(
                                f"{mutant_id}: structured reports reclassify the mutant as "
                                f"{recomputed!r}, contradicting the KILLED outcome"
                            )
                        report_call_failures = [
                            r
                            for r in reports
                            if r.get("when") == "call" and r.get("outcome") == "failed"
                        ]
                        if len(report_call_failures) != call_failures:
                            problems.append(
                                f"{mutant_id}: call_phase_failures {call_failures!r} disagrees "
                                f"with {len(report_call_failures)} captured call-phase failures"
                            )
                        report_failed_nodes = sorted({r["nodeid"] for r in report_call_failures})
                        if sorted(failed_nodes) != report_failed_nodes:
                            problems.append(
                                f"{mutant_id}: failed_nodes {sorted(failed_nodes)} do not match "
                                f"the captured failures {report_failed_nodes}"
                            )
                        report_setup = [
                            r
                            for r in reports
                            if r.get("when") in ("setup", "teardown")
                            and r.get("outcome") != "passed"
                        ]
                        if len(report_setup) != (setup_teardown or 0):
                            problems.append(
                                f"{mutant_id}: setup_teardown_failures {setup_teardown!r} "
                                f"disagrees with {len(report_setup)} captured non-passed "
                                "setup/teardown reports"
                            )
                        # Successful setup/teardown must exist for the exact
                        # CONCRETE failing node, with exactly one report per
                        # phase. Reports from sibling parametrized nodes cannot
                        # be combined, and contradictory phases for one node
                        # disqualify the kill.
                        report_call_failures_nodes = report_call_failures and [
                            r.get("nodeid") for r in report_call_failures
                        ]
                        if report_call_failures_nodes:
                            concrete_node = report_call_failures[0].get("nodeid")
                            same_node_reports = [
                                r for r in reports if r.get("nodeid") == concrete_node
                            ]
                            phases_seen: dict[str, list[str]] = {}
                            for report_row in same_node_reports:
                                phases_seen.setdefault(report_row.get("when"), []).append(
                                    report_row.get("outcome")
                                )
                            if any(len(outcomes) != 1 for outcomes in phases_seen.values()):
                                problems.append(
                                    f"{mutant_id}: duplicate phase reports for the detecting "
                                    f"test: {phases_seen!r}"
                                )
                            elif (
                                not (
                                    len(phases_seen.get("call", [])) == 1
                                    and phases_seen["call"][0] == "failed"
                                )
                                or not (
                                    len(phases_seen.get("setup", [])) == 1
                                    and phases_seen["setup"][0] == "passed"
                                )
                                or not (
                                    len(phases_seen.get("teardown", [])) == 1
                                    and phases_seen["teardown"][0] == "passed"
                                )
                            ):
                                problems.append(
                                    f"{mutant_id}: detecting-test telemetry is not a consistent "
                                    f"setup/call/teardown sequence: {phases_seen!r}"
                                )
                            if len(report_call_failures_nodes) != 1:
                                problems.append(
                                    f"{mutant_id}: call-phase failures span multiple concrete "
                                    f"nodes: {report_call_failures_nodes!r}"
                                )
                            # Single-concrete-node policy: EVERY structured report
                            # must belong to the concrete failing nodeid — reports
                            # from sibling parametrizations are foreign evidence.
                            foreign = sorted(
                                {
                                    r.get("nodeid")
                                    for r in reports
                                    if r.get("nodeid") != concrete_node
                                }
                            )
                            if foreign:
                                problems.append(
                                    f"{mutant_id}: structured reports contain foreign node "
                                    f"identities: {foreign!r}"
                                )
            # Kill accounting: only records that introduced no semantic
            # problems of their own count as substantiated kills.
            if len(problems) == problems_before_record:
                killed.add(mutant_id)
        elif outcome == OUTCOME_SURVIVED:
            # Documented rule: only a surviving MANDATORY mutant invalidates
            # the verdict. Optional mutants (e.g. M13) may survive, but only
            # with a CONSISTENT successful execution record: survivor evidence
            # that still carries detecting failures is contradictory and is not
            # admissible for any mutant.
            if mutant_id in MANDATORY_MUTANT_IDS:
                problems.append(f"{mutant_id}: outcome {outcome!r} is not a substantive kill")
            if exit_code != 0:
                problems.append(
                    f"{mutant_id}: SURVIVED outcome contradicts exit code {exit_code!r}"
                )
            if mutant_result.get("failing_assertion"):
                problems.append(f"{mutant_id}: SURVIVED record carries a failing assertion")
            failed_nodes_raw = mutant_result.get("failed_nodes")
            if not isinstance(failed_nodes_raw, list | tuple):
                problems.append(
                    f"{mutant_id}: SURVIVED record needs a failed_nodes list, "
                    f"got {failed_nodes_raw!r}"
                )
            elif failed_nodes_raw:
                problems.append(f"{mutant_id}: SURVIVED record carries failed nodes")
            call_failures = mutant_result.get("call_phase_failures")
            if not isinstance(call_failures, int) or isinstance(call_failures, bool):
                problems.append(
                    f"{mutant_id}: SURVIVED record needs an integer call_phase_failures, "
                    f"got {call_failures!r}"
                )
            elif call_failures != 0:
                problems.append(f"{mutant_id}: SURVIVED record carries call-phase failures")
            setup_teardown = mutant_result.get("setup_teardown_failures")
            if not isinstance(setup_teardown, int) or isinstance(setup_teardown, bool):
                problems.append(
                    f"{mutant_id}: SURVIVED record needs an integer "
                    f"setup_teardown_failures, got {setup_teardown!r}"
                )
            elif setup_teardown != 0:
                problems.append(f"{mutant_id}: SURVIVED record carries setup/teardown failures")
            if mutant_result.get("visibility") != "OK":
                problems.append(
                    f"{mutant_id}: SURVIVED outcome without in-process visibility of the "
                    "mutated source"
                )
            # Structured evidence must agree with the survivor verdict: the dump
            # proves the detection ran in the mutated workspace and its reports
            # reclassify as SURVIVED (no failed or skipped phase).
            dump = mutant_result.get("visibility_dump")
            if not isinstance(dump, dict):
                problems.append(f"{mutant_id}: visibility dump is missing or malformed")
                continue
            if dump.get("workspace_origin_ok") is not True:
                problems.append(f"{mutant_id}: visibility dump contradicts workspace origin")
            if dump.get("mutated_source_visible") is not True:
                problems.append(
                    f"{mutant_id}: visibility dump contradicts mutated-source visibility"
                )
            dump_workspace = dump.get("workspace_path")
            dump_loaded = dump.get("loaded_module_file")
            if (
                not isinstance(dump_workspace, str)
                or not dump_workspace
                or not isinstance(dump_loaded, str)
                or not _resolved_inside(dump_loaded, dump_workspace)
                or Path(dump_loaded).resolve() != Path(dump_workspace, spec.file).resolve()
            ):
                problems.append(
                    f"{mutant_id}: SURVIVED loaded module does not correspond to the "
                    f"catalog file {spec.file!r}"
                )
            reports = dump.get("reports")
            if not isinstance(reports, list) or not reports:
                problems.append(
                    f"{mutant_id}: SURVIVED record lacks structured reports; the "
                    "detecting test never ran in the mutated workspace"
                )
            else:
                malformed = [
                    r
                    for r in reports
                    if not isinstance(r, dict)
                    or not isinstance(r.get("nodeid"), str)
                    or not isinstance(r.get("longrepr_head"), str)
                    or r.get("when") not in ("setup", "call", "teardown")
                    or r.get("outcome") not in ("passed", "failed", "skipped")
                ]
                if malformed:
                    problems.append(f"{mutant_id}: malformed structured reports")
                else:
                    detecting_pass = [
                        r
                        for r in reports
                        if r.get("when") == "call"
                        and r.get("outcome") == "passed"
                        and _node_matches(r.get("nodeid", ""), spec.detecting_test)
                    ]
                    if not detecting_pass:
                        problems.append(
                            f"{mutant_id}: SURVIVED record without a passed run of the "
                            "detecting test in the mutated workspace"
                        )
                    # The production plugin only records reports for the
                    # detecting node; a dump carrying foreign identities cannot
                    # be its output.
                    foreign_reports = sorted(
                        {
                            r.get("nodeid", "")
                            for r in reports
                            if not _node_matches(r.get("nodeid", ""), spec.detecting_test)
                        }
                    )
                    if foreign_reports:
                        problems.append(
                            f"{mutant_id}: SURVIVED record contains foreign structured "
                            f"report identities: {foreign_reports!r}"
                        )
                    if any(r.get("outcome") != "passed" for r in reports):
                        problems.append(
                            f"{mutant_id}: SURVIVED record carries non-passed structured reports"
                        )
                    recomputed = _classify_from_reports(0, reports, spec)
                    if recomputed != OUTCOME_SURVIVED:
                        problems.append(
                            f"{mutant_id}: structured reports reclassify the mutant as "
                            f"{recomputed!r}, contradicting the SURVIVED outcome"
                        )
        elif outcome in {OUTCOME_INVALID, OUTCOME_INFRASTRUCTURE}:
            # Recorded failure evidence may stay in the artifact for
            # diagnostics, but it can never produce a COMPLETE campaign — for
            # mandatory and optional mutants alike.
            problems.append(
                f"{mutant_id}: outcome {outcome!r} is recorded failure evidence, "
                "not admissible campaign evidence"
            )
        else:
            # NOT_RUN, missing, null or unknown outcomes are never admissible
            # evidence for any mutant, optional included.
            problems.append(f"{mutant_id}: outcome {outcome!r} is not a recorded campaign result")
    missing = [mid for mid in MANDATORY_MUTANT_IDS if mid not in seen]
    if missing:
        raise ArtifactValidationError(f"incomplete catalog: missing mandatory mutants {missing}")
    # Every catalog entry must be accounted for, including additional mutants.
    all_catalog_ids = {spec.mutant_id for spec in catalog}
    unaccounted = sorted(all_catalog_ids - seen)
    if unaccounted:
        raise ArtifactValidationError(f"incomplete catalog: unaccounted mutants {unaccounted}")

    mandatory = set(MANDATORY_MUTANT_IDS)
    cleanup = artifact.get("summary") or {}
    cleanup_ok = (
        cleanup.get("cleanup_ok") is True
        and cleanup.get("main_tree_unchanged") is True
        and cleanup.get("workspace_removed") is True
    )
    if not cleanup_ok:
        problems.append("cleanup or shared-tree verification was not successful")
    if cleanup.get("abort_note"):
        problems.append("campaign aborted early")
    verdict = (
        "COMPLETE"
        if not problems and mandatory <= killed and cleanup_ok and not cleanup.get("abort_note")
        else "FAILED"
    )
    reported = (artifact.get("summary") or {}).get("verdict")
    if reported is not None and reported != verdict:
        raise ArtifactValidationError(
            f"reported verdict {reported!r} disagrees with the recomputed verdict {verdict!r}"
        )
    return {
        "verdict": verdict,
        "mandatory_killed": len(mandatory & killed),
        "mandatory_total": len(mandatory),
        "problems": problems,
    }
