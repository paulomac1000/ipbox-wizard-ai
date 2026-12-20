from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
import requests

from python_helper.allocation_precision import audit_revenue_allocation
from scripts import benchmark_report, check_cassette_policy, vcr_precommit
from scripts.local_env import load_local_env
from scripts.record_model import (
    PAID_RUN_CONFIRMATION,
    _cassette_root,
    _rejected_root,
    _require_paid_confirmation,
)
from scripts.vcr_paths import (
    DEFAULT_REJECTED_ROOT,
    resolve_cassette_root,
    resolve_storage_path,
)
from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMClient, PaidCostLimitError, ProviderResponseError, TransportAttempt
from tests.llm.models import BENCHMARK_MODELS, model_slug
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.recorder import RecordingRejectedError, VCRRecorder

ROOT = Path(__file__).resolve().parents[2]
MODEL = "google/gemini-3-flash-preview"


def _post(*args, **kwargs):
    return requests.post(*args, **kwargs)


def _paid_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LLMClient:
    per = os.environ["LLM_MAX_COST_PER_MODEL_USD"]
    total = os.environ["LLM_MAX_TOTAL_COST_USD"]
    scope = f"paid-test-{uuid.uuid4().hex[:8]}"
    root = tmp_path / "ledger"
    AttemptLedger.new_scope(scope, per_model_limit=per, total_limit=total, root=root)
    monkeypatch.setenv("LLM_BUDGET_SCOPE_ID", scope)
    monkeypatch.setenv("LLM_ATTEMPT_LEDGER_ROOT", str(root))
    return LLMClient(enforce_cost_limits=True)


def attempt(resp, request) -> TransportAttempt:
    """Wrap a synthetic response in the real transport-attempt contract."""
    return TransportAttempt(response=resp, payload=request.api_payload())


def _request() -> LLMRequestSpec:
    return LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt="user",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )


def _scenario(tmp_path: Path) -> tuple[dict, Path]:
    scenario = {"meta": {"id": "paid-empty", "name": "Paid empty"}, "input": {}}
    path = tmp_path / "paid-empty.yaml"
    path.write_text("meta:\n  id: paid-empty\n  name: Paid empty\ninput: {}\n", encoding="utf-8")
    return scenario, path


def test_local_matrix_refuses_to_start_without_process_confirmation() -> None:
    env = os.environ.copy()
    env.pop("LLM_PAID_RUN_CONFIRMATION", None)
    result = subprocess.run(
        ["bash", "scripts/record_all_models.sh"],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "LLM_PAID_RUN_CONFIRMATION" in result.stderr
    assert "ruff" not in result.stdout


@pytest.mark.parametrize("value", [None, "", "yes", "RUN_PAID_BENCHMARK "])
def test_record_model_requires_exact_process_confirmation(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("LLM_PAID_RUN_CONFIRMATION", raising=False)
    else:
        monkeypatch.setenv("LLM_PAID_RUN_CONFIRMATION", value)
    with pytest.raises(SystemExit):
        _require_paid_confirmation(argparse.ArgumentParser())

    monkeypatch.setenv("LLM_PAID_RUN_CONFIRMATION", PAID_RUN_CONFIRMATION)
    _require_paid_confirmation(argparse.ArgumentParser())


def test_record_model_resolves_cassette_root_after_loading_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = tmp_path / "custom-cassettes"
    env_path = tmp_path / ".env"
    env_path.write_text(f"VCR_CASSETTES_ROOT={expected}\n", encoding="utf-8")

    monkeypatch.delenv("VCR_CASSETTES_ROOT", raising=False)
    load_local_env(env_path)

    assert _cassette_root() == expected


def test_record_model_normalizes_relative_storage_roots_before_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", "relative/cassettes")
    monkeypatch.setenv("VCR_REJECTED_ROOT", "relative/rejected")

    assert _cassette_root() == (tmp_path / "relative/cassettes").resolve()
    assert _rejected_root(os.environ) == (tmp_path / "relative/rejected").resolve()


def test_follow_up_tools_resolve_the_same_relative_cassette_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", "relative/cassettes")

    expected = (tmp_path / "relative/cassettes").resolve()
    assert _cassette_root() == expected
    assert resolve_cassette_root() == expected


def test_vcr_precommit_reads_the_configured_cassette_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cassette_root = (tmp_path / "custom-cassettes").resolve()
    expected_manifest = cassette_root / model_slug(MODEL) / "_manifest.yaml"
    observed: dict[str, object] = {}

    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_MODE", "playback")
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(cassette_root))

    def fake_manifest_load(path: Path, model: str) -> object:
        observed.update(path=path, model=model)
        raise FileNotFoundError("expected test stop")

    monkeypatch.setattr(
        vcr_precommit.CassetteManifest,
        "load",
        staticmethod(fake_manifest_load),
    )

    errors = vcr_precommit.validate_model(MODEL, cassette_root=cassette_root)

    assert observed == {"path": expected_manifest, "model": MODEL}
    assert errors and "invalid/missing manifest" in errors[0]
    assert Path(os.environ["VCR_CASSETTES_ROOT"]) == cassette_root


def test_benchmark_report_reads_and_validates_the_same_custom_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cassette_root = (tmp_path / "custom-cassettes").resolve()
    expected_manifest = cassette_root / model_slug(MODEL) / "_manifest.yaml"
    observed: dict[str, object] = {}

    class _Manifest:
        entries: ClassVar[dict] = {}

    def fake_manifest_load(path: Path, model: str) -> _Manifest:
        observed.update(path=path, model=model)
        return _Manifest()

    def fake_validate(model: str, *, cassette_root: Path | None = None) -> list[str]:
        observed["validated_model"] = model
        observed["validated_root"] = cassette_root
        return []

    monkeypatch.setattr(
        benchmark_report.CassetteManifest,
        "load",
        staticmethod(fake_manifest_load),
    )
    monkeypatch.setattr(benchmark_report, "validate_model", fake_validate)

    row = benchmark_report.summarize_model(MODEL, set(), cassette_root)

    assert row["complete_and_valid"] is True
    assert observed == {
        "path": expected_manifest,
        "model": MODEL,
        "validated_model": MODEL,
        "validated_root": cassette_root,
    }


def test_cassette_policy_propagates_its_effective_root_to_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cassette_root = (tmp_path / "custom-cassettes").resolve()
    model_directory = cassette_root / model_slug(MODEL)
    model_directory.mkdir(parents=True)
    (model_directory / "scenario.yaml").write_text("meta: {}\n", encoding="utf-8")
    (model_directory / "_manifest.yaml").write_text("entries: {}\n", encoding="utf-8")
    observed: list[tuple[str, Path | None]] = []

    def fake_validate(model: str, *, cassette_root: Path | None = None) -> list[str]:
        observed.append((model, cassette_root))
        return []

    def fake_verify(root: Path):
        return SimpleNamespace(complete=True)

    monkeypatch.setattr(check_cassette_policy, "validate_model", fake_validate)
    monkeypatch.setattr(check_cassette_policy, "verify_generation", fake_verify)

    assert check_cassette_policy.main(cassette_root) == 0
    assert observed == [(model, cassette_root) for model in BENCHMARK_MODELS]


def test_record_model_rejects_empty_cassette_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VCR_CASSETTES_ROOT", "")
    with pytest.raises(ValueError, match="must not be empty"):
        _cassette_root()


def test_record_model_rejects_empty_rejected_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VCR_REJECTED_ROOT", "")
    with pytest.raises(ValueError, match="must not be empty"):
        _rejected_root(os.environ)


def test_storage_resolver_rejects_empty_path_object() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        resolve_storage_path(Path(), name="VCR_CASSETTES_ROOT")


def test_default_rejected_root_is_user_scoped_temp_directory() -> None:
    assert DEFAULT_REJECTED_ROOT.parent == Path(tempfile.gettempdir())
    assert DEFAULT_REJECTED_ROOT.name.startswith("ipbox_llm_rejected_")
    assert DEFAULT_REJECTED_ROOT.name != "ipbox_llm_rejected"
    assert _rejected_root({}) == DEFAULT_REJECTED_ROOT.resolve(strict=False)


class _Response:
    headers: ClassVar[dict[str, str]] = {"x-request-id": "req-billed-empty"}
    status_code: ClassVar[int] = 200

    @staticmethod
    def raise_for_status() -> None:
        return None

    @staticmethod
    def json() -> dict:
        return {
            "id": "req-billed-empty",
            "model": MODEL,
            "choices": [
                {
                    "finish_reason": "stop",
                    "native_finish_reason": "STOP",
                    "message": {"content": None, "refusal": "provider refused"},
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 0,
                "total_tokens": 10,
                "cost": 0.12,
            },
        }


def test_billed_empty_response_is_preserved_as_rejected_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(
        "tests.llm.client.requests.post",
        lambda *args, **kwargs: _Response(),
    )

    billed = LLMClient(synthetic_transport=True, transport=_post).call({"model": MODEL})
    assert billed.content == ""
    assert billed.cost == pytest.approx(0.12)
    assert billed.provider_error.startswith("non-string content; refusal_sha256=")
    assert "provider refused" not in billed.provider_error

    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(tmp_path / "cassettes"))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(tmp_path / "rejected"))
    scenario, scenario_path = _scenario(tmp_path)
    recorder = VCRRecorder(VCRConfig())

    with pytest.raises(RecordingRejectedError, match="content is empty"):
        recorder.get_or_record(
            scenario=scenario,
            scenario_path=scenario_path,
            request=_request(),
            api_call=lambda req: attempt(billed, req),
            validate_response=json.loads,
        )

    files = list((recorder.config.rejected_root / recorder.config.model_slug).glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["metadata"]["cost"] == pytest.approx(0.12)
    assert payload["metadata"]["provider_error"] == billed.provider_error
    assert payload["response"] == ""


@pytest.mark.parametrize("rounding_steps", [True, "100", 1.9, 0, -1])
def test_rounding_steps_must_be_a_real_positive_integer(rounding_steps: object) -> None:
    stream = {
        "month": "2025-01",
        "total_revenue": 100,
        "reported_ip_revenue": 50,
        "reported_non_ip_revenue": 50,
        "work_hours": 100,
        "non_ip_hours": 50,
        "invoice_percentage": 100,
        "w_method": "time_only",
        "rounding_steps": rounding_steps,
    }
    with pytest.raises(ValueError, match="rounding_steps must be a positive integer"):
        audit_revenue_allocation([stream])


def test_positive_integer_rounding_steps_remain_supported() -> None:
    stream = {
        "month": "2025-01",
        "total_revenue": 100,
        "reported_ip_revenue": 50,
        "reported_non_ip_revenue": 50,
        "work_hours": 100,
        "non_ip_hours": 50,
        "invoice_percentage": 100,
        "w_method": "time_only",
        "rounding_steps": 2,
    }
    assert audit_revenue_allocation([stream]) == []


@pytest.mark.parametrize("mode", ["record", "none"])
def test_direct_pytest_live_modes_require_paid_confirmation_and_limits(mode: str) -> None:
    env = os.environ.copy()
    for name in (
        "LLM_PAID_RUN_CONFIRMATION",
        "LLM_MAX_COST_PER_MODEL_USD",
        "LLM_MAX_TOTAL_COST_USD",
    ):
        env.pop(name, None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "tests/llm/test_scenarios.py",
            "--run-llm",
            f"--vcr-mode={mode}",
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 4
    assert "LLM_PAID_RUN_CONFIRMATION" in result.stderr


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LLM_MAX_COST_PER_MODEL_USD", "0"),
        ("LLM_MAX_COST_PER_MODEL_USD", "-1"),
        ("LLM_MAX_COST_PER_MODEL_USD", "nan"),
        ("LLM_MAX_COST_PER_MODEL_USD", "inf"),
        ("LLM_MAX_COST_PER_MODEL_USD", ""),
        ("LLM_MAX_COST_PER_MODEL_USD", "not-a-number"),
        ("LLM_MAX_TOTAL_COST_USD", "0"),
        ("LLM_MAX_TOTAL_COST_USD", "-1"),
        ("LLM_MAX_TOTAL_COST_USD", "nan"),
        ("LLM_MAX_TOTAL_COST_USD", "inf"),
        ("LLM_MAX_TOTAL_COST_USD", ""),
        ("LLM_MAX_TOTAL_COST_USD", "not-a-number"),
    ],
)
def test_direct_pytest_live_modes_reject_invalid_limits_with_valid_confirmation(
    name: str,
    value: str,
) -> None:
    env = os.environ.copy()
    env.update(
        {
            "LLM_PAID_RUN_CONFIRMATION": "RUN_PAID_BENCHMARK",
            "LLM_MAX_COST_PER_MODEL_USD": "1",
            "LLM_MAX_TOTAL_COST_USD": "2",
            name: value,
        }
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "tests/llm/test_scenarios.py",
            "--run-llm",
            "--vcr-mode=none",
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 4
    assert name in result.stderr
    assert "finite positive number" in result.stderr


def test_direct_pytest_live_mode_accepts_complete_paid_guard_contract() -> None:
    env = os.environ.copy()
    env.update(
        {
            "LLM_PAID_RUN_CONFIRMATION": "RUN_PAID_BENCHMARK",
            "LLM_MAX_COST_PER_MODEL_USD": "1",
            "LLM_MAX_TOTAL_COST_USD": "2",
        }
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "tests/llm/test_scenarios.py",
            "--run-llm",
            "--vcr-mode=record",
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


class _PaidResponse:
    headers: ClassVar[dict[str, str]] = {"x-request-id": "req-paid-budget"}

    def __init__(
        self,
        cost: object,
        *,
        status_code: int = 200,
        json_error: Exception | None = None,
    ) -> None:
        self.cost = cost
        self.status_code = status_code
        self.json_error = json_error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"provider returned HTTP {self.status_code}", response=self)

    def json(self) -> dict:
        if self.json_error is not None:
            raise self.json_error
        return {
            "id": "req-paid-budget",
            "model": MODEL,
            "choices": [
                {
                    "finish_reason": "stop",
                    "native_finish_reason": "STOP",
                    "message": {"content": "{}"},
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 1,
                "total_tokens": 11,
                "cost": self.cost,
            },
        }


def test_direct_live_client_accounts_cost_and_blocks_after_crossing_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "0.10")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "1.00")
    calls = 0

    def post(*args: object, **kwargs: object) -> _PaidResponse:
        nonlocal calls
        calls += 1
        return _PaidResponse(0.12)

    monkeypatch.setattr("tests.llm.client.requests.post", post)
    client = _paid_client(monkeypatch, tmp_path)

    response = client.call({"model": MODEL})
    assert response.cost == pytest.approx(0.12)
    with pytest.raises(PaidCostLimitError, match="No further provider request"):
        client.raise_if_cost_limit_exceeded()
    with pytest.raises(PaidCostLimitError, match="No further provider request"):
        client.call({"model": MODEL})
    assert calls == 1


def test_direct_live_client_accounts_and_enforces_total_cost_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1.00")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "0.10")
    calls = 0

    def post(*args: object, **kwargs: object) -> _PaidResponse:
        nonlocal calls
        calls += 1
        return _PaidResponse(0.12)

    monkeypatch.setattr("tests.llm.client.requests.post", post)
    client = _paid_client(monkeypatch, tmp_path)

    client.call({"model": MODEL})
    with pytest.raises(PaidCostLimitError, match=r"total paid \$0\.120000"):
        client.raise_if_cost_limit_exceeded()
    with pytest.raises(PaidCostLimitError, match="No further provider request"):
        client.call({"model": MODEL})
    assert calls == 1


def test_direct_live_client_accounts_http_error_cost_before_reraising(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1.00")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "0.10")
    calls = 0

    def post(*args: object, **kwargs: object) -> _PaidResponse:
        nonlocal calls
        calls += 1
        return _PaidResponse(0.12, status_code=500)

    monkeypatch.setattr("tests.llm.client.requests.post", post)
    client = _paid_client(monkeypatch, tmp_path)

    with pytest.raises(requests.HTTPError, match="HTTP 500"):
        client.call({"model": MODEL})
    with pytest.raises(PaidCostLimitError, match=r"total paid \$0\.120000"):
        client.raise_if_cost_limit_exceeded()
    with pytest.raises(PaidCostLimitError, match="No further provider request"):
        client.call({"model": MODEL})
    assert calls == 1


def test_direct_live_client_fails_closed_on_unparsable_http_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "2")
    calls = 0

    def post(*args: object, **kwargs: object) -> _PaidResponse:
        nonlocal calls
        calls += 1
        return _PaidResponse(
            None,
            status_code=502,
            json_error=ValueError("provider returned HTML"),
        )

    monkeypatch.setattr("tests.llm.client.requests.post", post)
    client = _paid_client(monkeypatch, tmp_path)

    with pytest.raises(requests.HTTPError, match="HTTP 502"):
        client.call({"model": MODEL})
    with pytest.raises(PaidCostLimitError, match="could not be cost-accounted"):
        client.raise_if_cost_limit_exceeded()
    with pytest.raises(PaidCostLimitError, match="could not be cost-accounted"):
        client.call({"model": MODEL})
    assert calls == 1


def test_direct_live_client_fails_closed_when_provider_cost_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MAX_COST_PER_MODEL_USD", "1")
    monkeypatch.setenv("LLM_MAX_TOTAL_COST_USD", "2")
    calls = 0

    def post(*args: object, **kwargs: object) -> _PaidResponse:
        nonlocal calls
        calls += 1
        return _PaidResponse(None)

    monkeypatch.setattr("tests.llm.client.requests.post", post)
    client = _paid_client(monkeypatch, tmp_path)

    with pytest.raises(ProviderResponseError, match="cost is not admissible"):
        client.call({"model": MODEL})
    with pytest.raises(PaidCostLimitError, match="could not be cost-accounted"):
        client.raise_if_cost_limit_exceeded()
    with pytest.raises(PaidCostLimitError, match="could not be cost-accounted"):
        client.call({"model": MODEL})
    assert calls == 1
