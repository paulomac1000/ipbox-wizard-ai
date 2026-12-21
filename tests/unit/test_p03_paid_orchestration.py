"""P03: real paid-path orchestration through record_all_models.sh.

External transport is replaced by tests/unit/_fake_py/requests.py; every other
layer (shell orchestration, record_model, ledger, VCR recorder, pytest) is real.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from tests.llm.models import BENCHMARK_MODELS, model_slug

ROOT = Path(__file__).resolve().parents[2]
FAKE_PY = Path(__file__).resolve().parent / "_fake_py"
SCENARIO = "01_basic_linear"
REAL_CASSETTES = ROOT / "tests/llm/vcr/cassettes"


def _scenario_content() -> str:
    data = yaml.safe_load(
        (REAL_CASSETTES / "google_gemini_3_flash_preview" / f"{SCENARIO}.yaml").read_text(
            encoding="utf-8"
        )
    )
    return data["response"]


def _build_repo(tmp_path: Path, counts: dict[str, int]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copytree(ROOT / "scripts", repo / "scripts")
    (repo / "scripts/verify_all_models.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
    (repo / "scripts/benchmark_report.py").write_text("raise SystemExit(0)\n")
    shims = tmp_path / "bin"
    shims.mkdir()
    for tool in ("ruff", "pytest"):
        shim = shims / tool
        shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        shim.chmod(0o755)
    (repo / "tests").mkdir()
    for entry in (ROOT / "tests").iterdir():
        if entry.name != "llm":
            (repo / "tests" / entry.name).symlink_to(entry)
    (repo / "tests/llm").mkdir()
    for entry in (ROOT / "tests/llm").iterdir():
        if entry.name != "vcr":
            (repo / "tests/llm" / entry.name).symlink_to(entry)
    (repo / "tests/llm/vcr").mkdir()
    for entry in (ROOT / "tests/llm/vcr").iterdir():
        # cassettes are rebuilt per test; the publication coordination area
        # (staging, journals, locks) must be per-fixture, never the real one.
        if entry.name not in {"cassettes", ".vcr-publication"}:
            (repo / "tests/llm/vcr" / entry.name).symlink_to(entry)
    cassettes = repo / "tests/llm/vcr/cassettes"
    cassettes.mkdir()
    for slug, count in counts.items():
        target = cassettes / slug
        target.mkdir()
        source = REAL_CASSETTES / slug
        if count:
            shutil.copy2(source / "_manifest.yaml", target / "_manifest.yaml")
        for index, cassette in enumerate(sorted(source.glob("*.yaml"))):
            if cassette.name == "_manifest.yaml" or index >= count:
                continue
            (target / cassette.name).symlink_to(cassette)
    for name in ("python_helper",):
        (repo / name).symlink_to(ROOT / name)
    for name in ("pyproject.toml", "ipbox_algorytm.md"):
        (repo / name).symlink_to(ROOT / name)
    _adopt_fixture_generation(repo)
    return repo


def _adopt_fixture_generation(repo: Path) -> None:
    """Publish the fixture collection as one accepted generation (#14).

    Readers and policy verify the generation marker; a fixture collection built
    from symlinked real cassettes must therefore be adopted exactly like a
    real accepted collection.
    """
    sys.path.insert(0, str(ROOT))
    from tests.llm.vcr.publication import (
        compute_collection_digest,
        discard_candidate_view,
        promote,
        stage_candidate_view,
    )

    root = repo / "tests/llm/vcr/cassettes"
    coordination = root.parent / ".vcr-publication"
    view = stage_candidate_view(root, coordination, "fixture-adopt", {})
    digest = compute_collection_digest(view)
    try:
        promote(
            view,
            root,
            coordination,
            publication_kind="ADOPT",
            complete=True,
            engine_source_hash="0" * 64,
            models=tuple(sorted(path.name for path in root.iterdir() if path.is_dir())),
            required_scenarios=46,
            validated_digest=digest,
            base_generation_id=None,
            op_id="fixture-adopt",
        )
    finally:
        discard_candidate_view(view)


def _env(tmp_path: Path, repo: Path, *, cost: str | None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{tmp_path / 'bin'}:{env['PATH']}",
            "PYTHONPATH": f"{FAKE_PY}:{repo}",
            "VCR_CASSETTES_ROOT": str(repo / "tests/llm/vcr/cassettes"),
            "VCR_REJECTED_ROOT": str(tmp_path / "rejected"),
            "LLM_ATTEMPT_LEDGER_ROOT": str(tmp_path / "ledger"),
            "LLM_PAID_RUN_CONFIRMATION": "RUN_PAID_BENCHMARK",
            "LLM_RECORDING_STARTED_AT": "1700000000",
            "OPENROUTER_API_KEY": "sk-or-v1-synthetic-not-a-real-key",
            "FAKE_LLM_CONTENT": _scenario_content(),
            "FAKE_POST_LOG": str(tmp_path / "posts.log"),
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "",
        }
    )
    if cost is not None:
        env["FAKE_LLM_COST"] = cost
    return env


def _staging_scope(repo: Path) -> str:
    import hashlib

    resolved = (repo / "tests/llm/vcr/cassettes").resolve(strict=False)
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]


def _clear_staged(repo: Path, slug: str) -> None:
    """Force a missing-cassette state under the staged-candidate contract (#14).

    Individual recordings land in the ROOT-SCOPED coordination staging area;
    removing only the accepted copies no longer makes a scenario missing for
    recording.
    """
    staged = repo / "tests/llm/vcr/.vcr-publication/staging/record" / _staging_scope(repo) / slug
    if staged.is_dir():
        shutil.rmtree(staged)


def _run(repo: Path, env: dict[str, str], total: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            "scripts/record_all_models.sh",
            "--scenario",
            SCENARIO,
            "--max-cost-per-model-usd",
            "1",
            "--max-total-cost-usd",
            total,
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )


def _models() -> list[str]:
    return [model_slug(model) for model in BENCHMARK_MODELS]


def test_new_scope_records_only_missing_model(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="0.1")
    env["LLM_BUDGET_SCOPE_ID"] = "p03-new"
    env["LLM_BUDGET_NEW"] = "1"

    result = _run(repo, env, total="1")
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    assert "NEW budget scope p03-new" in result.stdout
    assert "incomplete_outcomes=0" in result.stdout
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1

    from tests.llm.attempt_ledger import AttemptLedger

    summary = AttemptLedger.summary("p03-new", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["known_total"] == "0.1"
    assert list(summary["per_model"]) == [BENCHMARK_MODELS[0]]


def test_exact_boundary_allows_one_then_resume_blocks(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="0.25")
    env["LLM_BUDGET_SCOPE_ID"] = "p03-bound"
    env["LLM_BUDGET_NEW"] = "1"

    first = _run(repo, env, total="0.25")
    assert first.returncode == 0, first.stdout[-4000:] + first.stderr[-4000:]
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1

    from tests.llm.attempt_ledger import AttemptLedger

    assert AttemptLedger.summary("p03-bound", tmp_path / "ledger")["known_total"] == "0.25"

    # Force the next process to see a missing cassette under the same scope.
    model_dir = repo / "tests/llm/vcr/cassettes" / slugs[0]
    for cassette in model_dir.glob("*.yaml"):
        cassette.unlink()
    _clear_staged(repo, slugs[0])
    env.pop("LLM_BUDGET_NEW", None)

    second = _run(repo, env, total="0.25")
    assert second.returncode == 1
    assert "COST GUARD" in second.stderr
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1
    assert AttemptLedger.summary("p03-bound", tmp_path / "ledger")["known_total"] == "0.25"


def test_overshoot_blocks_before_transport(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="0.25")
    env["LLM_BUDGET_SCOPE_ID"] = "p03-over"
    env["LLM_BUDGET_NEW"] = "1"

    result = _run(repo, env, total="0.1")
    assert result.returncode == 1
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1

    from tests.llm.attempt_ledger import AttemptLedger

    # The crossing request is accounted at its real cost; no further request starts.
    assert AttemptLedger.summary("p03-over", tmp_path / "ledger")["known_total"] == "0.25"


def test_missing_scope_fails_closed_without_transport(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="0.1")
    env["LLM_BUDGET_SCOPE_ID"] = "p03-missing"
    env.pop("LLM_BUDGET_NEW", None)

    result = _run(repo, env, total="1")
    assert result.returncode == 1
    assert not (tmp_path / "posts.log").exists()
    assert not (tmp_path / "ledger").exists()


def test_unknown_cost_persists_unresolved_and_blocks_retry(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="not-a-number")
    env["LLM_BUDGET_SCOPE_ID"] = "p03-unknown"
    env["LLM_BUDGET_NEW"] = "1"

    first = _run(repo, env, total="1")
    assert first.returncode == 1
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1

    from tests.llm.attempt_ledger import AttemptLedger

    summary = AttemptLedger.summary("p03-unknown", tmp_path / "ledger")
    assert summary["integrity"] == "complete"
    assert summary["known_total"] == "0"
    assert summary["unresolved"] == 1

    # A retry in the same scope must not start another physical attempt.
    env.pop("LLM_BUDGET_NEW", None)
    model_dir = repo / "tests/llm/vcr/cassettes" / slugs[0]
    for cassette in model_dir.glob("*.yaml"):
        cassette.unlink()
    _clear_staged(repo, slugs[0])
    second = _run(repo, env, total="1")
    assert second.returncode == 1
    assert len((tmp_path / "posts.log").read_text().splitlines()) == 1


def test_paid_batch_without_explicit_scope_is_refused(tmp_path: Path) -> None:
    slugs = _models()
    counts = {slug: 46 for slug in slugs}
    counts[slugs[0]] = 0
    repo = _build_repo(tmp_path, counts)
    env = _env(tmp_path, repo, cost="0.1")
    env.pop("LLM_BUDGET_SCOPE_ID", None)
    env.pop("LLM_BUDGET_NEW", None)

    result = _run(repo, env, total="1")
    assert result.returncode == 3
    assert "never a budget authorization" in result.stderr
    assert not (tmp_path / "posts.log").exists()
    assert not (tmp_path / "ledger").exists()


def test_workflow_upload_allowlist_excludes_private_scratch() -> None:
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/llm-benchmark.yml").read_text(encoding="utf-8")
    )
    paths: list[str] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("actions/upload-artifact"):
                paths.extend(step.get("with", {}).get("path", "").splitlines())
    paths = [entry.strip() for entry in paths if entry.strip()]
    assert any(entry == "reports/paid-accounting-summary.json" for entry in paths)
    assert any(entry == "reports/evidence/" for entry in paths)
    assert "reports/" not in paths, "blanket reports/ upload must stay removed"
    private_marker = "reports/private-scratch.txt"
    assert not any(entry.endswith(private_marker) or entry == "reports/" for entry in paths)
