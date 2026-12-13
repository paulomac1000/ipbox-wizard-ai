#!/usr/bin/env python3
"""Fail unless the newest authoritative evidence report admits the current HEAD."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _head_sha(root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def check(root: Path, head_sha: str | None = None) -> tuple[bool, str]:
    reports = sorted((root / "reports/evidence").glob("*/evidence-report.json"))
    if not reports:
        return False, "no authoritative evidence report found"
    path = reports[-1]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"cannot read {path}: {exc}"
    if payload.get("evidence_status") != "COMPLETE":
        return False, f"{path}: evidence_status={payload.get('evidence_status')!r}"
    if payload.get("release_admissible") is not True:
        return False, f"{path}: release_admissible is not true"
    expected = head_sha if head_sha is not None else _head_sha(root)
    actual = payload.get("run", {}).get("identity", {}).get("commit_sha")
    if expected is None:
        return False, "cannot determine the current HEAD"
    if actual != expected:
        return False, f"{path}: commit {actual!r} does not match HEAD {expected!r}"
    return True, f"release-admissible evidence at {expected}"


def main() -> int:
    ok, message = check(ROOT)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
