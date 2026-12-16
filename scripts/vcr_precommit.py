#!/usr/bin/env python3
"""Validate cassette completeness, recording provenance and exact request identity."""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from python_helper.report_metadata import engine_source_hash
from scripts.vcr_paths import resolve_cassette_root
from tests.llm.models import BENCHMARK_MODELS
from tests.llm.oracle import validate_scenario
from tests.llm.runner import LLMTestRunner
from tests.llm.vcr.cassette import (
    Cassette,
    CassetteManifest,
    manifest_entry_errors,
    parsed_response_equal_ignoring_meta_timestamp,
)
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.fingerprint import compute_fingerprint
from tests.llm.vcr.provenance import (
    Compatibility,
    ProvenanceStatus,
    response_identity,
    transport_identity,
)


def orphan_cassette_ids(model_directory: Path, expected_ids: set[str]) -> set[str]:
    return {
        path.stem for path in model_directory.glob("*.yaml") if path.name != "_manifest.yaml"
    } - expected_ids


def cassette_payload_errors(
    cassette: Cassette,
    reparsed: dict[str, Any],
    expected_model: str | None = None,
) -> list[str]:
    """Return payload-integrity errors shared by pre-commit and unit tests."""
    errors: list[str] = []
    if cassette.meta.finish_reason != "stop":
        errors.append(f"finish_reason must be 'stop', got {cassette.meta.finish_reason!r}")
    if expected_model is not None and cassette.meta.returned_model != expected_model:
        errors.append(
            f"returned_model must equal requested model {expected_model!r}, "
            f"got {cassette.meta.returned_model!r}"
        )
    if not parsed_response_equal_ignoring_meta_timestamp(reparsed, cassette.parsed_response):
        errors.append("stored parsed_response differs from reparsed response")
    return errors


def cassette_provenance_errors(
    cassette: Cassette,
    *,
    current_spec_hash: str,
    current_transport_hash: str,
    expected_engine_hash: str,
    expected_fingerprint: str,
) -> list[str]:
    """Return every recorded-provenance / exact-request admission error."""
    errors: list[str] = []
    if cassette.recording.response_content_sha256 != response_identity(cassette.response):
        errors.append("recorded response identity does not match the stored raw response")
    if cassette.recording.provenance_status is not ProvenanceStatus.VERIFIED:
        errors.append(
            "provenance_status is "
            f"{cassette.recording.provenance_status.value}; not eligible for the "
            "exact-request recording gate"
        )
    if cassette.recording.spec_hash != current_spec_hash:
        errors.append("recorded request spec hash does not match the exact current request")
    if cassette.recording.transport_payload_hash != current_transport_hash:
        errors.append("recorded transport payload hash does not match the current payload")
    if cassette.validation.compatibility is not Compatibility.EXACT_REQUEST:
        errors.append(
            "validation compatibility is "
            f"{cassette.validation.compatibility.value}; not an exact-request recording"
        )
    if cassette.validation.spec_hash != current_spec_hash:
        errors.append("validation request spec hash is stale")
    if cassette.validation.transport_payload_hash != current_transport_hash:
        errors.append("validation transport payload hash is stale")
    if cassette.validation.fingerprint != expected_fingerprint:
        errors.append("validation fingerprint is stale")
    if cassette.validation.engine_source_hash != expected_engine_hash:
        errors.append("validation engine_source_hash is stale")
    return errors


def validate_model(
    model: str,
    *,
    cassette_root: str | Path | None = None,
) -> list[str]:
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
    errors: list[str] = []
    paths = sorted((ROOT / "tests/llm/scenarios").glob("*.yaml"))
    try:
        manifest = CassetteManifest.load(config.manifest_path, model)
    except Exception as exc:
        return [f"{model}: invalid/missing manifest: {exc}"]

    expected_ids: set[str] = set()
    expected_engine_hash = engine_source_hash(ROOT)
    algorithm = (ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8")
    for path in paths:
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        validate_scenario(scenario)
        scenario_id = str(scenario["meta"]["id"])
        expected_ids.add(scenario_id)
        cassette_path = config.cassette_path(scenario_id)
        if not cassette_path.exists():
            errors.append(f"{model}: missing {scenario_id}")
            continue
        try:
            cassette = Cassette.load(cassette_path)
            prompt = runner.build_prompt(algorithm, scenario)
            request = runner.request_spec(prompt, config)
            request_hash = request.request_hash()
            transport_hash = transport_identity(request.api_payload())
            fingerprint = compute_fingerprint(path, request_hash)
            if cassette.meta.requested_model != model:
                errors.append(f"{model}/{scenario_id}: requested model mismatch")
            errors.extend(
                f"{model}/{scenario_id}: {error}"
                for error in cassette_provenance_errors(
                    cassette,
                    current_spec_hash=request_hash,
                    current_transport_hash=transport_hash,
                    expected_engine_hash=expected_engine_hash,
                    expected_fingerprint=fingerprint,
                )
            )
            stored_calculation_meta = cassette.parsed_response.get("calculation_meta")
            stored_engine_hash = (
                stored_calculation_meta.get("engine_source_hash")
                if isinstance(stored_calculation_meta, dict)
                else None
            )
            if stored_engine_hash != expected_engine_hash:
                errors.append(f"{model}/{scenario_id}: engine_source_hash mismatch")
            reparsed = runner.validate_semantics(cassette.response, scenario)
            errors.extend(
                f"{model}/{scenario_id}: {error}"
                for error in cassette_payload_errors(cassette, reparsed, model)
            )
            entry = manifest.entries.get(scenario_id)
            if entry is None:
                errors.append(f"{model}/{scenario_id}: manifest entry missing")
            else:
                errors.extend(
                    f"{model}/{scenario_id}: {error}"
                    for error in manifest_entry_errors(
                        entry,
                        cassette,
                        expected_file=cassette_path.name,
                        expected_fingerprint=fingerprint,
                        expected_engine_hash=expected_engine_hash,
                    )
                )
        except Exception as exc:
            errors.append(f"{model}/{scenario_id}: {exc}")

    cassette_ids = {
        path.stem for path in config.model_directory.glob("*.yaml") if path.name != "_manifest.yaml"
    }
    for orphan in sorted(cassette_ids - expected_ids):
        errors.append(f"{model}: orphan cassette file {orphan}")
    for orphan in sorted(set(manifest.entries) - expected_ids):
        errors.append(f"{model}: orphan manifest entry {orphan}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--model")
    group.add_argument("--all-models", action="store_true")
    parser.add_argument(
        "--cassette-root",
        help="Override VCR_CASSETTES_ROOT for this validation run.",
    )
    args = parser.parse_args()
    try:
        cassette_root = resolve_cassette_root(args.cassette_root)
    except ValueError as exc:
        parser.error(str(exc))
    models = BENCHMARK_MODELS if args.all_models else (args.model,)
    errors = [
        error for model in models for error in validate_model(model, cassette_root=cassette_root)
    ]
    if errors:
        print("VCR validation failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    scenario_count = len(list((ROOT / "tests/llm/scenarios").glob("*.yaml")))
    print(
        f"VCR validation passed for {len(models)} model(s), "
        f"{scenario_count} scenarios each from {cassette_root}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
