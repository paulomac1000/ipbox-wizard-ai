#!/usr/bin/env python3
"""Revalidate cassette-derived metadata offline without touching recorded identity.

Recording provenance (recorded request spec, transport payload, raw response
identity, timestamp, cost, provider metadata) is immutable. This CLI only
rewrites the *derived* validation block and the derived ``parsed_response``.

If the current request no longer matches the recorded request, the cassette is
explicitly downgraded to ``historical-only`` (or rejected as ``incompatible``).
It is never relabelled with a request identity the model never received.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, model_slug  # noqa: E402
from tests.llm.oracle import validate_scenario  # noqa: E402
from tests.llm.runner import LLMTestRunner  # noqa: E402
from tests.llm.vcr.cassette import Cassette, CassetteManifest  # noqa: E402
from tests.llm.vcr.config import VCRConfig  # noqa: E402
from tests.llm.vcr.fingerprint import compute_fingerprint  # noqa: E402
from tests.llm.vcr.provenance import (  # noqa: E402
    VALIDATOR_IDENTITY,
    Compatibility,
    ValidationRecord,
    classify_compatibility,
    transport_identity,
)
from tests.llm.vcr.publication import (  # noqa: E402
    GenerationError,
    GenerationInvalidError,
    atomic_write_text,
    collection_completeness,
    compute_collection_digest,
    coordination_root_for,
    discard_candidate_view,
    new_op_id,
    promote,
    read_generation,
    stage_candidate_view,
)

SCENARIO_ROOT = ROOT / "tests/llm/scenarios"

# Recorded fields that offline refresh must never modify.
IMMUTABLE_RECORDED_FIELDS = (
    "recorded_at",
    "cost",
    "request_id",
    "requested_model",
    "returned_model",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "finish_reason",
    "native_finish_reason",
    "system_fingerprint",
    "recording_duration_seconds",
)


def _materially_equal(left: Cassette, right: Cassette) -> bool:
    """Compare derived metadata while ignoring the validation timestamp."""
    left_mapping = left.to_mapping()
    right_mapping = right.to_mapping()
    for mapping in (left_mapping, right_mapping):
        validation = mapping.get("validation")
        if isinstance(validation, dict):
            validation.pop("validated_at", None)
    return left_mapping == right_mapping


class RefreshContractError(RuntimeError):
    """Raised when refresh would violate immutable recording provenance."""


def _assert_recorded_identity_unchanged(before: Cassette, after: Cassette) -> None:
    if before.response != after.response:
        raise RefreshContractError("refresh attempted to change the recorded raw response")
    if before.recording != after.recording:
        raise RefreshContractError("refresh attempted to change recording provenance")
    for field_name in IMMUTABLE_RECORDED_FIELDS:
        if getattr(before.meta, field_name) != getattr(after.meta, field_name):
            raise RefreshContractError(
                f"refresh attempted to change recorded metadata field {field_name}"
            )


def refresh_model(
    model: str,
    *,
    write: bool,
    cassette_root: str | Path | None = None,
    staged_root: Path | None = None,
) -> dict[str, int]:
    """Revalidate one model's derived metadata.

    Without ``write`` the accepted collection is only read (dry run). With
    ``write`` a staged copy of the model generation is refreshed: the accepted
    root is never mutated directly (#14).
    """
    if write and staged_root is None:
        raise RefreshContractError(
            "write=True requires a staged candidate root; call through main()"
        )
    effective_root = resolve_cassette_root(cassette_root)
    process_root = staged_root if write else effective_root
    os.environ.update(
        {
            "LLM_PROVIDER": "openrouter",
            "LLM_MODEL": model,
            "VCR_MODE": "playback",
            "VCR_CASSETTES_ROOT": str(process_root),
            "IPBOX_CODE_REVISION": f"engine:{engine_source_hash(ROOT)}",
        }
    )
    config = VCRConfig()
    runner = LLMTestRunner(None)
    manifest = CassetteManifest(model=model)
    algorithm = (ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8")
    expected_ids: set[str] = set()
    counts = {"validated": 0, "exact": 0, "historical": 0, "changed": 0}
    incompatible: list[str] = []

    # Inventory and identity checks always run against the accepted bytes so
    # an inconsistent base is refused before anything is staged.
    accepted_config_root = effective_root
    for scenario_path in sorted(SCENARIO_ROOT.glob("*.yaml")):
        scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        validate_scenario(scenario)
        scenario_id = str(scenario["meta"]["id"])
        expected_ids.add(scenario_id)
        accepted_path = accepted_config_root / model_slug(model) / f"{scenario_id}.yaml"
        if not accepted_path.exists():
            raise FileNotFoundError(f"{model}: missing cassette {scenario_id}")

    for scenario_path in sorted(SCENARIO_ROOT.glob("*.yaml")):
        scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        validate_scenario(scenario)
        scenario_id = str(scenario["meta"]["id"])
        cassette_path = config.cassette_path(scenario_id)
        cassette = Cassette.load(cassette_path)
        if cassette.meta.requested_model != model or cassette.meta.returned_model != model:
            raise ValueError(f"{model}/{scenario_id}: model identity mismatch")

        previous_meta = cassette.parsed_response.get("calculation_meta") or {}
        calculated_at = previous_meta.get("calculated_at") or cassette.meta.recorded_at
        os.environ["IPBOX_CALCULATED_AT"] = str(calculated_at)
        prompt = runner.build_prompt(algorithm, scenario)
        request = runner.request_spec(prompt, config)
        current_spec_hash = request.request_hash()
        current_transport_hash = transport_identity(request.api_payload())
        compatibility = classify_compatibility(
            cassette.recording.spec_hash,
            current_spec_hash,
            cassette.recording.transport_payload_hash,
            current_transport_hash,
        )
        if compatibility is Compatibility.INCOMPATIBLE:
            incompatible.append(scenario_id)
            continue

        parsed = runner.validate_semantics(cassette.response, scenario)
        engine_hash = parsed["calculation_meta"]["engine_source_hash"]
        validation = ValidationRecord(
            spec_hash=current_spec_hash,
            transport_payload_hash=current_transport_hash,
            engine_source_hash=engine_hash,
            fingerprint=compute_fingerprint(scenario_path, current_spec_hash),
            compatibility=compatibility,
            validated_at=datetime.now(UTC).isoformat(),
            validator=VALIDATOR_IDENTITY,
        )
        refreshed = replace(cassette, validation=validation, parsed_response=parsed)
        _assert_recorded_identity_unchanged(cassette, refreshed)
        manifest.update(refreshed, cassette_path.name)
        counts["validated"] += 1
        if compatibility is Compatibility.EXACT_REQUEST:
            counts["exact"] += 1
        else:
            counts["historical"] += 1
        if not _materially_equal(refreshed, cassette):
            counts["changed"] += 1
        if write and not _materially_equal(refreshed, cassette):
            # Material change only: a validated_at-only difference never
            # rewrites bytes and never creates a needless generation (#14).
            refreshed.save(cassette_path)

    actual_ids = {
        path.stem for path in config.model_directory.glob("*.yaml") if path.name != "_manifest.yaml"
    }
    if actual_ids != expected_ids:
        missing = sorted(expected_ids - actual_ids)
        extra = sorted(actual_ids - expected_ids)
        raise ValueError(f"{model}: cassette set mismatch; missing={missing}, extra={extra}")
    if incompatible:
        raise RefreshContractError(
            f"{model}: contradictory recorded/current request identity for "
            f"{sorted(incompatible)}; refusing to refresh"
        )
    if write:
        accepted_manifest = CassetteManifest.load(
            accepted_config_root / model_slug(model) / "_manifest.yaml", model
        )
        if manifest.entries != accepted_manifest.entries:
            manifest.save(config.manifest_path)
        # When entries are unchanged the seeded staged manifest (an exact copy
        # of the accepted manifest) stays in place: a no-op never creates a
        # new generation and never rewrites material bytes.
    print(
        f"{model}: validated={counts['validated']}, exact={counts['exact']}, "
        f"historical_only={counts['historical']}, changed={counts['changed']}, "
        f"write={write}, cassette_root={process_root}"
    )
    return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--model")
    group.add_argument("--all-models", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument(
        "--cassette-root",
        help="Override VCR_CASSETTES_ROOT for this refresh run.",
    )
    args = parser.parse_args()
    try:
        cassette_root = resolve_cassette_root(args.cassette_root)
    except ValueError as exc:
        parser.error(str(exc))
    models = BENCHMARK_MODELS if args.all_models else (args.model,)
    try:
        totals = refresh_models_with_publication(
            models, cassette_root, all_models=args.all_models, write=args.write
        )
    except RefreshContractError as exc:
        print(f"refresh refused: {exc}", file=sys.stderr)
        return 1
    except GenerationError as exc:
        print(
            f"publication refused ({type(exc).__name__}): {exc}\n"
            "Accepted collection unchanged; staged candidates kept. Inspect "
            "scripts/vcr_publication.py status / recover.",
            file=sys.stderr,
        )
        return 1
    print(
        "Total: validated={validated}, exact_request={exact}, "
        "historical_only={historical}, changed={changed}".format(**totals)
    )
    return 0


def refresh_models_with_publication(
    models: tuple[str, ...],
    cassette_root: Path,
    *,
    all_models: bool,
    write: bool = True,
) -> dict[str, int]:
    """Refresh derived metadata for ``models`` and publish one generation.

    Shared by the CLI and tests: staging seed, per-model refresh, canonical
    candidate validation and a single recoverable promotion (#14). Raises
    RefreshContractError for refused refreshes and GenerationError for refused
    publications; the accepted collection stays unchanged in both cases.
    """
    totals = {"validated": 0, "exact": 0, "historical": 0, "changed": 0}
    coordination = coordination_root_for(cassette_root)
    staged_root: Path | None = None
    if write:
        staged_root = coordination / "staging" / "refresh" / new_op_id()
        staged_root.mkdir(parents=True, exist_ok=True)
        # The staged refresh is bound to the accepted generation it seeded
        # from: a concurrent promotion between seeding and publication is a
        # stale candidate, never a silent revert of the newer generation.
        atomic_write_text(
            coordination / "staging" / "refresh" / f"{staged_root.name}.base.json",
            json.dumps(
                {"base_generation_id": _current_base_id(cassette_root)},
                sort_keys=True,
            )
            + "\n",
        )
        # Seed each staged model dir as an exact copy of the accepted bytes.
        for model in models:
            accepted_dir = cassette_root / model_slug(model)
            staged_dir = staged_root / model_slug(model)
            staged_dir.mkdir(parents=True, exist_ok=True)
            if accepted_dir.is_dir():
                shutil.copytree(accepted_dir, staged_dir, dirs_exist_ok=True)
    for model in models:
        counts = refresh_model(
            model,
            write=write,
            cassette_root=cassette_root,
            staged_root=staged_root,
        )
        for key in totals:
            totals[key] += counts[key]
    if write and staged_root is not None:
        _publish_refresh(cassette_root, coordination, staged_root, models, all_models=all_models)
        # Cleanup only after a successful promotion; refused publications keep
        # the staged candidates for inspection.
        shutil.rmtree(staged_root, ignore_errors=True)
        (coordination / "staging" / "refresh" / f"{staged_root.name}.base.json").unlink(
            missing_ok=True
        )
    return totals


def _current_base_id(cassette_root: Path) -> str | None:
    try:
        base = read_generation(cassette_root)
    except GenerationInvalidError:
        return None
    return base.generation_id if base is not None else None


_HISTORICAL_ADMISSION_SIGNATURES = (
    "does not match the exact current request",
    "does not match the current payload",
    "historical-only; not an exact-request recording",
)


def _structural_candidate_errors(model: str, view: Path) -> list[str]:
    """Return candidate errors minus expected historical-only admission errors.

    Structural problems (missing/orphan material, manifest inconsistency,
    stale fingerprint/engine hash, tampered identity) still refuse the
    publication; a refreshed historical-only recording does not.
    """
    errors = validate_model(model, cassette_root=str(view))
    return [
        error
        for error in errors
        if not any(signature in error for signature in _HISTORICAL_ADMISSION_SIGNATURES)
    ]


def _publish_refresh(
    cassette_root: Path,
    coordination: Path,
    staged_root: Path,
    models: tuple[str, ...],
    *,
    all_models: bool,
) -> None:
    """Validate the merged candidate view and promote one logical generation."""
    scenario_ids = {
        str((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("meta", {}).get("id"))
        for path in sorted(SCENARIO_ROOT.glob("*.yaml"))
    }
    base_file = coordination / "staging" / "refresh" / f"{staged_root.name}.base.json"
    recorded_base: str | None = None
    if base_file.exists():
        payload = json.loads(base_file.read_text(encoding="utf-8"))
        recorded_base = payload.get("base_generation_id") or None
    current_base = _current_base_id(cassette_root)
    if recorded_base is not None and recorded_base != current_base:
        raise GenerationError(
            f"staged refresh was seeded from generation {recorded_base[:12]} but the "
            f"accepted generation is now {current_base[:12] if current_base else None}; "
            "rerun the refresh against the new base"
        )
    overlays = {model_slug(model): staged_root / model_slug(model) for model in models}
    op = new_op_id()
    view = stage_candidate_view(cassette_root, coordination, op, overlays)
    try:
        digest = compute_collection_digest(view)
        # The no-op decision uses the RECORDED base only: the sidecar binds
        # this refresh to one generation, and promote's stale-base check
        # refuses if the accepted generation has moved since seeding.
        base = read_generation(cassette_root) if recorded_base is not None else None
        if base is not None and base.collection_digest == digest:
            # True no-op: the candidate view is byte-identical to the
            # recorded base generation, whose marker still matches the live
            # tree (verified below). No needless generation, no rewrite.
            from tests.llm.vcr.publication import verify_generation

            verify_generation(cassette_root)
            print(f"no-op: collection unchanged ({digest[:12]})")
            return
        # Canonical validation of every refreshed model inside the merged view.
        # A historical-only refresh result is a legitimate, explicitly marked
        # outcome (docs/testing.md §4): the exact-request admission errors are
        # separated from structural errors — the release gate still refuses a
        # historical-only baseline, but metadata publication may proceed.
        for model in models:
            errors = _structural_candidate_errors(model, view)
            if errors:
                raise RefreshContractError(
                    f"staged candidate rejected by canonical validation for {model}: "
                    + "; ".join(errors[:5])
                )
        models_present = tuple(sorted(path.name for path in view.iterdir() if path.is_dir()))
        required_slugs = tuple(model_slug(model) for model in BENCHMARK_MODELS)
        complete = collection_completeness(view, required_slugs, scenario_ids)
        kind = "WHOLE_MATRIX" if all_models else "SINGLE_MODEL"
        if recorded_base is None:
            kind = "FIRST"
        receipt = promote(
            view,
            cassette_root,
            coordination,
            publication_kind=kind,
            complete=complete,
            engine_source_hash=engine_source_hash(ROOT),
            models=models_present,
            required_scenarios=len(scenario_ids),
            validated_digest=digest,
            base_generation_id=recorded_base,
            op_id=op,
        )
    finally:
        discard_candidate_view(view)
    print(
        f"published generation {receipt.generation_id[:12]} "
        f"(kind={receipt.publication_kind}, complete={receipt.complete}, "
        f"base={receipt.base_generation_id[:12] if receipt.base_generation_id else None}, "
        f"receipt={receipt.receipt_path})"
    )


if __name__ == "__main__":
    raise SystemExit(main())
