"""Strict JUnit XML parsing for producer evidence.

The parser rejects missing, empty, malformed, duplicate and zero-test reports and
keeps collection errors distinct from ordinary test failures. A parser default is
never allowed to turn an absent or broken report into a passing one.
"""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
SKIPPED = "skipped"


class JUnitError(RuntimeError):
    """The producer report cannot be trusted as test evidence."""


@dataclass(frozen=True, slots=True)
class TestOutcome:
    test_id: str
    outcome: str


@dataclass(frozen=True, slots=True)
class JUnitReport:
    path: Path
    outcomes: tuple[TestOutcome, ...]
    collection_errors: tuple[str, ...]

    @property
    def by_id(self) -> dict[str, TestOutcome]:
        return {outcome.test_id: outcome for outcome in self.outcomes}

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def failed(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.outcome in {FAILED, ERROR})

    @property
    def skipped(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.outcome == SKIPPED)

    @property
    def passed(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.outcome == PASSED)


def normalize_test_id(classname: str, name: str) -> str:
    """Map a pytest classname/name pair to a stable ``path.py::test`` identity."""
    if not classname or not name:
        raise JUnitError("testcase requires non-empty classname and name")
    module_path = classname.replace(".", "/")
    if not module_path.endswith(".py"):
        module_path = f"{module_path}.py"
    return f"{module_path}::{name}"


def _count(value: str, path: Path, attribute: str) -> int:
    if not value.isascii() or not value.isdigit():
        raise JUnitError(f"{path}: testsuite {attribute} is not an ASCII integer")
    return int(value)


def _validate_counts(suite: ElementTree.Element, path: Path) -> None:
    """Reject a report whose declared counts disagree with its elements."""
    cases = suite.findall("testcase")
    children = suite.findall("testsuite")
    if not cases and children:
        for attribute in ("tests", "failures", "errors", "skipped"):
            declared = suite.get(attribute)
            if declared is None:
                continue
            total = sum(_count(child.get(attribute) or "0", path, attribute) for child in children)
            if _count(declared, path, attribute) != total:
                raise JUnitError(f"{path}: nested testsuite {attribute} disagrees with children")
        return
    declared_tests = suite.get("tests")
    if declared_tests is not None and _count(declared_tests, path, "tests") != len(cases):
        raise JUnitError(f"{path}: testsuite tests count disagrees with testcases")
    actual = {
        "failures": sum(1 for case in cases if case.find("failure") is not None),
        "errors": sum(1 for case in cases if case.find("error") is not None),
        "skipped": sum(1 for case in cases if case.find("skipped") is not None),
    }
    for attribute, count in actual.items():
        declared = suite.get(attribute)
        if declared is None:
            continue
        if _count(declared, path, attribute) != count:
            raise JUnitError(f"{path}: testsuite {attribute} count disagrees with testcases")


def _outcome_of(testcase: ElementTree.Element) -> str:
    child_tags = {child.tag for child in testcase}
    # JUnit child tags are ``failure``/``error``/``skipped``; the outcome labels
    # differ, so mapping by tag name instead of outcome name is mandatory.
    if "error" in child_tags:
        return ERROR
    if "failure" in child_tags:
        return FAILED
    if "skipped" in child_tags:
        return SKIPPED
    return PASSED


def parse_junit(path: Path) -> JUnitReport:
    if not path.exists():
        raise JUnitError(f"missing producer report {path}")
    if not path.is_file() or path.stat().st_size == 0:
        raise JUnitError(f"empty producer report {path}")
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as exc:
        raise JUnitError(f"malformed producer report {path}: {exc}") from exc
    if root.tag not in {"testsuites", "testsuite"}:
        raise JUnitError(f"unexpected report root {root.tag!r} in {path}")
    for suite in root.iter("testsuite"):
        _validate_counts(suite, path)

    outcomes: list[TestOutcome] = []
    collection_errors: list[str] = []
    seen: set[str] = set()
    for testcase in root.iter("testcase"):
        classname = testcase.get("classname") or ""
        name = testcase.get("name") or ""
        if not classname:
            # pytest emits an empty classname for a collection error.
            collection_errors.append(name or "<unnamed>")
            continue
        test_id = normalize_test_id(classname, name)
        if test_id in seen:
            raise JUnitError(f"duplicate test id {test_id!r} in {path}")
        seen.add(test_id)
        outcomes.append(TestOutcome(test_id=test_id, outcome=_outcome_of(testcase)))

    if not outcomes:
        raise JUnitError(f"producer report {path} contains no executed test cases")
    return JUnitReport(
        path=path,
        outcomes=tuple(outcomes),
        collection_errors=tuple(collection_errors),
    )


def select_test(report: JUnitReport, required_id: str) -> tuple[str, TestOutcome | None]:
    """Resolve one required test id, accepting parametrized variants of one test."""
    module_path, _, test_name = required_id.partition("::")
    exact = report.by_id.get(required_id)
    if exact is not None:
        return required_id, exact
    matches = [
        outcome
        for outcome in report.outcomes
        if outcome.test_id.startswith(f"{module_path}::{test_name}[")
        or outcome.test_id == f"{module_path}::{test_name}"
    ]
    if not matches:
        return required_id, None
    if any(match.outcome in {FAILED, ERROR} for match in matches):
        return required_id, TestOutcome(required_id, ERROR)
    if any(match.outcome == SKIPPED for match in matches):
        return required_id, TestOutcome(required_id, SKIPPED)
    return required_id, TestOutcome(required_id, PASSED)
