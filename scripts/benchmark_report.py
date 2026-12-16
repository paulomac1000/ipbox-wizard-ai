#!/usr/bin/env python3
"""Produce a completeness, integrity and actual-cost report for cassette sets."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, get_model_profile, model_slug  # noqa: E402
from tests.llm.runner import LLMTestRunner  # noqa: E402
from tests.llm.vcr.cassette import Cassette, CassetteManifest  # noqa: E402
from tests.llm.vcr.config import VCRConfig  # noqa: E402
from tests.llm.vcr.fingerprint import compute_fingerprint  # noqa: E402
from tests.llm.vcr.provenance import (  # noqa: E402
    Compatibility,
    exact_request_admission_errors,
    response_identity,
    transport_identity,
)

SCENARIO_ROOT = ROOT / "tests/llm/scenarios"


def slug(model: str) -> str:
    return model_slug(model)


def scenario_ids_from_yaml() -> set[str]:
    ids: set[str] = set()
    for path in sorted((ROOT / "tests/llm/scenarios").glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        scenario_id = str((data.get("meta") or {}).get("id", ""))
        if not scenario_id:
            raise ValueError(f"{path}: missing meta.id")
        if scenario_id != path.stem:
            raise ValueError(f"{path}: meta.id={scenario_id!r} must equal filename stem")
        if scenario_id in ids:
            raise ValueError(f"duplicate scenario meta.id={scenario_id!r}")
        ids.add(scenario_id)
    return ids


def scenario_artifacts() -> dict[str, tuple[dict, Path]]:
    """Map every declared scenario id to its parsed content and exact path."""
    artifacts: dict[str, tuple[dict, Path]] = {}
    for path in sorted(SCENARIO_ROOT.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        artifacts[str(data["meta"]["id"])] = (data, path)
    return artifacts


def summarize_model(
    model: str,
    scenario_ids: set[str],
    cassette_root: str | Path | None = None,
) -> dict[str, object]:
    effective_root = resolve_cassette_root(cassette_root)
    os.environ.update(
        {
            "LLM_PROVIDER": "openrouter",
            "LLM_MODEL": model,
            "VCR_MODE": "playback",
            "VCR_CASSETTES_ROOT": str(effective_root),
        }
    )
    config = VCRConfig()
    runner = LLMTestRunner(None)
    algorithm = (ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8")
    artifacts = scenario_artifacts()
    current_engine_hash = engine_source_hash(ROOT)
    directory = effective_root / slug(model)
    manifest_path = directory / "_manifest.yaml"
    manifest_errors: list[str] = []
    try:
        manifest = CassetteManifest.load(manifest_path, model)
        entries = manifest.entries
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        entries = {}
        manifest_errors.append(f"{model}: invalid/missing manifest: {exc}")

    cassette_ids = {path.stem for path in directory.glob("*.yaml") if path.name != "_manifest.yaml"}
    recorded = scenario_ids & set(entries) & cassette_ids
    cost = sum(entries[scenario_id].cost for scenario_id in recorded)

    provenance = {
        "verified": 0,
        "unknown": 0,
        "invalid": 0,
        "corrupt": 0,
        "current_exact_request_eligible": 0,
        "stored_exact_compatibility": 0,
        "stored_historical_compatibility": 0,
        "blocking": [],
        "integrity_failures": [],
    }
    for scenario_id in sorted(recorded):
        cassette_path = directory / f"{scenario_id}.yaml"
        try:
            cassette = Cassette.load(cassette_path)
            scenario_data, scenario_file = artifacts[scenario_id]
            prompt = runner.build_prompt(algorithm, scenario_data)
            request = runner.request_spec(prompt, config)
            current_spec_hash = request.request_hash()
            current_transport_hash = transport_identity(request.api_payload())
        except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            provenance["integrity_failures"].append(f"{scenario_id}: {exc}")
            provenance["corrupt"] += 1
            provenance["blocking"].append(scenario_id)
            continue

        status = cassette.recording.provenance_status
        provenance[status.value.lower()] += 1
        if cassette.validation.compatibility is Compatibility.EXACT_REQUEST:
            provenance["stored_exact_compatibility"] += 1
        else:
            provenance["stored_historical_compatibility"] += 1

        admission = exact_request_admission_errors(
            cassette.recording,
            cassette.validation,
            current_spec_hash=current_spec_hash,
            current_transport_hash=current_transport_hash,
        )
        fingerprint = compute_fingerprint(scenario_file, current_spec_hash)
        if cassette.validation.fingerprint != fingerprint:
            admission.append("validation fingerprint is stale")
        if cassette.validation.engine_source_hash != current_engine_hash:
            admission.append("validation engine hash is stale")
        if cassette.recording.response_content_sha256 != response_identity(cassette.response):
            admission.append("recorded response identity mismatch")
        if admission:
            provenance["blocking"].append(scenario_id)
        else:
            provenance["current_exact_request_eligible"] += 1
    errors = [
        *manifest_errors,
        *validate_model(model, cassette_root=effective_root),
    ]
    return {
        "model": model,
        "recorded": len(recorded),
        "missing": sorted(scenario_ids - recorded),
        "orphan_files": sorted(cassette_ids - scenario_ids),
        "orphan_manifest_entries": sorted(set(entries) - scenario_ids),
        "integrity_errors": errors,
        "actual_cost_usd": round(cost, 6),
        "recording_provenance": provenance,
        "complete_and_valid": (
            not errors
            and not provenance["integrity_failures"]
            and not provenance["blocking"]
            and provenance["current_exact_request_eligible"] == len(scenario_ids)
            and recorded == scenario_ids
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="append", dest="models")
    parser.add_argument("--output", default="reports/benchmark-summary.json")
    parser.add_argument(
        "--cassette-root",
        help="Override VCR_CASSETTES_ROOT for this report.",
    )
    args = parser.parse_args()

    models = tuple(args.models) if args.models else BENCHMARK_MODELS
    for model in models:
        get_model_profile(model)
    try:
        cassette_root = resolve_cassette_root(args.cassette_root)
    except ValueError as exc:
        parser.error(str(exc))

    scenario_ids = scenario_ids_from_yaml()
    rows = [summarize_model(model, scenario_ids, cassette_root) for model in models]
    payload = {
        "scenario_count": len(scenario_ids),
        "cassette_root": str(cassette_root),
        "models": rows,
        "recording_provenance_summary": {
            "required_recordings": len(scenario_ids) * len(models),
            "inspected_recordings": sum(row["recorded"] for row in rows),
            "verified_origin": sum(row["recording_provenance"]["verified"] for row in rows),
            "unknown_origin": sum(row["recording_provenance"]["unknown"] for row in rows),
            "invalid_or_corrupt": sum(
                row["recording_provenance"]["invalid"] + row["recording_provenance"]["corrupt"]
                for row in rows
            ),
            "current_exact_request_eligible": sum(
                row["recording_provenance"]["current_exact_request_eligible"] for row in rows
            ),
            "stored_exact_compatibility": sum(
                row["recording_provenance"]["stored_exact_compatibility"] for row in rows
            ),
            "stored_historical_compatibility": sum(
                row["recording_provenance"]["stored_historical_compatibility"] for row in rows
            ),
            "blocking_recordings": sum(
                len(row["recording_provenance"]["blocking"]) for row in rows
            ),
            "limitations": [
                "Verified origin means the committed request identity is reproducible from the "
                "recording generation's own revision.",
                "It is not provider attestation and not proof of raw HTTP wire bytes.",
                "A valid historical exact-request recording does not prove current live "
                "provider behaviour.",
            ],
        },
        "all_complete_and_valid": all(row["complete_and_valid"] for row in rows),
    }
    output = ROOT / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["all_complete_and_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
