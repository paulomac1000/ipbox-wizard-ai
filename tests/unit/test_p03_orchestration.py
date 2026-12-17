"""P03: real record_all_models.sh orchestration with isolated external edges."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIO = "01_basic_linear"


def _synthetic_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copytree(ROOT / "scripts", repo / "scripts")
    (repo / "scripts/verify_all_models.sh").write_text(
        "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8"
    )
    for name in ("tests", "python_helper"):
        (repo / name).symlink_to(ROOT / name)
    (repo / "pyproject.toml").symlink_to(ROOT / "pyproject.toml")
    (repo / "ipbox_algorytm.md").symlink_to(ROOT / "ipbox_algorytm.md")
    shims = tmp_path / "bin"
    shims.mkdir()
    for tool in ("ruff", "pytest"):
        shim = shims / tool
        shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        shim.chmod(0o755)
    return repo, shims


def _offline_cassettes(tmp_path: Path) -> Path:
    root = tmp_path / "cassettes"
    for source in (ROOT / "tests/llm/vcr/cassettes").iterdir():
        if not source.is_dir():
            continue
        target = root / source.name
        target.mkdir(parents=True)
        for cassette in source.glob("*.yaml"):
            (target / cassette.name).symlink_to(cassette)
    return root


def test_all_offline_batch_never_creates_ledger(tmp_path: Path) -> None:
    repo, shims = _synthetic_repo(tmp_path)
    cassettes = _offline_cassettes(tmp_path)
    ledger = tmp_path / "ledger"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{shims}:{env['PATH']}",
            "PYTHONPATH": str(repo),
            "VCR_CASSETTES_ROOT": str(cassettes),
            "VCR_REJECTED_ROOT": str(tmp_path / "rejected"),
            "LLM_ATTEMPT_LEDGER_ROOT": str(ledger),
            "LLM_PAID_RUN_CONFIRMATION": "RUN_PAID_BENCHMARK",
            "LLM_RECORDING_STARTED_AT": "1700000000",
            "OPENROUTER_API_KEY": "sk-or-v1-synthetic-not-a-real-key",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "http_proxy": "http://127.0.0.1:9",
            "https_proxy": "http://127.0.0.1:9",
            "NO_PROXY": "",
        }
    )
    for key in ("LLM_BUDGET_SCOPE_ID", "LLM_BUDGET_NEW"):
        env.pop(key, None)

    result = subprocess.run(
        [
            "bash",
            "scripts/record_all_models.sh",
            "--scenario",
            SCENARIO,
            "--max-cost-per-model-usd",
            "1",
            "--max-total-cost-usd",
            "1",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert result.returncode == 0, (result.stdout[-4000:] + result.stderr[-4000:])
    assert not ledger.exists(), "offline-only batch must not touch ledger storage"
