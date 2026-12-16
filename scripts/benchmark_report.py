#!/usr/bin/env python3
"""Produce a completeness, integrity and actual-cost report for cassette sets."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, get_model_profile, model_slug  # noqa: E402
from tests.llm.vcr.cassette import Cassette, CassetteManifest  # noqa: E402
from tests.llm.vcr.provenance import (  # noqa: E402
    Compatibility,
    response_identity,
)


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


def summarize_model(
    model: str,
    scenario_ids: set[str],
    cassette_root: str | Path | None = None,
) -> dict[str, object]:
    effective_root = resolve_cassette_root(cassette_root)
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
        "exact_request": 0,
        "historical_only": 0,
        "integrity_failures": [],
    }
    for scenario_id in sorted(recorded):
        cassette_path = directory / f"{scenario_id}.yaml"
        try:
            cassette = Cassette.load(cassette_path)
        except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            provenance["integrity_failures"].append(f"{scenario_id}: {exc}")
            continue
        status = cassette.recording.provenance_status
        provenance[status.value.lower()] += 1
        if cassette.validation.compatibility is Compatibility.EXACT_REQUEST:
            provenance["exact_request"] += 1
        else:
            provenance["historical_only"] += 1
        if cassette.recording.response_content_sha256 != response_identity(cassette.response):
            provenance["integrity_failures"].append(
                f"{scenario_id}: recorded response identity mismatch"
            )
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
            and provenance["unknown"] == 0
            and provenance["invalid"] == 0
            and provenance["historical_only"] == 0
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
            "invalid_or_corrupt": sum(row["recording_provenance"]["invalid"] for row in rows),
            "exact_request_eligible": sum(
                row["recording_provenance"]["exact_request"] for row in rows
            ),
            "historical_only": sum(row["recording_provenance"]["historical_only"] for row in rows),
            "blocking_recordings": sum(
                row["recording_provenance"]["unknown"]
                + row["recording_provenance"]["invalid"]
                + row["recording_provenance"]["historical_only"]
                + len(row["recording_provenance"]["integrity_failures"])
                for row in rows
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
