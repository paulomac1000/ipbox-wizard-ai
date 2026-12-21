#!/usr/bin/env python3
"""Publication status and recovery for the accepted cassette collection (#14).

Subcommands:
  status    Report the accepted generation, journals and staged candidates.
  recover   Resolve interrupted promotions from persisted journals without
            guessing the commit outcome.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from tests.llm.vcr.publication import (  # noqa: E402
    GenerationError,
    coordination_root_for,
    recover,
    status,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--cassette-root")
    recover_parser = subparsers.add_parser("recover")
    recover_parser.add_argument("--cassette-root")
    args = parser.parse_args()
    try:
        cassette_root = resolve_cassette_root(args.cassette_root)
        coordination = coordination_root_for(cassette_root)
        if args.command == "status":
            import json

            print(json.dumps(status(cassette_root, coordination), indent=2))
            return 0
        outcomes = recover(cassette_root, coordination)
        if not outcomes:
            print("nothing to recover")
            return 0
        for outcome in outcomes:
            print(f"[{outcome.disposition}] {outcome.op_id}: {outcome.detail}")
        blocked = any(outcome.disposition == "recovery_required" for outcome in outcomes)
        return 1 if blocked else 0
    except GenerationError as exc:
        print(f"publication error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
