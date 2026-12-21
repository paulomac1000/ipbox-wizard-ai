#!/usr/bin/env python3
"""Migrate legacy cassette/v1 recordings to the immutable cassette/v2 provenance contract.

Guarantees:
* recorded identity is bound to the committed historical value, never to a freshly
  derived one, and is required to equal the reconstruction evidence for that
  exact hash — possessing evidence about a different identity is rejected;
* the historical transport identity is never fabricated when the recorded request
  differs from the current request (that case fails closed);
* the raw response, ``recorded_at``, cost, ``request_id`` and provider metadata are
  preserved byte-for-byte;
* preparation and publication are separated across the WHOLE selected model set:
  every record of every selected model is built and validated in memory before a
  single file is written, so a failure anywhere leaves the tree untouched;
* a rerun over an already-migrated tree performs no writes (idempotent).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, model_slug  # noqa: E402
from tests.llm.oracle import validate_scenario  # noqa: E402
from tests.llm.runner import LLMTestRunner  # noqa: E402
from tests.llm.vcr.cassette import (  # noqa: E402
    CASSETTE_SCHEMA_VERSION,
    Cassette,
    CassetteManifest,
    CassetteMeta,
)
from tests.llm.vcr.config import VCRConfig  # noqa: E402
from tests.llm.vcr.fingerprint import compute_fingerprint  # noqa: E402
from tests.llm.vcr.provenance import (  # noqa: E402
    PAYLOAD_SOURCE_RECONSTRUCTED,
    PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT,
    VALIDATOR_IDENTITY,
    ProvenanceStatus,
    RecordingEvidence,
    RecordingProvenance,
    ValidationRecord,
    classify_compatibility,
    response_identity,
    transport_identity,
)
from tests.llm.vcr.publication import (  # noqa: E402
    GenerationInvalidError,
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
DEFAULT_AUDIT = ROOT / "tests/llm/vcr/provenance-evidence/legacy-reconstruction.json"
AUDIT_SCHEMA_VERSION = "legacy-provenance-audit/v1"
INVENTORY_SCHEMA_VERSION = "vcr-provenance-migration/v1"

V1_META_FIELDS = frozenset(
    {
        "scenario_id",
        "scenario_name",
        "provider",
        "requested_model",
        "returned_model",
        "fingerprint",
        "request_hash",
        "recorded_at",
        "request_id",
        "finish_reason",
        "native_finish_reason",
        "system_fingerprint",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "recording_duration_seconds",
    }
)

PRESERVED_FIELDS = (
    "scenario_id",
    "scenario_name",
    "provider",
    "requested_model",
    "returned_model",
    "recorded_at",
    "request_id",
    "finish_reason",
    "native_finish_reason",
    "system_fingerprint",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "recording_duration_seconds",
)


class MigrationError(RuntimeError):
    pass


@dataclass
class ModelPlan:
    model: str
    manifest: CassetteManifest
    manifest_path: Path
    pending: list[tuple[Path, Cassette]]
    records: list[dict[str, Any]]
    skipped: int


def load_audit(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise MigrationError(f"legacy provenance audit missing: {path}")
    audit = json.loads(path.read_text(encoding="utf-8"))
    if audit.get("schema_version") != AUDIT_SCHEMA_VERSION:
        raise MigrationError(f"unexpected audit schema {audit.get('schema_version')!r}")
    records = audit.get("records")
    if not isinstance(records, dict) or not records:
        raise MigrationError("legacy provenance audit has no records")
    recomputed = hashlib.sha256(
        json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if recomputed != audit.get("records_digest"):
        raise MigrationError("legacy provenance audit records_digest is inconsistent")
    return audit


@dataclass(frozen=True)
class QualifiedReconstruction:
    """The historical identity pair that qualifies one migrated recording."""

    earliest_commit: str
    spec_hash: str
    transport_payload_hash: str


def qualify_reconstruction(
    record: dict[str, Any],
    model: str,
    scenario_id: str,
    recorded_spec_hash: str,
) -> QualifiedReconstruction:
    """Return the historical spec+transport identity pair for THIS recorded hash.

    Evidence about a different request identity is never evidence for this
    cassette, and the record-level transport digest is only accepted when it is
    the digest of the same qualifying reconstruction entry. Both identities are
    therefore enforced as one historically qualified pair.
    """
    earliest = record.get("earliest_commit")
    if not isinstance(earliest, str) or len(earliest) != 40:
        raise MigrationError(f"{model}/{scenario_id}: no earliest-commit evidence")
    qualifying = next(
        (
            reconstruction
            for reconstruction in record.get("reconstructions") or []
            if reconstruction.get("commit") == earliest
            and reconstruction.get("matches") is True
            and reconstruction.get("committed_spec_hash") == recorded_spec_hash
        ),
        None,
    )
    if qualifying is None:
        raise MigrationError(
            f"{model}/{scenario_id}: recorded request hash is not bound to a qualifying "
            "reconstruction at its earliest commit"
        )
    transport = qualifying.get("historical_transport_payload_hash")
    if not _valid_digest(transport):
        raise MigrationError(
            f"{model}/{scenario_id}: qualifying reconstruction has no historical transport "
            "payload identity"
        )
    record_transport = record.get("historical_transport_payload_hash")
    if record_transport != transport:
        raise MigrationError(
            f"{model}/{scenario_id}: record-level historical transport identity disagrees "
            "with its qualifying reconstruction"
        )
    return QualifiedReconstruction(
        earliest_commit=earliest,
        spec_hash=recorded_spec_hash,
        transport_payload_hash=transport,
    )


def _load_v1(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise MigrationError(f"{path}: cassette must be a mapping")
    if data.get("schema") == CASSETTE_SCHEMA_VERSION:
        return data
    expected = {"meta", "response", "parsed_response"}
    if set(data) != expected:
        raise MigrationError(f"{path}: unexpected legacy fields {sorted(set(data) ^ expected)}")
    if set(data["meta"]) != V1_META_FIELDS:
        raise MigrationError(
            f"{path}: unexpected legacy meta fields {sorted(set(data['meta']) ^ V1_META_FIELDS)}"
        )
    return data


def _raw_response_digest(response: str) -> str:
    return hashlib.sha256(response.encode("utf-8")).hexdigest()


def _require_historical_response(
    record: dict[str, Any], response: str, model: str, scenario_id: str
) -> None:
    """Seal only a response that matches the committed historical bytes (CR: no guessing)."""
    expected = record.get("historical_response_sha256")
    if not isinstance(expected, str) or not _valid_digest(expected):
        raise MigrationError(f"{model}/{scenario_id}: audit has no historical response digest")
    if _raw_response_digest(response) != expected:
        raise MigrationError(
            f"{model}/{scenario_id}: raw response differs from the committed historical "
            "response; refusing to seal modified content"
        )


def _valid_digest(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def migrate_cassette(
    *,
    model: str,
    scenario_id: str,
    scenario: dict[str, Any],
    scenario_path: Path,
    response: str,
    legacy_meta: dict[str, Any],
    recorded_spec_hash: str,
    recorded_transport_hash: str,
    runner: LLMTestRunner,
    config: VCRConfig,
    algorithm: str,
    earliest_commit: str,
) -> Cassette:
    if not isinstance(response, str) or not response.strip():
        raise MigrationError(f"{model}/{scenario_id}: empty raw response")
    if not _valid_digest(recorded_spec_hash):
        raise MigrationError(f"{model}/{scenario_id}: malformed recorded request hash")

    calculated_at = (legacy_meta.get("recorded_at") or "").replace("+00:00", "Z")
    os.environ["IPBOX_CALCULATED_AT"] = str(calculated_at)
    request = runner.request_spec(runner.build_prompt(algorithm, scenario), config)
    current_spec_hash = request.request_hash()
    current_transport_hash = transport_identity(request.api_payload())

    # The recorded transport identity comes from the historical audit's own
    # reconstruction of that revision's payload, never from the current code.
    if not _valid_digest(recorded_transport_hash):
        raise MigrationError(
            f"{model}/{scenario_id}: no qualified historical transport payload identity"
        )

    parsed = runner.validate_semantics(response, scenario)
    engine_hash = parsed["calculation_meta"]["engine_source_hash"]

    meta = CassetteMeta(**{field: legacy_meta[field] for field in PRESERVED_FIELDS})
    recording = RecordingProvenance(
        spec_hash=recorded_spec_hash,
        transport_payload_hash=recorded_transport_hash,
        payload_identity_source=PAYLOAD_SOURCE_RECONSTRUCTED,
        response_content_sha256=response_identity(response),
        provenance_status=ProvenanceStatus.VERIFIED,
        evidence=RecordingEvidence(
            recording_revision="legacy-cassette/v1",
            earliest_commit=earliest_commit,
            code_revision_evidence=(f"committed spec hash reproduced at {earliest_commit}"),
            reconstruction=(
                "recorded spec hash and transport payload identity both reproduced by the "
                "recording generation's own code at its earliest committed revision"
            ),
        ),
    )
    validation = ValidationRecord(
        spec_hash=current_spec_hash,
        transport_payload_hash=current_transport_hash,
        engine_source_hash=engine_hash,
        fingerprint=compute_fingerprint(scenario_path, current_spec_hash),
        compatibility=classify_compatibility(
            recorded_spec_hash,
            current_spec_hash,
            recorded_transport_hash,
            current_transport_hash,
        ),
        validated_at=datetime.now(UTC).isoformat(),
        validator=VALIDATOR_IDENTITY,
    )
    cassette = Cassette(
        meta=meta,
        recording=recording,
        validation=validation,
        response=response,
        parsed_response=parsed,
    )
    for field in PRESERVED_FIELDS:
        if getattr(cassette.meta, field) != legacy_meta[field]:
            raise MigrationError(f"{model}/{scenario_id}: recorded field {field} changed")
    if response_identity(cassette.response) != response_identity(response):
        raise MigrationError(f"{model}/{scenario_id}: raw response changed")
    return cassette


def _binding_record(
    model: str,
    scenario_id: str,
    cassette: Cassette,
    earliest_commit: str,
    action: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "scenario_id": scenario_id,
        "old_request_hash": cassette.recording.spec_hash,
        "new_spec_hash": cassette.recording.spec_hash,
        "response_content_sha256": cassette.recording.response_content_sha256,
        "transport_payload_hash": cassette.recording.transport_payload_hash,
        "payload_identity_source": cassette.recording.payload_identity_source,
        "provenance_status": cassette.recording.provenance_status.value,
        "compatibility": cassette.validation.compatibility.value,
        "earliest_commit": earliest_commit,
        "recorded_at": cassette.meta.recorded_at,
        "cost": cassette.meta.cost,
        "request_id": cassette.meta.request_id,
        "raw_response_preserved": True,
        "action": action,
    }


def prepare_model(
    model: str,
    *,
    cassette_root: Path,
    audit: dict[str, Any],
) -> ModelPlan:
    """Build and validate every record for one model without writing anything."""
    os.environ.update(
        {
            "LLM_PROVIDER": "openrouter",
            "LLM_MODEL": model,
            "VCR_MODE": "playback",
            "VCR_CASSETTES_ROOT": str(cassette_root),
            "IPBOX_CODE_REVISION": f"engine:{engine_source_hash(ROOT)}",
        }
    )
    config = VCRConfig()
    runner = LLMTestRunner(None)
    algorithm = (ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8")
    manifest = CassetteManifest(model=model)
    pending: list[tuple[Path, Cassette]] = []
    records: list[dict[str, Any]] = []
    skipped = 0

    for scenario_path in sorted(SCENARIO_ROOT.glob("*.yaml")):
        scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        validate_scenario(scenario)
        scenario_id = str(scenario["meta"]["id"])
        path = config.cassette_path(scenario_id)
        if not path.exists():
            raise MigrationError(f"{model}: missing cassette {scenario_id}")
        record = audit["records"].get(f"{model}/{scenario_id}")
        if record is None:
            raise MigrationError(f"{model}/{scenario_id}: missing from legacy audit")

        existing = yaml.safe_load(path.read_text(encoding="utf-8"))
        if existing.get("schema") == CASSETTE_SCHEMA_VERSION:
            cassette = Cassette.load(path)
            if cassette.meta.requested_model != model or cassette.meta.returned_model != model:
                raise MigrationError(
                    f"{model}/{scenario_id}: cassette model identity does not match the "
                    "destination model"
                )
            _require_historical_response(record, cassette.response, model, scenario_id)
            qualified = qualify_reconstruction(
                record, model, scenario_id, cassette.recording.spec_hash
            )
            if cassette.recording.transport_payload_hash != qualified.transport_payload_hash:
                raise MigrationError(
                    f"{model}/{scenario_id}: stored transport identity is not bound to the "
                    "historical reconstruction; re-migrate from the legacy cassette"
                )
            if cassette.recording.payload_identity_source == PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT:
                raise MigrationError(
                    f"{model}/{scenario_id}: stored provenance was reconstructed from the "
                    "current revision and cannot stand as historical VERIFIED provenance; "
                    "re-migrate from the legacy cassette"
                )
            if cassette.recording.evidence.earliest_commit != qualified.earliest_commit:
                raise MigrationError(
                    f"{model}/{scenario_id}: recorded evidence disagrees with the audit"
                )
            current_request = runner.request_spec(runner.build_prompt(algorithm, scenario), config)
            compatibility = classify_compatibility(
                cassette.recording.spec_hash,
                current_request.request_hash(),
                cassette.recording.transport_payload_hash,
                transport_identity(current_request.api_payload()),
            )
            if compatibility is not cassette.validation.compatibility:
                raise MigrationError(
                    f"{model}/{scenario_id}: already-migrated compatibility is not idempotent"
                )
            skipped += 1
            records.append(
                _binding_record(
                    model,
                    scenario_id,
                    cassette,
                    qualified.earliest_commit,
                    "skipped-idempotent",
                )
            )
            manifest.update(cassette, path.name)
            continue

        legacy = _load_v1(path)
        if legacy["meta"]["requested_model"] != model or legacy["meta"]["returned_model"] != model:
            raise MigrationError(
                f"{model}/{scenario_id}: legacy cassette model identity does not match the "
                "destination model"
            )
        _require_historical_response(record, legacy["response"], model, scenario_id)
        recorded_spec_hash = legacy["meta"]["request_hash"]
        qualified = qualify_reconstruction(record, model, scenario_id, recorded_spec_hash)
        cassette = migrate_cassette(
            model=model,
            scenario_id=scenario_id,
            scenario=scenario,
            scenario_path=scenario_path,
            response=legacy["response"],
            legacy_meta=legacy["meta"],
            recorded_spec_hash=recorded_spec_hash,
            recorded_transport_hash=qualified.transport_payload_hash,
            runner=runner,
            config=config,
            algorithm=algorithm,
            earliest_commit=qualified.earliest_commit,
        )
        pending.append((path, cassette))
        records.append(
            _binding_record(model, scenario_id, cassette, qualified.earliest_commit, "migrated")
        )
        manifest.update(cassette, path.name)

    return ModelPlan(
        model=model,
        manifest=manifest,
        manifest_path=config.manifest_path,
        pending=pending,
        records=records,
        skipped=skipped,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--model")
    group.add_argument("--all-models", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--cassette-root")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT))
    parser.add_argument("--inventory-out")
    args = parser.parse_args()

    try:
        cassette_root = resolve_cassette_root(args.cassette_root)
    except ValueError as exc:
        parser.error(str(exc))
    audit = load_audit(Path(args.audit))
    models = BENCHMARK_MODELS if args.all_models else (args.model,)

    plans: list[ModelPlan] = []
    inventory: list[dict[str, Any]] = []
    # The base is captured BEFORE any accepted input is read: a concurrent
    # publication during preparation makes this migration a stale candidate
    # (promote refuses), never an overlay reverting a newer generation.
    try:
        _migration_base = read_generation(cassette_root)
    except GenerationInvalidError:
        _migration_base = None
    migration_base_id = _migration_base.generation_id if _migration_base is not None else None
    try:
        # Phase 1: prepare and validate EVERY selected record before any write.
        for model in models:
            plan = prepare_model(model, cassette_root=cassette_root, audit=audit)
            plans.append(plan)
            inventory.extend(plan.records)
    except MigrationError as exc:
        print(f"migration refused (no partial write): {exc}", file=sys.stderr)
        return 1

    # Phase 2: publish only after the whole selection validated. Writes go
    # through staged candidates and one recoverable promotion (#14) — never
    # directly into the accepted collection.
    migrated = sum(len(plan.pending) for plan in plans)
    skipped = sum(plan.skipped for plan in plans)
    if args.write:
        migration_errors = _publish_migration(
            cassette_root, plans, all_models=args.all_models, migration_base_id=migration_base_id
        )
        if migration_errors:
            print(
                "staged migration candidate rejected by canonical validation; accepted "
                "collection unchanged. Staged work kept for inspection:",
                file=sys.stderr,
            )
            for error in migration_errors[:10]:
                print(f"- {error}", file=sys.stderr)
            return 1

    payload = {
        "schema_version": INVENTORY_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "cassette_root": str(cassette_root),
        "audit_digest": audit["records_digest"],
        "write": bool(args.write),
        "records": sorted(inventory, key=lambda item: (item["model"], item["scenario_id"])),
        "summary": {
            "records": len(inventory),
            "migrated": migrated,
            "skipped": skipped,
            "verified": sum(1 for item in inventory if item["provenance_status"] == "VERIFIED"),
            "exact_request": sum(
                1 for item in inventory if item["compatibility"] == "exact-request"
            ),
            "historical_only": sum(
                1 for item in inventory if item["compatibility"] == "historical-only"
            ),
            "raw_response_changes": sum(
                1 for item in inventory if not item["raw_response_preserved"]
            ),
        },
    }
    if args.inventory_out:
        output = Path(args.inventory_out)
        if not output.is_absolute():
            output = ROOT / output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = payload["summary"]
    print(
        "migration: records={records}, migrated={migrated}, skipped={skipped}, "
        "verified={verified}, exact={exact_request}, historical_only={historical_only}, "
        "write={write}".format(write=payload["write"], **summary)
    )
    return 0


def _publish_migration(
    cassette_root: Path,
    plans: list[ModelPlan],
    *,
    all_models: bool,
    migration_base_id: str | None,
) -> list[str]:
    """Stage migrated records and promote them as one recoverable generation."""
    coordination = coordination_root_for(cassette_root)
    op = new_op_id()
    staged_root = coordination / "staging" / "migrate" / op
    overlays: dict[str, Path] = {}
    for plan in plans:
        if not plan.pending:
            continue
        staged_model = staged_root / model_slug(plan.model)
        staged_model.mkdir(parents=True, exist_ok=True)
        accepted_dir = cassette_root / model_slug(plan.model)
        if accepted_dir.is_dir():
            shutil.copytree(accepted_dir, staged_model, dirs_exist_ok=True)
        for path, cassette in plan.pending:
            cassette.save(staged_model / path.name)
        plan.manifest.save(staged_model / "_manifest.yaml")
        overlays[model_slug(plan.model)] = staged_model
    if not overlays:
        return []  # idempotent rerun: nothing to publish, no needless generation
    view = stage_candidate_view(cassette_root, coordination, op, overlays)
    receipt = None
    try:
        # Historical admission errors are separated from structural ones
        # (same contract as refresh, docs/testing.md §4): a qualified
        # recording may legitimately be historical-only after the current
        # request changed; structural problems still refuse the publication.
        _historical_signatures = (
            "does not match the exact current request",
            "does not match the current payload",
            "historical-only; not an exact-request recording",
        )
        errors = [
            error
            for plan in plans
            for error in validate_model(plan.model, cassette_root=str(view))
            if not any(signature in error for signature in _historical_signatures)
        ]
        if errors:
            return errors
        scenario_ids = {
            str(yaml.safe_load(path.read_text(encoding="utf-8"))["meta"]["id"])
            for path in sorted(SCENARIO_ROOT.glob("*.yaml"))
        }
        digest = compute_collection_digest(view)
        # Bound to the base captured before staging (never a reread): a
        # concurrent promotion makes this migration a stale candidate.
        base_id = migration_base_id
        models_present = tuple(sorted(path.name for path in view.iterdir() if path.is_dir()))
        required_slugs = tuple(model_slug(model) for model in BENCHMARK_MODELS)
        receipt = promote(
            view,
            cassette_root,
            coordination,
            publication_kind=(
                "FIRST" if base_id is None else ("WHOLE_MATRIX" if all_models else "SINGLE_MODEL")
            ),
            complete=collection_completeness(view, required_slugs, scenario_ids),
            engine_source_hash=engine_source_hash(ROOT),
            models=models_present,
            required_scenarios=len(scenario_ids),
            validated_digest=digest,
            base_generation_id=base_id,
            op_id=op,
        )
        print(
            f"published generation {receipt.generation_id[:12]} "
            f"(kind={receipt.publication_kind}, receipt={receipt.receipt_path})"
        )
    finally:
        # Cleanup only after a CONFIRMED promotion receipt: a promotion
        # refusal (e.g. StaleBaseError) must retain the staged candidates
        # for inspection/retry (same contract as record_model/refresh).
        if receipt is not None:
            discard_candidate_view(view)
            for staged_model in overlays.values():
                shutil.rmtree(staged_model, ignore_errors=True)
            shutil.rmtree(staged_root, ignore_errors=True)
    return []


if __name__ == "__main__":
    raise SystemExit(main())
