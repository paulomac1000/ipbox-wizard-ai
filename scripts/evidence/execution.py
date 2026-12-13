"""Trusted execution environment for evidence producers, identity and collection."""

from __future__ import annotations

import os
import sys
from pathlib import Path

UNTRUSTED_ENVIRONMENT = frozenset(
    {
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
)


class ExecutionError(RuntimeError):
    """A trusted execution component is unavailable."""


def clean_environment() -> dict[str, str]:
    """Return one policy shared by producers, collection and Git identity."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_", "PYTEST_", "BASH_FUNC_", "GIT_"))
        and key not in UNTRUSTED_ENVIRONMENT
    }
    env["PYTHONNOUSERSITE"] = "1"
    return env


def producer_path() -> str:
    """Only the recording interpreter and the system binary directories."""
    return os.pathsep.join([os.path.dirname(sys.executable), "/usr/bin", "/bin"])


def _trusted(name: str, candidates: tuple[str, ...]) -> str:
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ExecutionError(f"trusted {name} executable not found in {candidates}")


def git_executable() -> str:
    return _trusted("git", ("/usr/bin/git", "/bin/git"))


def bash_executable() -> str:
    return _trusted("bash", ("/bin/bash", "/usr/bin/bash"))


def script_execution(script: Path) -> list[str]:
    return [bash_executable(), str(script.resolve())]
