#!/usr/bin/env python3
"""Audit whether committed legacy cassettes are reproducible from their own revision.

For every configured historical anchor this tool creates a disposable detached
worktree, runs *that revision's own* request construction against *that
revision's own* committed cassettes, and records whether the committed request
spec hash is reproduced exactly.

The output is machine-readable evidence consumed by
``scripts/migrate_vcr_provenance.py``. It proves a *committed-history* anchor,
not provider authenticity, not raw wire bytes and not the true wall-clock time
of the original call.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.vcr_paths import resolve_cassette_root  # noqa: E402
from tests.llm.models import BENCHMARK_MODELS, model_slug  # noqa: E402

AUDIT_SCHEMA_VERSION = "legacy-provenance-audit/v1"

# Generation anchors identified by the Issue #12 audit. Ordered oldest-first.
ANCHORS: tuple[tuple[str, str], ...] = (
    ("pr2", "8b6d02f43c20ead7152f971ddf04bc8ab805e54f"),
    ("pr4", "3af94479a9fc01be7d8f7530220a293e3889b1f6"),
    ("pr8", "76d06ac69e28fe114e0354376f1c3c42ef4ba210"),
)

_RECOMPUTE_SCRIPT = r"""
import hashlib, json, os, sys, yaml
from pathlib import Path
sys.path.insert(0, ".")
ROOT = Path(".").resolve()
from tests.llm.models import BENCHMARK_MODELS
from tests.llm.runner import LLMTestRunner
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.cassette import Cassette
alg = (ROOT / "ipbox_algorytm.md").read_text(encoding="utf-8")
out = {}
for model in BENCHMARK_MODELS:
    os.environ.update({
        "LLM_PROVIDER": "openrouter", "LLM_MODEL": model, "VCR_MODE": "playback",
        "VCR_CASSETTES_ROOT": str(ROOT / "tests/llm/vcr/cassettes"),
    })
    cfg = VCRConfig(); runner = LLMTestRunner(None)
    for sp in sorted((ROOT / "tests/llm/scenarios").glob("*.yaml")):
        sc = yaml.safe_load(sp.read_text(encoding="utf-8"))
        sid = str(sc["meta"]["id"]); p = cfg.cassette_path(sid)
        if not p.exists():
            continue
        c = Cassette.load(p)
        prev = (c.parsed_response.get("calculation_meta") or {})
        os.environ["IPBOX_CALCULATED_AT"] = str(prev.get("calculated_at") or c.meta.recorded_at)
        spec = runner.request_spec(runner.build_prompt(alg, sc), cfg)
        payload = spec.api_payload()
        transport = hashlib.sha256(
            ("ipbox.vcr.transport-payload/v1\0" + json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            )).encode("utf-8")
        ).hexdigest()
        out[f"{model}/{sid}"] = {
            "committed": c.meta.request_hash,
            "recomputed": spec.request_hash(),
            "historical_transport_payload_hash": transport,
        }
print(json.dumps(out))
"""


@dataclass(frozen=True)
class AnchorResult:
    label: str
    commit: str
    cassette_count: int
    matched: int
    mismatched: int
    records: dict[str, dict]


def _git(*args: str, cwd: Path = ROOT) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _verify_commit(commit: str) -> str:
    return _git("rev-parse", "--verify", f"{commit}^{{commit}}").strip()


def _worktree_add(commit: str, destination: Path) -> None:
    _git("worktree", "add", "-q", "--detach", str(destination), commit)


def _worktree_remove(destination: Path) -> None:
    result = subprocess.run(
        ["git", "worktree", "remove", "--force", str(destination)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git worktree remove failed for {destination}: {result.stderr.strip()}")


def _recompute(worktree: Path, python: str) -> dict[str, dict]:
    env = {
        **os.environ,
        "PYTHONPATH": str(worktree),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [python, "-c", _RECOMPUTE_SCRIPT],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"recompute failed in {worktree}: {result.stderr.strip()[-2000:]}")
    return json.loads(result.stdout)


def _historical_response_digest(commit: str, relative: str) -> str | None:
    """Return the sha256 of the raw response persisted at ``commit``, if readable."""
    result = subprocess.run(
        ["git", "show", f"{commit}:{relative}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    data = yaml.safe_load(result.stdout)
    if not isinstance(data, dict):
        return None
    response = data.get("response")
    if not isinstance(response, str):
        return None
    return hashlib.sha256(response.encode("utf-8")).hexdigest()


def _earliest_commit(relative: str) -> str | None:
    result = subprocess.run(
        ["git", "log", "--diff-filter=A", "--format=%H", "--", relative],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else None


def count_qualified_records(records: dict[str, dict]) -> int:
    """Count records whose OWN earliest reconstruction qualifies them.

    The standalone audit summary must apply exactly the same qualification rule
    as migration: a later successful reconstruction of the same hash does not
    qualify a record whose earliest revision failed to reproduce it.
    """
    qualified = 0
    for record in records.values():
        earliest = record.get("earliest_commit")
        if not earliest:
            continue
        if not record.get("historical_response_sha256"):
            continue
        if not record.get("historical_transport_payload_hash"):
            continue
        if any(
            reconstruction.get("matches") is True and reconstruction.get("commit") == earliest
            for reconstruction in record.get("reconstructions") or []
        ):
            qualified += 1
    return qualified


def build_audit(python: str) -> dict:
    root = Path(resolve_cassette_root())
    scenario_root = ROOT / "tests/llm/scenarios"
    scenario_ids = {
        str(yaml.safe_load(path.read_text(encoding="utf-8"))["meta"]["id"])
        for path in sorted(scenario_root.glob("*.yaml"))
    }
    required: dict[str, tuple[str, str]] = {
        f"{model}/{scenario_id}": (model, scenario_id)
        for model in BENCHMARK_MODELS
        for scenario_id in scenario_ids
    }

    anchor_results: list[AnchorResult] = []
    per_record: dict[str, dict] = {key: {"reconstructions": []} for key in sorted(required)}
    with tempfile.TemporaryDirectory(prefix="ip12-legacy-audit-") as tmp:
        for label, commit in ANCHORS:
            resolved = _verify_commit(commit)
            worktree = Path(tmp) / f"wt-{label}"
            _worktree_add(resolved, worktree)
            try:
                rows = _recompute(worktree, python)
            finally:
                _worktree_remove(worktree)
            matched = sum(1 for v in rows.values() if v["committed"] == v["recomputed"])
            mismatched = len(rows) - matched
            anchor_results.append(
                AnchorResult(
                    label=label,
                    commit=resolved,
                    cassette_count=len(rows),
                    matched=matched,
                    mismatched=mismatched,
                    records=rows,
                )
            )
            for key, value in rows.items():
                if key not in per_record:
                    continue
                per_record[key]["reconstructions"].append(
                    {
                        "commit": resolved,
                        "label": label,
                        "matches": value["committed"] == value["recomputed"],
                        "committed_spec_hash": value["committed"],
                        "historical_transport_payload_hash": value[
                            "historical_transport_payload_hash"
                        ],
                    }
                )

    # Earliest add-commit for each required cassette file.
    for key, (model, scenario_id) in required.items():
        relative = f"tests/llm/vcr/cassettes/{model_slug(model)}/{scenario_id}.yaml"
        per_record[key]["model"] = model
        per_record[key]["scenario_id"] = scenario_id
        earliest = _earliest_commit(relative)
        per_record[key]["earliest_commit"] = earliest
        per_record[key]["historical_response_sha256"] = (
            _historical_response_digest(earliest, relative) if earliest else None
        )
        matching = next(
            (
                r
                for r in per_record[key]["reconstructions"]
                if r["commit"] == earliest and r["matches"]
            ),
            None,
        )
        per_record[key]["historical_transport_payload_hash"] = (
            matching["historical_transport_payload_hash"] if matching else None
        )

    digest = hashlib.sha256(
        json.dumps(per_record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "generated_from_revision": _git("rev-parse", "HEAD").strip(),
        "cassette_root": str(root),
        "anchors": [
            {
                "label": a.label,
                "commit": a.commit,
                "cassette_count": a.cassette_count,
                "matched": a.matched,
                "mismatched": a.mismatched,
            }
            for a in anchor_results
        ],
        "required_records": len(required),
        "records": per_record,
        "records_digest": digest,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        default="tests/llm/vcr/provenance-evidence/legacy-reconstruction.json",
    )
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()
    audit = build_audit(args.python)
    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    verified = count_qualified_records(audit["records"])
    print(
        f"legacy audit: records={audit['required_records']}, "
        f"verified={verified}, digest={audit['records_digest']}"
    )
    for anchor in audit["anchors"]:
        print(
            f"  {anchor['label']} {anchor['commit'][:7]}: "
            f"{anchor['matched']}/{anchor['cassette_count']} matched"
        )
    return 0 if verified == audit["required_records"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
