"""P06: VCR persistence failures must surface and leave no accepted artifact."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.llm.vcr.cassette import Cassette, CassetteManifest
from tests.llm.vcr.recorder import VCRRecorder

ROOT = Path(__file__).resolve().parents[2]
CASSETTES = ROOT / "tests/llm/vcr/cassettes/google_gemini_3_flash_preview"


def test_cassette_save_failure_leaves_no_file(tmp_path: Path, monkeypatch) -> None:
    cassette = Cassette.load(CASSETTES / "01_basic_linear.yaml")
    target = tmp_path / "out.yaml"

    def failing(self, *args, **kwargs):
        raise OSError(5, "EIO")

    monkeypatch.setattr(Path, "write_text", failing)
    with pytest.raises(OSError):
        cassette.save(target)
    assert not target.exists()


def test_manifest_save_failure_leaves_no_file(tmp_path: Path, monkeypatch) -> None:
    manifest = CassetteManifest.load(CASSETTES / "_manifest.yaml", "google/gemini-3-flash-preview")
    target = tmp_path / "manifest.yaml"

    def failing(self, *args, **kwargs):
        raise OSError(5, "EIO")

    monkeypatch.setattr(Path, "write_text", failing)
    with pytest.raises(OSError):
        manifest.save(target)
    assert not target.exists()


def test_rejected_diagnostics_save_failure_surfaces(tmp_path: Path, monkeypatch) -> None:
    recorder = object.__new__(VCRRecorder)
    recorder.config = SimpleNamespace(rejected_root=tmp_path, model_slug="m", model="m")
    response = SimpleNamespace(
        content="{}",
        request_id=None,
        returned_model="m",
        finish_reason="stop",
        native_finish_reason="STOP",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.1,
        provider_error=None,
    )

    def failing(self, *args, **kwargs):
        raise OSError(5, "EIO")

    monkeypatch.setattr(Path, "open", failing)
    with pytest.raises(OSError):
        recorder._save_rejected({"meta": {"id": "s"}}, "hash", response, "reason")
    assert not any(tmp_path.rglob("*.json"))
