"""Canonical producer contracts.

A required gate may only be satisfied by the command that actually implements it,
with the required scope and artifacts. A receipt named ``unit-tests`` whose argv is
``true`` is not evidence for the unit gate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

# Flags that would silently narrow a collection instead of running the full scope.
FORBIDDEN_PYTEST_SELECTORS = frozenset(
    {"-k", "-x", "--maxfail", "--deselect", "--lf", "--ff", "--last-failed", "--stepwise"}
)


@dataclass(frozen=True, slots=True)
class ProducerContract:
    name: str
    command: tuple[str, ...]
    required_tokens: tuple[str, ...]
    artifacts: tuple[str, ...]
    forbidden_tokens: tuple[str, ...] = ()
    allowed_options: tuple[str, ...] = ()
    unique_options: tuple[tuple[str, str], ...] = ()
    output_bindings: tuple[tuple[str, str], ...] = ()
    forbid_pytest_selectors: bool = False

    def __post_init__(self) -> None:
        if not self.name or not self.command:
            raise ValueError(f"producer contract {self.name!r} is incomplete")


PREFIX = "python"

PRODUCER_CONTRACTS: tuple[ProducerContract, ...] = (
    ProducerContract(
        name="unit-tests",
        command=(PREFIX, "-m", "pytest", "tests/unit"),
        required_tokens=("--junitxml", "--cov=python_helper", "--cov-fail-under=90"),
        artifacts=("unit.junit.xml", "mutation-campaign.json"),
        forbidden_tokens=("--run-llm", "--vcr-mode", "--no-cov"),
        allowed_options=(
            "--cov",
            "--cov-report",
            "--cov-fail-under",
            "--junitxml",
            "-q",
        ),
        unique_options=(("--cov", "python_helper"), ("--cov-fail-under", "90")),
        output_bindings=(("--junitxml", "unit.junit.xml"),),
        forbid_pytest_selectors=True,
    ),
    ProducerContract(
        name="free-suite",
        command=(PREFIX, "-m", "pytest", "tests"),
        required_tokens=("--junitxml",),
        artifacts=("free-suite.junit.xml",),
        forbidden_tokens=("--run-llm", "--vcr-mode", "--no-cov"),
        allowed_options=("--junitxml", "-q"),
        output_bindings=(("--junitxml", "free-suite.junit.xml"),),
        forbid_pytest_selectors=True,
    ),
    ProducerContract(
        name="cassette-policy",
        command=(PREFIX, "scripts/check_cassette_policy.py"),
        required_tokens=(),
        artifacts=(),
        forbidden_tokens=("--cassette-root",),
        allowed_options=(),
        # Cassette policy writes no artifact; the exit code is the observed result.
    ),
    ProducerContract(
        name="vcr-precommit",
        command=(PREFIX, "scripts/vcr_precommit.py"),
        required_tokens=("--all-models",),
        artifacts=(),
        allowed_options=("--all-models",),
    ),
    ProducerContract(
        name="benchmark-report",
        command=(PREFIX, "scripts/benchmark_report.py"),
        required_tokens=("--output",),
        artifacts=("benchmark-summary.json",),
        allowed_options=("--output",),
        output_bindings=(("--output", "benchmark-summary.json"),),
    ),
    ProducerContract(
        name="playback-all",
        command=("scripts/verify_all_models.sh",),
        required_tokens=(),
        artifacts=("playback-manifest.json",),
        allowed_options=(),
    ),
)

CONTRACT_BY_NAME = {contract.name: contract for contract in PRODUCER_CONTRACTS}


def normalize_argv(argv: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Normalize the executable and script prefix without changing semantics."""
    if not argv:
        return ()
    normalized = list(argv)
    first = normalized[0]
    if first.startswith("./"):
        normalized[0] = first[2:]
    marker = "/scripts/"
    if marker in first:
        normalized[0] = "scripts/" + first[first.rfind(marker) + len(marker) :]
    if normalized and re.fullmatch(r"python3(?:\.\d+)?|python", PurePosixPath(normalized[0]).name):
        normalized[0] = PREFIX
    return tuple(normalized)


def contract_problems(name: str, argv: tuple[str, ...] | list[str]) -> list[str]:
    """Return every way a receipt argv fails its producer contract."""
    contract = CONTRACT_BY_NAME.get(name)
    if contract is None:
        return [f"{name}: no canonical producer contract"]
    normalized = normalize_argv(list(argv))
    problems: list[str] = []
    if normalized[: len(contract.command)] != contract.command:
        problems.append(
            f"{name}: command must start with {' '.join(contract.command)}, "
            f"got {' '.join(normalized[: len(contract.command)]) or '<empty>'}"
        )
    for token in contract.required_tokens:
        if not any(item == token or item.startswith(f"{token}=") for item in normalized):
            problems.append(f"{name}: required argument {token} is missing")
    for token in contract.forbidden_tokens:
        if any(item == token or item.startswith(f"{token}=") for item in normalized):
            problems.append(f"{name}: forbidden argument {token} is present")
    for option, expected in contract.unique_options:
        values: list[str | None] = []
        for item in normalized:
            if item == option:
                values.append(None)
            elif item.startswith(f"{option}="):
                values.append(item.split("=", 1)[1])
        if values != [expected]:
            problems.append(f"{name}: {option} must appear exactly once with value {expected!r}")
    for item in normalized[len(contract.command) :]:
        if item.startswith("-"):
            if not any(
                item == option or item.startswith(f"{option}=")
                for option in contract.allowed_options
            ):
                problems.append(f"{name}: undeclared option {item!r}")
        else:
            problems.append(f"{name}: unexpected positional argument {item!r}")
    if contract.forbid_pytest_selectors:
        used: set[str] = set()
        for item in normalized:
            if item in FORBIDDEN_PYTEST_SELECTORS:
                used.add(item)
            elif item.startswith(("--deselect=", "--maxfail=", "--lf=", "--last-failed=")):
                used.add(item.split("=", 1)[0])
            elif item.startswith("-k") and item != "-k" and not item.startswith("--"):
                used.add("-k")
        pytest_index = normalized.index("pytest") if "pytest" in normalized else -1
        if pytest_index >= 0 and "-m" in normalized[pytest_index + 1 :]:
            used.add("-m")
        if used:
            problems.append(f"{name}: test selection arguments are forbidden: {sorted(used)}")
    return problems


def required_artifacts(name: str) -> tuple[str, ...]:
    contract = CONTRACT_BY_NAME.get(name)
    return () if contract is None else contract.artifacts


def contract_names() -> tuple[str, ...]:
    return tuple(contract.name for contract in PRODUCER_CONTRACTS)
