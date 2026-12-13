"""Command line entry points for evidence collection and reporting."""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path

from .aggregate import build_report, validate_report
from .dimensions import EvidenceStatus
from .identity import IdentityError
from .producers import EvidenceError, begin_run, finish_run, run_producer
from .registry import CAPABILITIES

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUN_DIR = ROOT / "reports/evidence"
CONVENIENCE_REPORT = ROOT / "reports/evidence-report.json"
CONVENIENCE_SUMMARY = ROOT / "reports/evidence-report.md"


def default_run_dir() -> Path:
    """Prefer the run directory exported by make for this invocation."""
    value = os.environ.get("EVIDENCE_RUN_DIR")
    return Path(value) if value else DEFAULT_RUN_DIR


def clear_convenience_reports(root: Path | None = None) -> None:
    """Remove copies that could otherwise be mistaken for the current run's result."""
    if root is None or root.resolve() == ROOT.resolve():
        paths = (CONVENIENCE_REPORT, CONVENIENCE_SUMMARY)
    else:
        paths = (
            root / "reports/evidence-report.json",
            root / "reports/evidence-report.md",
        )
    for path in paths:
        if path.is_file():
            path.unlink()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.evidence")
    subparsers = parser.add_subparsers(dest="command", required=True)

    begin = subparsers.add_parser("begin", help="create one isolated evidence run directory")
    begin.add_argument("--run-dir", type=Path, default=default_run_dir())
    begin.add_argument("--root", type=Path, default=ROOT)
    begin.add_argument("--run-id", default=None)

    producer = subparsers.add_parser("run", help="run one producer and record its receipt")
    producer.add_argument("--run-dir", type=Path, default=default_run_dir())
    producer.add_argument("--root", type=Path, default=ROOT)
    producer.add_argument("--name", required=True)
    producer.add_argument("--artifact", action="append", default=[])
    producer.add_argument("argv", nargs=argparse.REMAINDER)

    finish = subparsers.add_parser("finish", help="capture the post-run source identity")
    finish.add_argument("--run-dir", type=Path, default=default_run_dir())
    finish.add_argument("--root", type=Path, default=ROOT)

    generate = subparsers.add_parser("generate", help="aggregate and validate the report")
    generate.add_argument("--run-dir", type=Path, default=default_run_dir())
    generate.add_argument("--root", type=Path, default=ROOT)
    generate.add_argument("--output", type=Path, default=CONVENIENCE_REPORT)
    generate.add_argument("--summary", type=Path, default=CONVENIENCE_SUMMARY)

    inventory = subparsers.add_parser("inventory", help="print the canonical capability registry")
    inventory.add_argument("--json", action="store_true")

    reset = subparsers.add_parser("reset", help="remove non-authoritative convenience copies")
    reset.add_argument("--root", type=Path, default=ROOT)

    return parser


def _split_argv(values: list[str]) -> list[str]:
    if values and values[0] == "--":
        return values[1:]
    return values


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def _cmd_begin(args: argparse.Namespace) -> int:
    clear_convenience_reports(args.root)
    context = begin_run(args.run_dir, args.root, run_id=args.run_id)
    print(f"evidence run {context.run_id} at {args.run_dir}")
    print(f"tree matches commit: {context.identity.worktree_matches_commit}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    return run_producer(
        args.run_dir, args.root, args.name, _split_argv(list(args.argv)), tuple(args.artifact)
    )


def _cmd_reset(args: argparse.Namespace) -> int:
    clear_convenience_reports(args.root)
    return 0


def _cmd_finish(args: argparse.Namespace) -> int:
    identity = finish_run(args.run_dir, args.root)
    print(f"captured post-run source digest {identity.source_digest}")
    return 0


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _cmd_generate(args: argparse.Namespace) -> int:
    run_dir = args.run_dir.resolve()
    report = build_report(run_dir, args.root)
    output = args.output if args.output.is_absolute() else args.root / args.output
    summary_path = args.summary if args.summary.is_absolute() else args.root / args.summary
    for target in (output, summary_path):
        resolved = target.resolve()
        if resolved == run_dir or run_dir in resolved.parents:
            raise EvidenceError(
                f"output {target} would overwrite the authoritative report in the run directory"
            )
    authoritative = run_dir / "evidence-report.json"
    authoritative_summary = run_dir / "evidence-report.md"
    report["run"]["authoritative_report_path"] = _relative(authoritative, args.root)
    report["run"]["convenience_report_path"] = _relative(output, args.root)
    report["run"]["convenience_copy"] = False
    validate_report(report)

    authoritative_payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    convenience = copy.deepcopy(report)
    convenience["run"]["convenience_copy"] = True
    convenience_payload = json.dumps(convenience, ensure_ascii=False, indent=2) + "\n"
    summary = render_summary(report)
    _write_text(authoritative, authoritative_payload)
    _write_text(authoritative_summary, summary)
    _write_text(output, convenience_payload)
    _write_text(summary_path, summary)

    print(summary)
    print(f"authoritative evidence report: {authoritative}")
    print(f"convenience copy (non-authoritative): {output}")
    if report["evidence_status"] != EvidenceStatus.COMPLETE.value:
        return 1
    if not report["release_admissible"]:
        print(
            "warning: report is COMPLETE but not release-admissible "
            f"(compatibility={report['run']['evaluated_against_current_tree']}, "
            f"clean_tree_proven={report['run']['clean_tree_proven']})"
        )
    return 0


def _cmd_inventory(args: argparse.Namespace) -> int:
    rows = [
        {
            "capability_id": capability.capability_id,
            "title": capability.title,
            "suite_id": capability.suite_id,
            "applicability": capability.applicability.value,
            "unit_tests": list(capability.unit_tests),
            "requires_full_matrix": capability.requires_full_matrix,
            "evidence_kinds": [kind.value for kind in capability.evidence_kinds],
            "future_owner_issue": capability.future_owner_issue,
            "not_implemented": capability.not_implemented,
            "limitations": list(capability.limitations),
        }
        for capability in CAPABILITIES
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        status = "PENDING" if row["not_implemented"] else "ACTIVE"
        print(f"{row['capability_id']:<42} {status:<8} suite={row['suite_id']}")
    return 0


def render_summary(report: dict[str, object]) -> str:
    """Render a concise human summary; every value comes from the validated report."""
    run = report["run"]
    matrix = report["matrix"]
    cost = report["cost"]
    summary = report["summary"]
    assert isinstance(run, dict)
    assert isinstance(matrix, dict)
    assert isinstance(cost, dict)
    assert isinstance(summary, dict)
    lines = [
        "# Capability evidence report (summary)",
        "",
        f"- run: `{run['run_id']}`",
        f"- evidence status: **{report['evidence_status']}**",
        f"- release admissible: `{str(report['release_admissible']).lower()}`",
        f"- commit: `{run['identity']['commit_sha']}` dirty=`{run['identity']['dirty']}` "
        f"tree_matches_commit=`{run['identity']['worktree_matches_commit']}`",
        f"- source stable during run: `{str(run['source_stable_during_run']).lower()}`",
        f"- execution mode: `{run['execution_mode']}`",
        f"- matrix: {matrix['observed_executions']}/{matrix['expected_executions']} "
        f"executions, complete=`{str(matrix['complete']).lower()}`",
        f"- capabilities: {summary['capabilities_total']} total, "
        f"{summary['coverage_direct']} DIRECT, {summary['coverage_partial']} PARTIAL, "
        f"{summary['coverage_none']} NONE, {summary['not_implemented']} not implemented",
        f"- observed evidence kinds: {summary['evidence_kinds_observed']}",
        "- cost (accepted cassettes only): "
        + (f"${cost['amount_usd']:.6f}" if cost.get("valid") else "unavailable"),
        "",
        "## Claim boundaries",
        "",
    ]
    lines.extend(f"- {item}" for item in report["claim_boundaries"])  # type: ignore[attr-defined]
    lines.extend(["", "## Unresolved gates", ""])
    lines.extend(f"- {item}" for item in report["unresolved_gates"])  # type: ignore[attr-defined]
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "begin": _cmd_begin,
        "run": _cmd_run,
        "finish": _cmd_finish,
        "generate": _cmd_generate,
        "inventory": _cmd_inventory,
        "reset": _cmd_reset,
    }
    try:
        return handlers[args.command](args)
    except (EvidenceError, IdentityError) as exc:
        print(f"evidence error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
