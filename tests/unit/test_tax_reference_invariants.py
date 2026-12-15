"""Targeted tax invariant, boundary and property tests.

Deterministic parametrizations only (no new dependency). Each test documents
the invariant it protects and feeds the smallest sufficient input. Bounds and
historical 2019-2026 transitions follow ``docs/historical-tax-rules.md``.
"""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from python_helper.input_validation import strict_bool, strict_number
from python_helper.ipbox_calculator import (
    AllocationPolicy,
    CostItem,
    allocate_costs_monthly,
    allocate_multi_ip,
    calculate_nexus,
    calculate_overpayment,
    money,
    tax_round,
    verify_kpir_balance,
    verify_private_costs,
    verify_zus_no_double_dip,
)
from python_helper.report_metadata import source_coverage_complete
from python_helper.tax_cascade import calculate_tax_for_year
from python_helper.tax_year_rules import (
    calculate_scale_tax,
    get_tax_year_rules,
    strict_year,
    supported_years,
    validate_year_amounts,
)

# Official limits from docs/historical-tax-rules.md (IKZE - działalność).
IKZE_BUSINESS_LIMITS: dict[int, float] = {
    2019: 5718.00,
    2020: 6272.40,
    2021: 9466.20,
    2022: 10659.60,
    2023: 12483.00,
    2024: 14083.20,
    2025: 15611.40,
    2026: 16956.00,
}
HEALTH_LINEAR_LIMITS: dict[int, float] = {
    2022: 8700.00,
    2023: 10200.00,
    2024: 11600.00,
    2025: 12900.00,
    2026: 14100.00,
}


# ---------------------------------------------------------------------------
# Conservation and rounding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "weights"),
    [
        (100.00, {"a": 1, "b": 1, "c": 1}),
        (100.00, {"a": 1, "b": 2}),
        (0.03, {"a": 1, "b": 1}),
        (0.07, {"a": 1, "b": 1, "c": 1}),
        (1.00, {"a": 3, "b": 7}),
        (1234.56, {"a": 10, "b": 10, "c": 1}),
    ],
)
def test_multi_ip_split_conserves_every_grosz(total: float, weights: dict[str, float]) -> None:
    software_share = money(total) / 2  # deterministic exercise share
    if money(software_share) == 0:
        pytest.skip("software share rounds to zero; engine requires > 0")
    total_revenue = money(total) * 2
    if money(software_share) > money(total_revenue):
        pytest.skip("exercise share exceeds total revenue")
    ip_revenues = {
        name: float(money(software_share) * Decimal(str(w)) / sum(weights.values()))
        for name, w in weights.items()
    }
    drift = money(software_share) - money(sum(ip_revenues.values()))
    if drift:
        largest = max(ip_revenues, key=lambda name: ip_revenues[name])
        ip_revenues[largest] = float(money(ip_revenues[largest]) + drift)
    assert money(sum(ip_revenues.values())) == money(software_share)

    result = allocate_multi_ip(
        float(total), float(software_share), float(total_revenue), ip_revenues
    )
    allocated = money(sum(result["projects"].values()))
    assert allocated == money(result["stage1_software_share"]), (
        "largest-remainder split lost or invented money: "
        f"{result['projects']!r} != stage1 {result['stage1_software_share']!r}"
    )
    for _name, value in result["projects"].items():
        assert money(value) >= 0


def test_multi_ip_split_is_deterministic_for_equal_fractions() -> None:
    first = allocate_multi_ip(0.06, 0.01, 0.02, {"a": 0.005, "b": 0.005})
    second = allocate_multi_ip(0.06, 0.01, 0.02, {"a": 0.005, "b": 0.005})
    assert first == second
    assert first["projects"] == {"a": 0.01, "b": 0.02}


def test_money_and_tax_rounding_are_half_up() -> None:
    assert money(0.005) == Decimal("0.01")
    assert money(2.675) == Decimal("2.68")
    assert money(1.004) == Decimal("1.00")
    assert tax_round(0.5) == 1
    assert tax_round(1.4) == 1
    assert tax_round(2.5) == 3
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            money(bad)
        with pytest.raises(ValueError):
            tax_round(bad)


# ---------------------------------------------------------------------------
# Disjoint allocation
# ---------------------------------------------------------------------------


def test_mix_allocation_is_disjoint_and_conserves_amount() -> None:
    item = CostItem(description="Biuro wspólne", amount=333.33, basket="MIX")
    policy = AllocationPolicy(
        policy_id="invariant-policy",
        mix_method="custom",
        mix_key=0.3,
        justification="invariant exercise",
    )
    result = allocate_costs_monthly([item], allocation_policy=policy, w_coefficient=80.0)
    trace = result["allocation_trace"][0]
    # Independent cent arithmetic; no production rounding helper in assertions.
    assert round(trace["ip_amount"] + trace["non_ip_amount"], 2) == 333.33
    assert round(result["costs_ip"] + result["costs_non"], 2) == 333.33


def test_the_same_cost_item_instance_cannot_sit_in_two_places() -> None:
    item = CostItem(description="Podwójnie wpisany koszt", amount=100, basket="MIX")
    policy = AllocationPolicy(
        policy_id="invariant-policy",
        mix_method="custom",
        mix_key=0.5,
        justification="invariant exercise",
    )
    with pytest.raises(ValueError, match="cannot be included twice"):
        allocate_costs_monthly([item, item], allocation_policy=policy)


# ---------------------------------------------------------------------------
# NEXUS bounds and arithmetic
# ---------------------------------------------------------------------------


def test_nexus_is_bounded_between_zero_and_one() -> None:
    assert calculate_nexus(0, 0, 0, 0)["nexus"] == 0.0
    assert calculate_nexus(100)["nexus"] == 1.0
    with pytest.raises(ValueError, match="must be >= 0"):
        calculate_nexus(-1)
    for bad in (-0.1, 1.5):
        with pytest.raises(ValueError, match="between 0 and 1"):
            calculate_tax_for_year(
                2025, non_ip_income=0, ip_income=1000, nexus=bad, tax_form="skala"
            )


def test_zero_ip_income_never_creates_ip_tax() -> None:
    result = calculate_tax_for_year(
        2025, non_ip_income=1000, ip_income=0, nexus=1, tax_form="liniowy_19%"
    )
    assert result["ip_base_rounded"] == 0
    assert result["ip_tax"] == 0
    assert result["qualified_ip_income"] == 0.0


def test_nexus_ordinary_remainder_is_never_lost() -> None:
    result = calculate_tax_for_year(
        2025, non_ip_income=0, ip_income=9000, nexus=0.5, tax_form="liniowy_19%"
    )
    assert result["qualified_ip_income"] + result["ordinary_ip_income"] == 9000.0
    # Literal independent derivation: 4500 * 5% = 225; 4500 * 19% = 855.
    assert result["ip_tax"] == 225
    assert result["non_ip_tax_final"] == 855
    assert result["total_tax"] == 1080


# ---------------------------------------------------------------------------
# Single deduction (no double dip) - mutation detectors M06/M07
# ---------------------------------------------------------------------------


def test_zus_double_deduction_is_detected() -> None:
    assert verify_zus_no_double_dip(True, 0, False, 0)["status"] == "PASS"
    assert verify_zus_no_double_dip(True, 100, False, 0)["status"] == "FAIL"


def test_health_double_deduction_is_detected() -> None:
    assert verify_zus_no_double_dip(False, 0, True, 0)["status"] == "PASS"
    assert verify_zus_no_double_dip(False, 0, True, 100)["status"] == "FAIL"
    problems = verify_zus_no_double_dip(True, 100, True, 100)["problems"]
    assert problems == [
        "social security appears in KPiR and PIT deduction",
        "health contribution appears in KPiR and PIT deduction",
    ]


def test_cascade_applies_each_deduction_at_most_once() -> None:
    result = calculate_tax_for_year(
        2025,
        non_ip_income=30000,
        ip_income=0,
        nexus=0,
        tax_form="liniowy_19%",
        social_security_deduction=60000,  # larger than the base; must be capped, not doubled
    )
    assert result["ordinary_base_rounded"] == 0
    assert result["total_tax"] == 0
    deductions = [step["deduction"] for step in result["deduction_steps"]]
    assert deductions == [30000.0]


# ---------------------------------------------------------------------------
# UNKNOWN vs zero / fail-closed validation
# ---------------------------------------------------------------------------


def test_unknown_scalars_are_rejected_not_zeroed() -> None:
    for bad in (True, False, "5", "abc", None):
        with pytest.raises(ValueError):
            strict_number(bad, "field")


def test_unknown_year_is_rejected_not_mapped() -> None:
    for bad in ("2025", 2025.0, True):
        with pytest.raises(ValueError, match="must be an integer"):
            strict_year(bad)


def test_missing_coverage_is_unknown_and_never_complete() -> None:
    assert source_coverage_complete({}) is False
    assert source_coverage_complete({"coverage": None}) is False


def test_known_zero_is_accepted_while_unknown_is_rejected() -> None:
    """The two cases cannot be silently interchanged: a documented zero is a
    valid number, a missing/typed-unknown value never becomes one."""
    assert strict_number(0, "field") == 0.0
    assert strict_number(0.0, "field") == 0.0
    assert strict_number(Decimal("0.00"), "field") == 0.0
    for unknown in (True, False, "0", "", None):
        with pytest.raises(ValueError):
            strict_number(unknown, "field")


def test_closed_zero_period_is_complete_while_missing_period_is_not() -> None:
    """A closed period with zero months is genuinely complete; a missing
    declaration is UNKNOWN even when nothing is owed."""
    zero_period = {
        "coverage": {
            "expected_months": 0,
            "imported_months": 0,
            "invoices_complete": True,
            "kpir_complete": True,
            "work_records_complete": True,
            "period_closed": True,
            "confirmed_by": "synthetic-invariants",
        }
    }
    assert source_coverage_complete(zero_period) is True
    assert source_coverage_complete({}) is False


def test_boolean_flags_reject_truthy_strings() -> None:
    with pytest.raises(ValueError, match="must be a boolean"):
        strict_bool("true", "flag")
    with pytest.raises(ValueError, match="must be a boolean"):
        strict_bool(1, "flag")


# ---------------------------------------------------------------------------
# Year-specific boundaries (2019-2026)
# ---------------------------------------------------------------------------


def test_supported_year_window_is_exactly_2019_to_2026() -> None:
    assert supported_years() == tuple(range(2019, 2027))
    for bad_year in (2018, 2027, 2100):
        with pytest.raises(ValueError, match="unsupported tax year"):
            get_tax_year_rules(bad_year)


@pytest.mark.parametrize(("year", "limit"), sorted(IKZE_BUSINESS_LIMITS.items()), ids=str)
def test_ikze_limits_are_year_specific_with_exact_grosz_boundary(year: int, limit: float) -> None:
    assert validate_year_amounts(year, ikze=limit) == []
    over = round(limit + 0.01, 2)
    assert validate_year_amounts(year, ikze=over) == ["IKZE_LIMIT_EXCEEDED"]


def test_ikze_limit_of_one_year_is_rejected_for_another_year() -> None:
    assert validate_year_amounts(2025, ikze=IKZE_BUSINESS_LIMITS[2026]) == ["IKZE_LIMIT_EXCEEDED"]
    assert validate_year_amounts(2026, ikze=IKZE_BUSINESS_LIMITS[2025]) == []


@pytest.mark.parametrize(("year", "limit"), sorted(HEALTH_LINEAR_LIMITS.items()), ids=str)
def test_health_linear_limit_is_year_specific(year: int, limit: float) -> None:
    assert validate_year_amounts(year, health_income_deduction=limit) == []
    over = round(limit + 0.01, 2)
    assert validate_year_amounts(year, health_income_deduction=over) == ["HEALTH_LIMIT_EXCEEDED"]


def test_health_deduction_modes_are_year_specific() -> None:
    # 2019-2021: health is a tax credit; an income deduction is invalid.
    assert validate_year_amounts(2019, health_tax_credit=100) == []
    assert validate_year_amounts(2019, health_income_deduction=100) == ["HEALTH_MODE_INVALID"]
    # 2022+: health is an income deduction; a credit is invalid.
    assert validate_year_amounts(2022, health_tax_credit=100) == ["HEALTH_MODE_INVALID"]


def test_health_income_deduction_requires_linear_tax() -> None:
    with pytest.raises(ValueError, match="only for linear tax"):
        calculate_tax_for_year(
            2025,
            non_ip_income=10000,
            ip_income=0,
            nexus=0,
            tax_form="skala",
            health_income_deduction=100,
        )


def test_scale_boundary_at_the_second_bracket() -> None:
    assert calculate_scale_tax(2025, 120000) == 10800
    assert calculate_scale_tax(2025, 120001) == 10800
    assert calculate_scale_tax(2025, 130000) == 14000
    assert calculate_scale_tax(2025, 0) == 0


def test_historical_scale_reduction_applies_to_2019() -> None:
    # Independent derivation: 85528 * 17.75% = 15181.22; reduction 548.30;
    # 15181.22 - 548.30 = 14632.92 -> whole-PLN half-up -> 14633.
    assert calculate_scale_tax(2019, 85528) == 14633


def test_limits_that_would_silently_clip_are_rejected() -> None:
    with pytest.raises(ValueError, match="760 PLN"):
        calculate_tax_for_year(
            2025,
            non_ip_income=10000,
            ip_income=0,
            nexus=0,
            tax_form="skala",
            internet_tax_relief=760.01,
        )
    with pytest.raises(ValueError, match="thermomodernization_pool"):
        calculate_tax_for_year(
            2025,
            non_ip_income=100000,
            ip_income=0,
            nexus=0,
            tax_form="skala",
            thermomodernization_pool=53000.01,
        )
    with pytest.raises(ValueError, match="donation_limit"):
        calculate_tax_for_year(
            2025,
            non_ip_income=10000,
            ip_income=0,
            nexus=0,
            tax_form="skala",
            donations=100,
        )


# ---------------------------------------------------------------------------
# Reconciliation helpers keep failing closed
# ---------------------------------------------------------------------------


def test_kpir_reconciliation_detects_mismatch_beyond_tolerance() -> None:
    assert verify_kpir_balance(1000, 100, 1000, 100)["status"] == "PASS"
    assert verify_kpir_balance(1000, 100, 1005, 100)["status"] == "FAIL"
    assert verify_private_costs(0)["status"] == "PASS"
    assert verify_private_costs(10)["status"] == "FAIL"


def test_overpayment_settlement_is_exact() -> None:
    assert calculate_overpayment(900, 1000) == {"type": "overpayment", "amount": 100}
    assert calculate_overpayment(1000, 900) == {"type": "amount_due", "amount": 100}
    assert calculate_overpayment(1000, 1000) == {"type": "settled", "amount": 0}
    assert math.isfinite(0.0)
