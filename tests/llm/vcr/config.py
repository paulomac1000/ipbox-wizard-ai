"""Safe VCR configuration for LLM benchmark recordings."""

from __future__ import annotations

from enum import Enum
from os import environ
from pathlib import Path

from scripts.vcr_paths import resolve_cassette_root, resolve_rejected_root
from tests.llm.vcr.publication import record_scope_dir_for

from ..models import DEFAULT_MODEL, get_model_profile, model_slug


class VCRMode(str, Enum):
    PLAYBACK = "playback"
    RECORD = "record"
    NONE = "none"


class VCRConfig:
    def __init__(self) -> None:
        self.mode = VCRMode(environ.get("VCR_MODE", "playback"))
        self.provider = environ.get("LLM_PROVIDER", "openrouter")
        if self.provider != "openrouter":
            raise ValueError("Only OpenRouter is supported by the benchmark harness")
        self.model = environ.get("LLM_MODEL", DEFAULT_MODEL)
        self.profile = get_model_profile(self.model)
        self.cassettes_root = resolve_cassette_root(environ=environ)
        self.rejected_root = resolve_rejected_root(environ=environ)

    @property
    def model_slug(self) -> str:
        return model_slug(self.model)

    @property
    def model_directory(self) -> Path:
        return self.cassettes_root / self.model_slug

    @property
    def manifest_path(self) -> Path:
        return self.model_directory / "_manifest.yaml"

    def cassette_path(self, scenario_id: str) -> Path:
        return self.model_directory / f"{scenario_id}.yaml"

    # --- staged candidate locations (#14) --------------------------------
    # Record mode never writes the accepted root: every cassette and manifest
    # lands in the staged candidate directory until a validated promotion.

    @property
    def staging_record_root(self) -> Path:
        """Staged-candidate root scoped to THIS accepted root (#14).

        Sibling roots sharing one ``VCR_STAGING_ROOT`` get disjoint recording
        namespaces; locks and journals stay under their own root-scoped
        authority.
        """
        return record_scope_dir_for(self.cassettes_root)

    @property
    def staging_model_directory(self) -> Path:
        return self.staging_record_root / self.model_slug

    @property
    def staged_manifest_path(self) -> Path:
        return self.staging_model_directory / "_manifest.yaml"

    def staged_cassette_path(self, scenario_id: str) -> Path:
        return self.staging_model_directory / f"{scenario_id}.yaml"

    @property
    def is_playback(self) -> bool:
        return self.mode is VCRMode.PLAYBACK

    @property
    def is_record(self) -> bool:
        return self.mode is VCRMode.RECORD

    @property
    def is_none(self) -> bool:
        return self.mode is VCRMode.NONE

    @property
    def needs_api_key(self) -> bool:
        return not self.is_playback
