#!/usr/bin/env python3
"""Fail unless a selected authoritative evidence run admits the current HEAD."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _bootstrap_sanitized() -> None:
    """Re-exec once under a minimal environment before importing the verifier."""
    if os.environ.get("EVIDENCE_SANITIZED") == "1":
        return
    untrusted = {
        "BASH_ENV",
        "ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "SHELLOPTS",
        "BASHOPTS",
        "CDPATH",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "BASH_FUNC_", "PYTHON", "LD_", "COV_", "PYTEST_"))
        and key not in untrusted
    }
    env["PATH"] = f"{os.path.dirname(sys.executable)}:/usr/bin:/bin"
    env["PYTHONNOUSERSITE"] = "1"
    env["EVIDENCE_SANITIZED"] = "1"
    os.execve(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]], env)


if __name__ == "__main__":
    _bootstrap_sanitized()

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.evidence.aggregate import build_report  # noqa: E402
from scripts.evidence.identity import capture_identity  # noqa: E402
from scripts.evidence.producers import EvidenceError  # noqa: E402


def _head_sha(root: Path) -> str | None:
    try:
        return capture_identity(root).commit_sha
    except (OSError, RuntimeError):
        return None


def _selected_run(root: Path, run_dir: Path | None) -> Path | None:
    if run_dir is not None:
        return run_dir.resolve()
    candidates = sorted((root / "reports/evidence").glob("*/evidence-report.json"))
    if not candidates:
        return None
    return candidates[-1].parent


def check(
    root: Path,
    head_sha: str | None = None,
    run_dir: Path | None = None,
) -> tuple[bool, str]:
    selected = _selected_run(root, run_dir)
    if selected is None:
        return False, "no authoritative evidence report found"
    report_path = selected / "evidence-report.json"
    if not report_path.is_file():
        return False, f"{report_path} is missing"
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"cannot read {report_path}: {exc}"
    if not isinstance(payload, dict):
        return False, f"{report_path}: report is not an object"
    run_section = payload.get("run")
    if not isinstance(run_section, dict):
        return False, f"{report_path}: run section is not an object"
    if run_section.get("convenience_copy") is not False:
        return False, f"{report_path}: not an authoritative report"
    expected = head_sha if head_sha is not None else _head_sha(root)
    if expected is None:
        return False, "cannot determine the current HEAD"
    try:
        fresh = build_report(selected, root)
    except EvidenceError as exc:
        return False, f"{selected}: evidence revalidation failed: {exc}"
    if fresh["evidence_status"] != "COMPLETE":
        return False, f"{selected}: evidence_status={fresh['evidence_status']!r}"
    if fresh["release_admissible"] is not True:
        return False, f"{selected}: release_admissible is not true"
    if fresh["run"].get("cross_checkout") is not False:
        return False, f"{selected}: cross-checkout evidence cannot admit this checkout"
    if fresh["run"]["run_id"] != run_section.get("run_id"):
        return False, f"{selected}: report run_id does not match the run context"
    if fresh["run"]["identity"]["commit_sha"] != expected:
        return False, f"{selected}: commit does not match HEAD {expected!r}"
    return True, f"release-admissible evidence at {expected}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--run-dir", type=Path, default=None)
    args = parser.parse_args()
    ok, message = check(args.root, run_dir=args.run_dir)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
