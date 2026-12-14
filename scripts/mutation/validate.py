"""Fail-closed validator for mutation-campaign artifacts.

The validator recomputes everything it can: catalog digest, per-record
integrity digests, mandatory-mutant completeness and the verdict derivation.
It never trusts the artifact's own summary fields.

Rejected inputs include: artifacts from another baseline revision, tampered
records, duplicate mutant ids, incomplete catalogs, survivor verdicts claimed
as complete, and anything that is not a campaign artifact (for example plain
unit-test results) - an ordinary test runner cannot fake a campaign.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .catalog import MANDATORY_MUTANT_IDS, MutantSpec, catalog_digest, validate_catalog
from .runner import SCHEMA_VERSION

OUTCOME_KILLED = "KILLED"


class ArtifactValidationError(ValueError):
    """The artifact is not an admissible mutation-campaign record."""


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _record_digest(record: dict[str, Any]) -> str:
    payload = {key: value for key, value in record.items() if key != "record_digest"}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def validate_artifact(
    artifact: dict[str, Any],
    catalog: tuple[MutantSpec, ...] = (),
    *,
    expected_commit_sha: str | None = None,
) -> dict[str, Any]:
    """Validate one campaign artifact and return the recomputed verdict fields."""
    if not isinstance(artifact, dict) or artifact.get("schema_version") != SCHEMA_VERSION:
        raise ArtifactValidationError(
            f"not a mutation campaign artifact (schema_version != {SCHEMA_VERSION!r}); "
            "ordinary unit-test results are never campaign evidence"
        )
    use_catalog = catalog if catalog else ()
    if use_catalog:
        validate_catalog(use_catalog)
        recorded = artifact.get("catalog_digest")
        if recorded != catalog_digest(use_catalog):
            raise ArtifactValidationError(
                "catalog digest mismatch: artifact was produced from a different catalog"
            )
    else:
        validate_catalog()
        if artifact.get("catalog_digest") != catalog_digest():
            raise ArtifactValidationError(
                "catalog digest mismatch: artifact was produced from a different catalog"
            )

    baseline = artifact.get("baseline")
    if (
        not isinstance(baseline, dict)
        or not baseline.get("commit_sha")
        or not baseline.get("tree_sha")
    ):
        raise ArtifactValidationError("baseline identity (commit_sha, tree_sha) is required")
    if expected_commit_sha is not None and baseline["commit_sha"] != expected_commit_sha:
        raise ArtifactValidationError(
            f"baseline commit {baseline['commit_sha']} is not the expected revision "
            f"{expected_commit_sha}: results from another revision are inadmissible"
        )

    mutants = artifact.get("mutants")
    if not isinstance(mutants, list) or not mutants:
        raise ArtifactValidationError("mutants list is missing or empty")

    seen: set[str] = set()
    killed: set[str] = set()
    problems: list[str] = []
    for record in mutants:
        mutant_id = record.get("id")
        if mutant_id in seen:
            raise ArtifactValidationError(f"duplicate mutant id {mutant_id!r}")
        seen.add(mutant_id)
        expected_digest = _record_digest(record)
        if record.get("record_digest") != expected_digest:
            raise ArtifactValidationError(
                f"{mutant_id}: record integrity digest mismatch (tampered artifact)"
            )
        if record.get("patch", {}).get("applied") is not True:
            problems.append(f"{mutant_id}: mutation was not applied")
            continue
        exercise = record.get("exercise")
        sanity = record.get("workspace_sanity")
        if not isinstance(exercise, dict) or not exercise.get("baseline_snippet_absent"):
            problems.append(f"{mutant_id}: proof-of-exercise is missing")
            continue
        if isinstance(sanity, dict) and not all(
            entry.get("module_resolves_inside_workspace") for entry in sanity.values()
        ):
            problems.append(f"{mutant_id}: workspace did not provide the exercised module")
            continue
        outcome = record.get("mutant_result", {}).get("outcome")
        if outcome == OUTCOME_KILLED:
            killed.add(mutant_id)
        else:
            problems.append(f"{mutant_id}: outcome {outcome!r} is not a substantive kill")

    missing = [mid for mid in MANDATORY_MUTANT_IDS if mid not in seen]
    if missing:
        raise ArtifactValidationError(f"incomplete catalog: missing mandatory mutants {missing}")

    mandatory = set(MANDATORY_MUTANT_IDS)
    verdict = "COMPLETE" if not problems and mandatory <= killed else "FAILED"
    reported = artifact.get("summary", {}).get("verdict")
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
