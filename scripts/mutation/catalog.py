"""Frozen catalog of domain mutations for the bounded issue #15 campaign.

Every entry is registered BEFORE execution: the exact file, the exact unique
baseline snippet (``find``), the minimal semantic replacement (``replace``),
the targeted domain test that must kill it and the business assertion that
detects the changed behavior. Equivalent or inapplicable mutants must be
replaced with evidence, not silently dropped.

The catalog is deliberately frozen: a campaign run records
``catalog_digest`` = SHA-256 over the canonical JSON of this tuple, and the
validator rejects artifacts produced from a different catalog.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

MANDATORY_MUTANT_IDS: tuple[str, ...] = tuple(f"M{i:02d}" for i in range(1, 13))


@dataclass(frozen=True, slots=True)
class MutantSpec:
    mutant_id: str
    title: str
    family: str
    file: str
    find: str
    replace: str
    detecting_test: str
    detecting_assertion: str
    rationale: str


CORPUS = "tests/unit/test_independent_reference_corpus.py"
INVARIANTS = "tests/unit/test_tax_reference_invariants.py"

MUTANT_CATALOG: tuple[MutantSpec, ...] = (
    MutantSpec(
        mutant_id="M01",
        title="IP Box rate 5% -> 6%",
        family="tax_rate",
        file="python_helper/tax_cascade.py",
        find='ip_tax_before_credits = tax_round(Decimal(ip_base) * Decimal("0.05"))',
        replace='ip_tax_before_credits = tax_round(Decimal(ip_base) * Decimal("0.06"))',
        detecting_test=f"{CORPUS}::test_engine_matches_frozen_reference_case[REF01_LINEAR_NEXUS_REMAINDER]",
        detecting_assertion=(
            "corpus REF01 expects ip_tax == 325 for ip_base 6500; a 6% rate yields 390"
        ),
        rationale="The 5% IP Box rate is the core preferential rate; every corpus case pins it.",
    ),
    MutantSpec(
        mutant_id="M02",
        title="NEXUS 1.3 multiplier removed",
        family="nexus_formula",
        file="python_helper/ipbox_calculator.py",
        find='result = min(1.0, ((values["A"] + values["B"]) * 1.3) / denominator)',
        replace='result = min(1.0, ((values["A"] + values["B"])) / denominator)',
        detecting_test=f"{CORPUS}::test_engine_matches_frozen_reference_case[REF05_NEXUS_ARITHMETIC]",
        detecting_assertion=(
            "corpus REF05 expects nexus 0.65 for A=50,C=50; without the multiplier the "
            "engine returns 0.5"
        ),
        rationale=(
            "The 1.3 bonus for own+unrelated R&D cost baskets is the documented NEXUS formula."
        ),
    ),
    MutantSpec(
        mutant_id="M03",
        title="NEXUS cap at 1 removed",
        family="nexus_formula",
        file="python_helper/ipbox_calculator.py",
        find='result = min(1.0, ((values["A"] + values["B"]) * 1.3) / denominator)',
        replace='result = ((values["A"] + values["B"]) * 1.3) / denominator',
        detecting_test=f"{CORPUS}::test_engine_matches_frozen_reference_case[REF05_NEXUS_ARITHMETIC]",
        detecting_assertion=(
            "corpus REF05 expects nexus capped at 1.0 for A=100; the uncapped engine returns 1.3"
        ),
        rationale="min(1, ...) keeps the qualified-income ratio a ratio; the cap is contractual.",
    ),
    MutantSpec(
        mutant_id="M04",
        title="Ordinary taxation of the non-qualified IP remainder omitted",
        family="ordinary_remainder",
        file="python_helper/tax_cascade.py",
        find='ordinary_business_before_deductions = values["non_ip_income"] + ordinary_ip_income',
        replace='ordinary_business_before_deductions = values["non_ip_income"]',
        detecting_test=f"{CORPUS}::test_engine_matches_frozen_reference_case[REF01_LINEAR_NEXUS_REMAINDER]",
        detecting_assertion=(
            "corpus REF01 expects ordinary_base 3500, non_ip_tax_final 665 and total 990; "
            "the mutant keeps only the IP tax, so the total drops to 325 and the ordinary "
            "base drops to 0"
        ),
        rationale=(
            "IP income outside NEXUS must remain ordinary business income (#1/#2 regression)."
        ),
    ),
    MutantSpec(
        mutant_id="M05",
        title="Explicit MIX key substituted with the W coefficient",
        family="mix_allocation",
        file="python_helper/ipbox_calculator.py",
        find="key, method, source = resolve_mix_key(item, allocation_policy)",
        replace=(
            'key, method, source = ((w_coefficient or 0.0) / 100.0, "czasowa_W", '
            '"mutation_w_substitution")'
        ),
        detecting_test=f"{CORPUS}::test_ref04_mix_key_is_independent_of_w",
        detecting_assertion=(
            "corpus REF04 expects MIX IP 450.0 with explicit key 0.9; substituting W=87.5% "
            "yields 437.5 (the #1/#2 MIX-vs-W regression)"
        ),
        rationale=(
            "Revenue, W, MIX and NEXUS are independent decisions; W must never "
            "replace an explicit MIX key."
        ),
    ),
    MutantSpec(
        mutant_id="M06",
        title="Social (ZUS) double deduction allowed",
        family="double_deduction",
        file="python_helper/ipbox_calculator.py",
        find=(
            "    if social_security_in_kpir and social:\n"
            '        problems.append("social security appears in KPiR and PIT deduction")\n'
        ),
        replace="",
        detecting_test=f"{INVARIANTS}::test_zus_double_deduction_is_detected",
        detecting_assertion=(
            "TEST_3 must FAIL when social security is both in KPiR and deducted in PIT"
        ),
        rationale=(
            "A contribution may be deducted exactly once; the detector is the no-double-dip guard."
        ),
    ),
    MutantSpec(
        mutant_id="M07",
        title="Health contribution double deduction allowed",
        family="double_deduction",
        file="python_helper/ipbox_calculator.py",
        find=(
            "    if health_in_kpir and health:\n"
            '        problems.append("health contribution appears in KPiR and PIT deduction")\n'
        ),
        replace="",
        detecting_test=f"{INVARIANTS}::test_health_double_deduction_is_detected",
        detecting_assertion=(
            "TEST_3 must FAIL when the health contribution is both in KPiR and deducted in PIT"
        ),
        rationale="Health contribution double-dip is the #12/HEALTH_DOUBLE_DIP contract.",
    ),
    MutantSpec(
        mutant_id="M08",
        title="Wrong year-specific IKZE limit (2025 given the 2026 limit)",
        family="year_rules",
        file="python_helper/tax_year_rules.py",
        find='Decimal("15611.40"),',
        replace='Decimal("16956.00"),',
        detecting_test=f"{CORPUS}::test_engine_matches_frozen_reference_case[REF06_IKZE_YEAR_BOUNDARY]",
        detecting_assertion=(
            "corpus REF06 expects the 2025 IKZE business limit 15611.40 and rejects 15611.41; "
            "the mutant accepts a whole wrong-year band"
        ),
        rationale="Year-specific limits are never remapped between years (KNF_IKZE source).",
    ),
    MutantSpec(
        mutant_id="M09",
        title="Missing/incomplete document coverage treated as complete",
        family="missing_data",
        file="python_helper/report_metadata.py",
        find="return expected == imported and all(complete_flags)",
        replace="return True",
        detecting_test=(
            f"{CORPUS}::test_report_matches_frozen_reference_case"
            "[REF10_INCOMPLETE_COVERAGE_IS_NOT_COMPLETE]"
        ),
        detecting_assertion=(
            "corpus REF10 expects REVIEW_19 and status PROVISIONAL for imported_months < "
            "expected_months; the mutant reports the settlement as complete"
        ),
        rationale="Missing data is UNKNOWN, never completed by default (#15 UNKNOWN-vs-zero).",
    ),
    MutantSpec(
        mutant_id="M10",
        title="Reconciliation STOP omitted (return/ledger mismatch never stops)",
        family="stop_contract",
        file="tests/llm/allocation_guard.py",
        find=(
            '        "return_ledger_reconciliation_failed": any('
            'code.startswith("RETURN_") for code in codes),'
        ),
        replace='        "return_ledger_reconciliation_failed": False,',
        detecting_test=(
            "tests/unit/test_real_world_regressions_synthetic.py::"
            "test_equal_grand_totals_do_not_hide_return_ledger_shift"
        ),
        detecting_assertion=(
            "scenario 51: equal grand totals with a shifted IP/NIE split must still produce "
            "STOP_12 and status STOPPED; the mutant lets the settlement pass as FINAL"
        ),
        rationale=(
            "Issue #15 mandatory target: omitting the reconciliation STOP must be detected; "
            "the return-ledger classification shift is the canonical reconciliation case."
        ),
    ),
    MutantSpec(
        mutant_id="M11",
        title="UNKNOWN scalar converted to zero",
        family="missing_data",
        file="python_helper/input_validation.py",
        find=(
            "    if type(value) not in {int, float, Decimal}:\n"
            '        raise ValueError(f"{field} must be a number")\n'
            "    try:\n"
            "        result = Decimal(str(value))\n"
            "    except (InvalidOperation, ValueError) as exc:\n"
            '        raise ValueError(f"{field} must be a number") from exc'
        ),
        replace=(
            "    try:\n"
            "        result = Decimal(str(value))\n"
            "    except (InvalidOperation, ValueError):\n"
            '        return Decimal("0")'
        ),
        detecting_test=f"{INVARIANTS}::test_unknown_scalars_are_rejected_not_zeroed",
        detecting_assertion=(
            "strict_number must reject booleans, strings and None instead of coercing "
            "unknown scalars to 0"
        ),
        rationale="A missing value is never silently zero (fail-closed input boundary).",
    ),
    MutantSpec(
        mutant_id="M13",
        title="STOP final-output zeroing omitted (additional mutant)",
        family="stop_contract",
        file="tests/llm/oracle.py",
        find="        zero_after_stop(base)",
        replace="        pass  # mutation: STOP zeroing omitted",
        detecting_test=(
            "tests/unit/test_independent_reference_corpus.py::"
            "test_stop_zeroes_financial_outputs_contract"
        ),
        detecting_assertion=(
            "corpus REF08: a STOPPED report must carry zero final amounts and empty "
            "classifications; without zeroing the podatek block is absent entirely"
        ),
        rationale=(
            "Additional (non-mandatory) target protecting the STOP final-output contract "
            "alongside the mandatory reconciliation STOP of M10."
        ),
    ),
    MutantSpec(
        mutant_id="M12",
        title="Grosz lost in multi-IP allocation",
        family="conservation",
        file="python_helper/ipbox_calculator.py",
        find="    for name in order[:remaining]:\n        floors[name] += 1\n",
        replace="",
        detecting_test=(
            f"{CORPUS}::test_ref07_multi_ip_conservation"
            "[REF07B_MULTI_IP_ODD_GROSZ_LARGEST_REMAINDER]"
        ),
        detecting_assertion=(
            "corpus REF07B expects the 0.03 software share split as 0.01+0.02; the mutant "
            "allocates 0.01+0.01 and loses one grosz"
        ),
        rationale=(
            "Multi-IP allocation preserves every grosz via the documented largest-remainder policy."
        ),
    ),
)


def _spec_payload(spec: MutantSpec) -> dict[str, str]:
    return {
        field: getattr(spec, field)
        for field in (
            "mutant_id",
            "title",
            "family",
            "file",
            "find",
            "replace",
            "detecting_test",
            "detecting_assertion",
            "rationale",
        )
    }


def catalog_digest(catalog: tuple[MutantSpec, ...] = MUTANT_CATALOG) -> str:
    payload = json.dumps(
        [_spec_payload(spec) for spec in catalog],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_catalog(catalog: tuple[MutantSpec, ...] = MUTANT_CATALOG) -> None:
    """Fail closed on duplicates, missing mandatory mutants or incomplete targets."""
    seen: set[str] = set()
    ids = {spec.mutant_id for spec in catalog}
    for mutant_id in MANDATORY_MUTANT_IDS:
        if mutant_id not in ids:
            raise ValueError(f"mandatory mutant {mutant_id} is missing from the catalog")
    for spec in catalog:
        if spec.mutant_id in seen:
            raise ValueError(f"duplicate mutant id {spec.mutant_id!r}")
        seen.add(spec.mutant_id)
        for field_name in (
            "title",
            "file",
            "find",
            "detecting_test",
            "detecting_assertion",
        ):
            if not getattr(spec, field_name).strip():
                raise ValueError(f"{spec.mutant_id}: {field_name} must be non-empty")
        # ``replace`` may be empty: a pure deletion is a legitimate minimal
        # mutation; the exercise probe then relies on find-absence.
        if spec.find == spec.replace:
            raise ValueError(f"{spec.mutant_id}: replace must differ from find")
        if not spec.file.startswith(("python_helper/", "tests/")):
            raise ValueError(f"{spec.mutant_id}: target must be inside the repository tree")
        if "::" not in spec.detecting_test or not spec.detecting_test.startswith("tests/"):
            raise ValueError(f"{spec.mutant_id}: detecting_test must be a pytest node id")
