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
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS  # noqa: E402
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
) -> dict[str, int]:
    effective_root = resolve_cassette_root(cassette_root)
    os.environ.update(
        {
            "LLM_PROVIDER": "openrouter",
            "LLM_MODEL": model,
            "VCR_MODE": "playback",
            "VCR_CASSETTES_ROOT": str(effective_root),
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

    for scenario_path in sorted(SCENARIO_ROOT.glob("*.yaml")):
        scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        validate_scenario(scenario)
        scenario_id = str(scenario["meta"]["id"])
        expected_ids.add(scenario_id)
        cassette_path = config.cassette_path(scenario_id)
        if not cassette_path.exists():
            raise FileNotFoundError(f"{model}: missing cassette {scenario_id}")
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
        if write:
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
        manifest.save(config.manifest_path)
    print(
        f"{model}: validated={counts['validated']}, exact={counts['exact']}, "
        f"historical_only={counts['historical']}, changed={counts['changed']}, "
        f"write={write}, cassette_root={effective_root}"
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
    totals = {"validated": 0, "exact": 0, "historical": 0, "changed": 0}
    try:
        for model in models:
            counts = refresh_model(model, write=args.write, cassette_root=cassette_root)
            for key in totals:
                totals[key] += counts[key]
    except RefreshContractError as exc:
        print(f"refresh refused: {exc}", file=sys.stderr)
        return 1
    print(
        "Total: validated={validated}, exact_request={exact}, "
        "historical_only={historical}, changed={changed}".format(**totals)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
