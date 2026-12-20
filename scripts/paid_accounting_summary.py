#!/usr/bin/env python3
"""Emit a sanitized paid-accounting summary from the canonical attempt ledger.

The summary never reads a parallel cost counter, never publishes the operational
ledger, and never reports missing/corrupt history as zero spend.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.llm.attempt_ledger import SCOPE_ENV, AttemptLedger  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", default=os.environ.get(SCOPE_ENV, ""))
    parser.add_argument("--root", default=None)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    payload: dict[str, object] = {
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }
    if not args.scope:
        payload.update({"scope": None, "integrity": "unavailable", "reason": "SCOPE_MISSING"})
    else:
        summary = AttemptLedger.summary(args.scope, args.root)
        payload.update(
            {
                "scope": summary.get("scope"),
                "integrity": summary.get("integrity"),
                "known_total": summary.get("known_total"),
                "per_model": summary.get("per_model"),
                "unresolved": summary.get("unresolved"),
                "incomplete_outcomes": summary.get("incomplete_outcomes"),
                "attempts": summary.get("attempts"),
                "reason": summary.get("reason"),
            }
        )
    payload["disposition"] = (
        "complete" if payload.get("integrity") == "complete" else payload.get("integrity")
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
