#!/usr/bin/env python3
"""Allow either no committed cassettes or the exact complete benchmark matrix."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, model_slug  # noqa: E402
from tests.llm.vcr.publication import (  # noqa: E402
    GENERATION_MARKER_NAME,
    GenerationInvalidError,
    publication_lock,
    verify_generation,
)


def unexpected_model_directories(root: Path) -> set[str]:
    if not root.exists():
        return set()
    expected = {model_slug(model) for model in BENCHMARK_MODELS}
    discovered = {path.name for path in root.iterdir() if path.is_dir()}
    return discovered - expected


def unexpected_root_entries(root: Path) -> set[str]:
    """Return files or directories outside the canonical benchmark layout."""
    if not root.exists():
        return set()
    expected_directories = {model_slug(model) for model in BENCHMARK_MODELS}
    allowed_files = {".gitkeep", GENERATION_MARKER_NAME}
    unexpected: set[str] = set()
    for path in root.iterdir():
        if path.is_dir() and path.name in expected_directories:
            continue
        if path.is_file() and path.name in allowed_files:
            continue
        unexpected.add(path.name)
    return unexpected


def main(root: str | Path | None = None) -> int:
    try:
        effective_root = resolve_cassette_root(root)
    except ValueError as exc:
        print(f"Cassette policy configuration error: {exc}", file=sys.stderr)
        return 1

    if not effective_root.exists():
        print("Cassette policy: no cassette matrix committed yet — deterministic CI only")
        return 0
    cassette_files = [
        path for path in effective_root.glob("*/*.yaml") if path.name != "_manifest.yaml"
    ]
    manifests = list(effective_root.glob("*/_manifest.yaml"))
    extras = unexpected_model_directories(effective_root)
    root_extras = unexpected_root_entries(effective_root)
    marker = effective_root / GENERATION_MARKER_NAME
    if not cassette_files and not manifests and not extras and not root_extras:
        if marker.exists():
            print(
                "Cassette policy violation: a generation marker exists without any "
                "published collection.",
                file=sys.stderr,
            )
            return 1
        print("Cassette policy: no cassette matrix committed yet — deterministic CI only")
        return 0

    errors = [f"unexpected model directory: {name}" for name in sorted(extras)]
    errors.extend(f"unexpected cassette root entry: {name}" for name in sorted(root_extras))
    # Shared reader lock: the validated bytes and the verified marker must
    # come from one snapshot, never from two sides of a concurrent promotion.
    marker_checked = False
    if cassette_files or manifests:
        with publication_lock(effective_root, shared=True):
            errors.extend(
                error
                for model in BENCHMARK_MODELS
                for error in validate_model(model, cassette_root=effective_root)
            )
            if not errors:
                # The accepted collection must be one identifiable generation:
                # a marker binding the exact content digest (#14). A partial,
                # mixed or tampered tree is never reported as accepted.
                try:
                    info = verify_generation(effective_root)
                    if not info.complete:
                        errors.append(
                            "accepted generation is marked incomplete: the required "
                            "matrix was never fully published"
                        )
                except GenerationInvalidError as exc:
                    errors.append(f"generation marker validation failed: {exc}")
                marker_checked = True
    if not marker_checked:
        errors.extend(
            error
            for model in BENCHMARK_MODELS
            for error in validate_model(model, cassette_root=effective_root)
        )
    if errors:
        print(
            "Cassette policy violation: partial, stale, extra or invalid matrix is committed.",
            file=sys.stderr,
        )
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    scenario_count = len(list((ROOT / "tests/llm/scenarios").glob("*.yaml")))
    print(
        f"Cassette policy: complete valid {len(BENCHMARK_MODELS)}-model matrix "
        f"({len(BENCHMARK_MODELS) * scenario_count} cassettes) from {effective_root}"
    )
    return 0


def cli() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--cassette-root",
        help="Override VCR_CASSETTES_ROOT for this policy check.",
    )
    args = parser.parse_args()
    return main(args.cassette_root)


if __name__ == "__main__":
    raise SystemExit(cli())
