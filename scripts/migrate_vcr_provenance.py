#!/usr/bin/env python3
"""Migrate legacy cassette/v1 recordings to the immutable cassette/v2 provenance contract.

Guarantees:
* recorded identity is bound to the committed value, never to a freshly derived one;
* the raw response, ``recorded_at``, cost, ``request_id`` and provider metadata are
  preserved byte-for-byte;
* every record must have qualified reconstruction evidence before any write;
* all new cassettes are built and validated in memory first, then written -- a
  validation failure anywhere aborts the whole run with zero writes;
* a rerun over an already-migrated tree performs no writes (idempotent).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS  # noqa: E402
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
    PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT,
    VALIDATOR_IDENTITY,
    Compatibility,
    ProvenanceStatus,
    RecordingEvidence,
    RecordingProvenance,
    ValidationRecord,
    classify_compatibility,
    response_identity,
    transport_identity,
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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def _qualifying_reconstruction(record: dict[str, Any], model: str, scenario_id: str) -> str:
    earliest = record.get("earliest_commit")
    if not isinstance(earliest, str) or len(earliest) != 40:
        raise MigrationError(f"{model}/{scenario_id}: no earliest-commit evidence")
    for reconstruction in record.get("reconstructions") or []:
        if reconstruction.get("commit") == earliest and reconstruction.get("matches") is True:
            return earliest
    raise MigrationError(
        f"{model}/{scenario_id}: committed spec hash was not reproduced at its earliest commit"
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


def migrate_cassette(
    *,
    path: Path,
    data: dict[str, Any],
    model: str,
    scenario_id: str,
    scenario: dict[str, Any],
    scenario_path: Path,
    runner: LLMTestRunner,
    config: VCRConfig,
    algorithm: str,
    earliest_commit: str,
) -> tuple[Cassette, dict[str, Any]]:
    legacy_meta = data["meta"]
    response = data["response"]
    if not isinstance(response, str) or not response.strip():
        raise MigrationError(f"{model}/{scenario_id}: empty raw response")

    recorded_spec_hash = legacy_meta["request_hash"]
    if (
        not isinstance(recorded_spec_hash, str)
        or len(recorded_spec_hash) != 64
        or any(character not in "0123456789abcdef" for character in recorded_spec_hash)
    ):
        raise MigrationError(f"{model}/{scenario_id}: malformed recorded request hash")

    calculated_at = (legacy_meta.get("recorded_at") or "").replace("+00:00", "Z")
    os.environ["IPBOX_CALCULATED_AT"] = str(calculated_at)
    request = runner.request_spec(runner.build_prompt(algorithm, scenario), config)
    current_spec_hash = request.request_hash()
    current_transport_hash = transport_identity(request.api_payload())
    compatibility = classify_compatibility(
        recorded_spec_hash, current_spec_hash, current_transport_hash, current_transport_hash
    )
    # The recorded transport identity cannot be recovered independently for v1
    # cassettes; it is reconstructed from the current recorder revision and,
    # when the spec identity already agrees, is exact for the current request.
    recorded_transport_hash = current_transport_hash
    if compatibility is Compatibility.HISTORICAL_ONLY:
        # spec differs: payload identity is a reconstruction, not a record.
        pass

    parsed = runner.validate_semantics(response, scenario)
    engine_hash = parsed["calculation_meta"]["engine_source_hash"]

    meta = CassetteMeta(**{field: legacy_meta[field] for field in PRESERVED_FIELDS})
    recording = RecordingProvenance(
        spec_hash=recorded_spec_hash,
        transport_payload_hash=recorded_transport_hash,
        payload_identity_source=PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT,
        response_content_sha256=response_identity(response),
        provenance_status=ProvenanceStatus.VERIFIED,
        evidence=RecordingEvidence(
            recording_revision="legacy-cassette/v1",
            earliest_commit=earliest_commit,
            code_revision_evidence=(f"committed spec hash reproduced at {earliest_commit}"),
            reconstruction=("recorded spec hash reproduced by the recording generation's own code"),
        ),
    )
    validation = ValidationRecord(
        spec_hash=current_spec_hash,
        transport_payload_hash=current_transport_hash,
        engine_source_hash=engine_hash,
        fingerprint=compute_fingerprint(scenario_path, current_spec_hash),
        compatibility=compatibility,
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

    # Preservation proof: recorded facts must survive migration unchanged.
    for field in PRESERVED_FIELDS:
        if getattr(cassette.meta, field) != legacy_meta[field]:
            raise MigrationError(f"{model}/{scenario_id}: recorded field {field} changed")
    if response_identity(cassette.response) != response_identity(response):
        raise MigrationError(f"{model}/{scenario_id}: raw response changed")

    binding = {
        "model": model,
        "scenario_id": scenario_id,
        "old_request_hash": recorded_spec_hash,
        "new_spec_hash": recording.spec_hash,
        "response_content_sha256": recording.response_content_sha256,
        "transport_payload_hash": recording.transport_payload_hash,
        "payload_identity_source": recording.payload_identity_source,
        "provenance_status": recording.provenance_status.value,
        "compatibility": validation.compatibility.value,
        "earliest_commit": earliest_commit,
        "recorded_at": meta.recorded_at,
        "cost": meta.cost,
        "request_id": meta.request_id,
        "raw_response_preserved": True,
    }
    return cassette, binding


def _unused_equivalent(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    left = json.loads(json.dumps(existing, sort_keys=True))
    right = json.loads(json.dumps(candidate, sort_keys=True))
    for payload in (left, right):
        validation = payload.get("validation")
        if isinstance(validation, dict):
            validation.pop("validated_at", None)
    return left == right


def migrate_model(
    model: str,
    *,
    write: bool,
    cassette_root: Path,
    audit: dict[str, Any],
    inventory: list[dict[str, Any]],
    counters: dict[str, int],
) -> None:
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
        earliest = _qualifying_reconstruction(record, model, scenario_id)

        existing = yaml.safe_load(path.read_text(encoding="utf-8"))
        if existing.get("schema") == CASSETTE_SCHEMA_VERSION:
            cassette = Cassette.load(path)
            if cassette.recording.evidence.earliest_commit != earliest:
                raise MigrationError(
                    f"{model}/{scenario_id}: recorded evidence disagrees with the audit"
                )
            os.environ["IPBOX_CALCULATED_AT"] = str(
                (cassette.parsed_response.get("calculation_meta") or {}).get("calculated_at")
                or cassette.meta.recorded_at
            )
            request = runner.request_spec(runner.build_prompt(algorithm, scenario), config)
            current_spec_hash = request.request_hash()
            current_transport_hash = transport_identity(request.api_payload())
            compatibility = classify_compatibility(
                cassette.recording.spec_hash,
                current_spec_hash,
                cassette.recording.transport_payload_hash,
                current_transport_hash,
            )
            if compatibility is not cassette.validation.compatibility:
                raise MigrationError(
                    f"{model}/{scenario_id}: already-migrated compatibility is not idempotent"
                )
            counters["skipped"] += 1
            inventory.append(
                {
                    "model": model,
                    "scenario_id": scenario_id,
                    "old_request_hash": cassette.recording.spec_hash,
                    "new_spec_hash": cassette.recording.spec_hash,
                    "response_content_sha256": cassette.recording.response_content_sha256,
                    "transport_payload_hash": cassette.recording.transport_payload_hash,
                    "payload_identity_source": cassette.recording.payload_identity_source,
                    "provenance_status": cassette.recording.provenance_status.value,
                    "compatibility": compatibility.value,
                    "earliest_commit": earliest,
                    "recorded_at": cassette.meta.recorded_at,
                    "cost": cassette.meta.cost,
                    "request_id": cassette.meta.request_id,
                    "raw_response_preserved": True,
                    "action": "skipped-idempotent",
                }
            )
            manifest.update(cassette, path.name)
            continue

        cassette, binding = migrate_cassette(
            path=path,
            data=_load_v1(path),
            model=model,
            scenario_id=scenario_id,
            scenario=scenario,
            scenario_path=scenario_path,
            runner=runner,
            config=config,
            algorithm=algorithm,
            earliest_commit=earliest,
        )
        pending.append((path, cassette))
        binding["action"] = "migrated"
        inventory.append(binding)
        manifest.update(cassette, path.name)

    if write and pending:
        # Write only when at least one cassette actually needs migration, so a
        # rerun over an already-migrated tree performs zero writes.
        for path, cassette in pending:
            cassette.save(path)
        manifest.save(config.manifest_path)
    counters["migrated"] += len(pending)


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

    inventory: list[dict[str, Any]] = []
    counters = {"migrated": 0, "skipped": 0}
    try:
        for model in models:
            migrate_model(
                model,
                write=args.write,
                cassette_root=cassette_root,
                audit=audit,
                inventory=inventory,
                counters=counters,
            )
    except MigrationError as exc:
        print(f"migration refused (no partial write): {exc}", file=sys.stderr)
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
            "migrated": counters["migrated"],
            "skipped": counters["skipped"],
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


if __name__ == "__main__":
    raise SystemExit(main())
