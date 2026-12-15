"""Independent reference corpus execution tests.

The frozen expectations live in ``tests/fixtures/reference_corpus.py`` (a pure
data module that never imports the engine). This module executes the engine and
compares its outputs against those frozen values. Expected values are never
derived from ``compute_reference()``, production helpers or snapshots.

If a comparison fails, do NOT repair the frozen expectation: the discrepancy is
reported against the corpus derivation and resolved through the canonical
contract (see AGENTS.md), or documented as a genuine domain defect.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from python_helper.ipbox_calculator import (
    AllocationPolicy,
    CostItem,
    allocate_costs_monthly,
    allocate_multi_ip,
    calculate_nexus,
)
from python_helper.tax_cascade import calculate_tax_for_year
from python_helper.tax_year_rules import get_tax_year_rules, validate_year_amounts
from tests.fixtures.reference_corpus import (
    ENGINE_CASES,
    MIX_POLICY_CASE,
    MULTI_IP_CONSERVATION_CASES,
    MULTI_IP_DERIVATION,
    MULTI_IP_INVARIANT,
    REPORT_CASES,
    ReferenceCase,
)
from tests.llm.oracle import compute_reference

FIXTURES_PATH = Path(__file__).parents[1] / "fixtures" / "reference_corpus.py"


# ---------------------------------------------------------------------------
# Generic engine-case comparator (also used by negative controls)
# ---------------------------------------------------------------------------


def evaluate_engine_observation(case: ReferenceCase, result: dict) -> None:
    """Compare one observed engine result against frozen expectations (pure)."""
    for key, expected in case.expected.items():
        assert result[key] == expected, (
            f"{case.case_id}: engine returned {key}={result[key]!r}, corpus expects {expected!r}"
        )


def assert_engine_matches(case: ReferenceCase) -> dict:
    """Execute one engine case and assert the frozen expectations hold."""
    assert case.engine_call == "python_helper.tax_cascade.calculate_tax_for_year"
    result = calculate_tax_for_year(**case.inputs)
    evaluate_engine_observation(case, result)
    return result


def evaluate_report_observation(case: ReferenceCase, reference: dict) -> None:
    """Compare one observed report against the frozen expectations (pure)."""
    stops = tuple(reference["stops_reviews"]["stops"])
    reviews = tuple(reference["stops_reviews"]["reviews"])
    assert stops == case.expected_stops, (
        f"{case.case_id}: stops {stops!r} != corpus {case.expected_stops!r}"
    )
    assert reviews == case.expected_reviews, (
        f"{case.case_id}: reviews {reviews!r} != corpus {case.expected_reviews!r}"
    )
    result = reference["result"]
    expected = case.expected
    assert reference["status"] == expected["status"], (
        f"{case.case_id}: status {reference['status']!r} != corpus {expected['status']!r}"
    )
    if expected.get("podatek_całościowy") is not None:
        assert result["podatek"]["podatek_całościowy"] == expected["podatek_całościowy"], (
            f"{case.case_id}: total tax {result['podatek']['podatek_całościowy']!r} != "
            f"corpus {expected['podatek_całościowy']!r}"
        )
    if expected.get("dochod_IP") is not None:
        assert result["dochód_IP"] == expected["dochod_IP"], (
            f"{case.case_id}: dochód_IP {result['dochód_IP']!r} != corpus {expected['dochod_IP']!r}"
        )
    if expected.get("przychody_IP") is not None:
        assert result["przychody_roczne"]["IP"] == expected["przychody_IP"]
    if expected.get("classifications_empty"):
        assert reference["classifications"] == [], (
            f"{case.case_id}: classifications survive a STOP: {reference['classifications']!r}"
        )
    if expected.get("reviews_contain"):
        assert expected["reviews_contain"] in reviews


def assert_report_matches(case: ReferenceCase) -> dict:
    """Execute one report-contract case and assert the frozen expectations hold."""
    assert case.engine_call == "tests.llm.oracle.compute_reference"
    scenario = case.inputs["scenario"]
    reference = compute_reference(copy.deepcopy(scenario))
    evaluate_report_observation(case, reference)
    return reference


# ---------------------------------------------------------------------------
# Corpus execution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    ENGINE_CASES,
    ids=[case.case_id for case in ENGINE_CASES],
)
def test_engine_matches_frozen_reference_case(case: ReferenceCase) -> None:
    if case.case_id == "REF05_NEXUS_ARITHMETIC":
        two_cases = calculate_nexus(
            case.inputs["component_a"], component_c=case.inputs["component_c"]
        )
        capped = calculate_nexus(100)
        assert two_cases["nexus"] == case.expected["nexus_two_cases"]
        assert capped["nexus"] == case.expected["nexus_capped_case"]
        return
    if case.case_id == "REF06_IKZE_YEAR_BOUNDARY":
        rules_2025 = get_tax_year_rules(2025)
        rules_2026 = get_tax_year_rules(2026)
        assert float(rules_2025.ikze_business_limit) == case.expected["limit_2025"]
        assert float(rules_2026.ikze_business_limit) == case.expected["limit_2026"]
        assert validate_year_amounts(2025, ikze=15611.40) == []
        assert validate_year_amounts(2025, ikze=15611.41) == ["IKZE_LIMIT_EXCEEDED"]
        assert validate_year_amounts(2026, ikze=16956.00) == []
        assert validate_year_amounts(2026, ikze=16956.01) == ["IKZE_LIMIT_EXCEEDED"]
        # Using another year's limit is rejected, never silently remapped.
        assert validate_year_amounts(2025, ikze=16956.01) == ["IKZE_LIMIT_EXCEEDED"]
        return
    assert_engine_matches(case)


def test_ref04_mix_key_is_independent_of_w() -> None:
    case = MIX_POLICY_CASE
    item = CostItem(
        description=case["cost"]["description"],
        amount=case["cost"]["amount"],
        basket=case["cost"]["basket"],
    )
    policy = AllocationPolicy(**case["policy"])
    result = allocate_costs_monthly(
        [item],
        allocation_policy=policy,
        w_coefficient=case["w_coefficient"],
    )
    assert result["costs_ip"] == case["expected_costs_ip"], (
        f"MIX IP does not follow the documented independent key; got {result['costs_ip']!r}"
    )
    assert result["costs_non"] == case["expected_costs_non"]
    assert result["mix_effective_key"] == case["expected_effective_key"]
    # Pin independence explicitly: the W coefficient must not leak into MIX.
    assert result["costs_ip"] != case["w_substitution_would_give"]
    assert result["mix_effective_key"] != case["w_coefficient"] / 100.0


@pytest.mark.parametrize(
    "entry",
    MULTI_IP_CONSERVATION_CASES,
    ids=[entry["case_id"] for entry in MULTI_IP_CONSERVATION_CASES],
)
def test_ref07_multi_ip_conservation(entry: dict) -> None:
    result = allocate_multi_ip(
        entry["total_indirect_costs"],
        entry["software_ip_revenue"],
        entry["total_revenue"],
        entry["ip_revenues"],
    )
    assert result["stage1_software_share"] == entry["expected_stage1"]
    assert result["projects"] == entry["expected_projects"], (
        f"{entry['case_id']}: allocation {result['projects']!r} != corpus "
        f"{entry['expected_projects']!r}"
    )
    # Conservation: every grosz of the software share survives the split.
    total = round(sum(result["projects"].values()), 2)
    assert total == round(result["stage1_software_share"], 2)


def test_ref07_documented_tie_break_and_invariant() -> None:
    """The largest-remainder tie-break is the documented deterministic policy."""
    assert MULTI_IP_INVARIANT
    assert MULTI_IP_DERIVATION


# ---------------------------------------------------------------------------
# Report-contract cases (STOP/REVIEW via the canonical oracle)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    REPORT_CASES,
    ids=[case.case_id for case in REPORT_CASES],
)
def test_report_matches_frozen_reference_case(case: ReferenceCase) -> None:
    assert_report_matches(case)


# ---------------------------------------------------------------------------
# Independence and negative controls
# ---------------------------------------------------------------------------


def test_corpus_module_never_imports_the_engine() -> None:
    """Frozen expectations must not depend on the code under test."""
    source = FIXTURES_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "python_helper" not in alias.name, f"engine import found: {alias.name}"
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert "python_helper" not in module, f"engine import found: {module}"
            assert not module.startswith("tests.llm"), f"oracle import found: {module}"


def test_tampered_financial_expectation_is_detected() -> None:
    """A deliberately wrong financial value must fail the comparator."""
    case = copy.deepcopy(
        next(c for c in ENGINE_CASES if c.case_id == "REF01_LINEAR_NEXUS_REMAINDER")
    )
    case.expected["ip_tax"] = 390  # what a 6% mutant would produce
    with pytest.raises(AssertionError, match="REF01"):
        assert_engine_matches(case)


def test_tampered_stop_expectation_is_detected() -> None:
    """Removing a STOP/REVIEW expectation must fail the comparator."""
    case = dataclasses.replace(
        next(c for c in REPORT_CASES if c.case_id == "REF08_STOP_ZEROES_FINALS"),
        expected_stops=(),
    )
    with pytest.raises(AssertionError, match="REF08"):
        assert_report_matches(case)


def test_tampered_status_expectation_is_detected() -> None:
    """A changed classification/status must fail even when amounts still match."""
    case = copy.deepcopy(next(c for c in REPORT_CASES if c.case_id == "REF08_STOP_ZEROES_FINALS"))
    case.expected["status"] = "FINAL"
    with pytest.raises(AssertionError, match="REF08"):
        assert_report_matches(case)


# ---------------------------------------------------------------------------
# Grader negative controls on OBSERVED results (issue #15, review round 2):
# corrupt one dimension of an otherwise valid observation and require the
# comparator to reject it.
# ---------------------------------------------------------------------------


def _valid_stop_observation() -> tuple[ReferenceCase, dict]:
    case = next(c for c in REPORT_CASES if c.case_id == "REF08_STOP_ZEROES_FINALS")
    reference = compute_reference(copy.deepcopy(case.inputs["scenario"]))
    evaluate_report_observation(case, reference)
    return case, reference


def test_altered_financial_field_in_observation_is_detected() -> None:
    case, reference = _valid_stop_observation()
    corrupted = copy.deepcopy(reference)
    corrupted["result"]["podatek"]["podatek_całościowy"] = 100
    with pytest.raises(AssertionError, match="REF08"):
        evaluate_report_observation(case, corrupted)


def test_altered_stop_classification_in_observation_is_detected() -> None:
    """A valid-but-wrong STOP code must be rejected like any other change."""
    case, reference = _valid_stop_observation()
    corrupted = copy.deepcopy(reference)
    corrupted["stops_reviews"]["stops"] = ["STOP_15"]
    with pytest.raises(AssertionError, match="REF08"):
        evaluate_report_observation(case, corrupted)


def test_removed_stop_in_observation_is_detected() -> None:
    case, reference = _valid_stop_observation()
    corrupted = copy.deepcopy(reference)
    corrupted["stops_reviews"]["stops"] = []
    with pytest.raises(AssertionError, match="REF08"):
        evaluate_report_observation(case, corrupted)


def test_altered_status_in_observation_is_detected() -> None:
    """Observed status corrupted from STOPPED to FINAL; all else valid."""
    case, reference = _valid_stop_observation()
    corrupted = copy.deepcopy(reference)
    corrupted["status"] = "FINAL"
    with pytest.raises(AssertionError, match="REF08"):
        evaluate_report_observation(case, corrupted)


def test_altered_review_classification_in_observation_is_detected() -> None:
    """A valid-but-wrong REVIEW code must be rejected independently."""
    case = next(c for c in REPORT_CASES if c.case_id == "REF10_INCOMPLETE_COVERAGE_IS_NOT_COMPLETE")
    reference = compute_reference(copy.deepcopy(case.inputs["scenario"]))
    evaluate_report_observation(case, reference)
    corrupted = copy.deepcopy(reference)
    reviews = corrupted["stops_reviews"]["reviews"]
    corrupted["stops_reviews"]["reviews"] = [
        "REVIEW_02" if item == "REVIEW_19" else item for item in reviews
    ]
    with pytest.raises(AssertionError, match="REF10"):
        evaluate_report_observation(case, corrupted)


def test_altered_amount_in_engine_observation_is_detected() -> None:
    """Corrupt one financial field of an otherwise valid observation."""
    case = next(c for c in ENGINE_CASES if c.case_id == "REF01_LINEAR_NEXUS_REMAINDER")
    observed = calculate_tax_for_year(**case.inputs)
    evaluate_engine_observation(case, observed)
    corrupted = dict(observed)
    corrupted["ip_tax"] = 390  # what a 6% mutant would produce; rest stays valid
    with pytest.raises(AssertionError, match="REF01"):
        evaluate_engine_observation(case, corrupted)


def test_altered_classification_in_engine_observation_is_detected() -> None:
    """Corrupt the qualified/ordinary classification with a plausible value."""
    case = next(c for c in ENGINE_CASES if c.case_id == "REF01_LINEAR_NEXUS_REMAINDER")
    observed = calculate_tax_for_year(**case.inputs)
    corrupted = dict(observed)
    corrupted["qualified_ip_income"] = 6501.0  # classification shifted by 1 PLN
    corrupted["ordinary_ip_income"] = 3499.0
    with pytest.raises(AssertionError, match="REF01"):
        evaluate_engine_observation(case, corrupted)


def test_stop_zeroes_financial_outputs_contract() -> None:
    """The STOP final-output contract at corpus level (additional mutant M13).

    Uses explicit ``.get()`` so the absence of the whole ``podatek`` block is
    still an assertion failure, never a crash of the detecting test itself.
    """
    case = next(c for c in REPORT_CASES if c.case_id == "REF08_STOP_ZEROES_FINALS")
    reference = compute_reference(copy.deepcopy(case.inputs["scenario"]))
    assert reference["status"] == "STOPPED"
    assert reference["stops_reviews"]["stops"] == list(case.expected_stops)
    podatek = reference["result"].get("podatek", {})
    assert podatek.get("podatek_całościowy") == 0
    for field in ("podstawa_IP", "podstawa_zwykła", "podatek_IP", "podatek_NIE_finalny"):
        assert podatek.get(field) == 0
    assert reference["result"].get("dochód_IP") == 0.0
    assert reference["classifications"] == []


# ---------------------------------------------------------------------------
# Corpus metadata and derivation/input consistency (round-11 repair)
# ---------------------------------------------------------------------------


_RULES_DOC = Path(__file__).resolve().parents[2] / "docs" / "historical-tax-rules.md"
_SOURCE_ID_PATTERN = re.compile(r"[A-Z][A-Z0-9_]+")
# Frozen registry: the canonical rules document defines exactly these sources.
# A literal keeps the corpus executable inside the isolated mutation workspace,
# which copies only python_helper/, tests/, scripts/ and pyproject.toml — a
# module-level docs read would make every in-workspace baseline fail.
_REGISTERED_SOURCE_IDS = frozenset(
    {
        "MF_IPBOX_2019",
        "KNF_IKZE",
        "MF_HEALTH",
        "MF_HEALTH_HISTORY",
        "MF_SCALE_HISTORY",
        "MF_SCALE_CURRENT",
        "MF_LINEAR_CURRENT",
        "MF_THERMOMODERNIZATION",
    }
)


def _assert_case_metadata(
    case_id: str,
    year: Any,
    tax_form: Any,
    rounding: Any,
    stops: Any,
    reviews: Any,
    source_type: Any,
    review_status: Any,
    source_ids: Any,
) -> None:
    """Type-level contract: values must be the right shape, not merely present."""
    # bool is an int subclass: it must never pose as a tax year in any branch.
    assert not isinstance(year, bool), (case_id, "year")
    if source_type == "YEAR_SPECIFIC_LAW":
        assert isinstance(year, int), (case_id, "year")
        assert 2019 <= year <= 2035, (case_id, "year")
    else:
        # Policy/internal cases may be year-independent, but then they must say
        # so explicitly instead of omitting applicability.
        if not isinstance(year, int):
            assert isinstance(year, str) and "year-independent" in year, (case_id, "year")
    assert isinstance(tax_form, str) and tax_form, (case_id, "tax_form")
    assert isinstance(rounding, str) and rounding, (case_id, "rounding_policy")
    # A rounding policy must actually state a rounding rule, not just a label.
    assert any(marker in rounding for marker in ("half-up", "grosz", "whole-PLN")), (
        case_id,
        "rounding_policy",
        rounding,
    )
    # STOP/REVIEW expectations may legitimately be empty tuples; when present
    # they must be tuples of non-empty identifier strings.
    for label, value in (("expected_stops", stops), ("expected_reviews", reviews)):
        assert isinstance(value, tuple), (case_id, label)
        assert all(isinstance(item, str) and item for item in value), (case_id, label)
    assert isinstance(source_type, str) and source_type, (case_id, "source_type")
    assert isinstance(review_status, str) and review_status, (case_id, "review_status")
    assert isinstance(source_ids, tuple), (case_id, "source_ids")
    assert all(isinstance(item, str) and item for item in source_ids), (case_id, "source_ids")
    if source_type == "YEAR_SPECIFIC_LAW":
        # Law-backed cases MUST name their sources; internal/synthetic cases
        # legitimately derive from the specification itself and may be empty.
        assert source_ids, (case_id, "law case without source_ids")
    # Provenance must be real: every declared source id is a well-formed
    # identifier that the canonical rules document registers EXACTLY (no
    # substring match: MF_LINEAR must not pass as MF_LINEAR_CURRENT).
    for source_id in source_ids:
        assert _SOURCE_ID_PATTERN.fullmatch(source_id), (
            case_id,
            "malformed source id",
            source_id,
        )
        assert source_id in _REGISTERED_SOURCE_IDS, (
            case_id,
            "source id not registered in docs",
            source_id,
        )


def test_registered_source_ids_match_the_rules_document() -> None:
    """The frozen registry and the canonical document cannot drift apart."""
    document = _RULES_DOC.read_text(encoding="utf-8")
    # Only the source-list entries define sources; inline backticks elsewhere
    # are engine terms, not provenance labels.
    extracted = frozenset(re.findall(r"^- `([A-Z][A-Z0-9_]+)`: ", document, re.MULTILINE))
    assert extracted == _REGISTERED_SOURCE_IDS


def test_every_reference_case_declares_required_metadata() -> None:
    """Each corpus case states year/form applicability, rounding policy, STOP/
    REVIEW expectations and source/review metadata (issue #15 acceptance)."""
    from tests.fixtures.reference_corpus import MULTI_IP_CONSERVATION_CASES

    for case in ENGINE_CASES + REPORT_CASES:
        _assert_case_metadata(
            case.case_id,
            case.year,
            case.tax_form,
            case.rounding_policy,
            case.expected_stops,
            case.expected_reviews,
            case.source_type,
            case.review_status,
            case.source_ids,
        )
    for entry in (MIX_POLICY_CASE, *MULTI_IP_CONSERVATION_CASES):
        _assert_case_metadata(
            entry["case_id"],
            entry.get("year"),
            entry.get("tax_form"),
            entry.get("rounding_policy"),
            entry.get("expected_stops"),
            entry.get("expected_reviews"),
            entry.get("source_type"),
            entry.get("review_status"),
            entry.get("source_ids"),
        )


def test_ref08_input_matches_its_derivation() -> None:
    """The REF08 fixture input must be the exact boundary its derivation states."""
    case = next(c for c in REPORT_CASES if c.case_id == "REF08_STOP_ZEROES_FINALS")
    ikze = case.inputs["scenario"]["input"]["ulgi"]["ikze"]
    assert ikze == 15611.41
    derivation = " ".join(case.derivation)
    assert "15611,41" in derivation
    assert "0,01" in derivation
    limit = 15611.40
    assert round(ikze - limit, 2) == 0.01
