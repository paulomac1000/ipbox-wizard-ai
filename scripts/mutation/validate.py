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
from typing import Any

from .catalog import (
    MANDATORY_MUTANT_IDS,
    MUTANT_CATALOG,
    MutantSpec,
    catalog_digest,
    validate_catalog,
)
from .runner import (
    OUTCOME_KILLED,
    OUTCOME_NOT_RUN,
    OUTCOME_SURVIVED,
    SCHEMA_VERSION,
    _node_matches,
    _record_digest,
)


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
        if outcome == OUTCOME_KILLED:
            if exit_code != 1:
                problems.append(f"{mutant_id}: KILLED outcome contradicts exit code {exit_code!r}")
            # The runner's classifier only emits KILLED with a recorded
            # assertion/failure line; require it here as well.
            if not (mutant_result.get("failing_assertion") or "").strip():
                problems.append(f"{mutant_id}: KILLED outcome without a recorded failing assertion")
            failed_nodes = mutant_result.get("failed_nodes") or []
            if not failed_nodes or not any(
                _node_matches(node, spec.detecting_test) for node in failed_nodes
            ):
                problems.append(
                    f"{mutant_id}: KILLED outcome without a failing report for the detecting test"
                )
            if mutant_result.get("visibility") != "OK":
                problems.append(
                    f"{mutant_id}: KILLED outcome without in-process visibility of the "
                    "mutated source"
                )
            if (mutant_result.get("call_phase_failures") or 0) < 1:
                problems.append(
                    f"{mutant_id}: KILLED outcome without a call-phase failure of the "
                    "detecting test"
                )
            if (mutant_result.get("setup_teardown_failures") or 0) > 0:
                problems.append(
                    f"{mutant_id}: fixture/teardown failures contradict a substantive kill"
                )
            killed.add(mutant_id)
        elif outcome in {OUTCOME_SURVIVED, OUTCOME_NOT_RUN, None}:
            problems.append(f"{mutant_id}: outcome {outcome!r} is not a substantive kill")
        # INVALID and INFRASTRUCTURE_ERROR are recorded failures, not kills.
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
