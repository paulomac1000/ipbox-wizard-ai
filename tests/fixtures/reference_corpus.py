"""Frozen independent reference corpus for the IP Box tax engine.

This module is the single independent source of expected results. It is a pure
data module: it must never import ``python_helper`` or any engine code, never
compute expected values, and never call the functions under test. Every number
below was derived by hand from the documented inputs and written out as
explicit derivation steps. Implementation independence holds BY CONSTRUCTION
(pure data module, AST-checked against engine imports); the freeze-before-
execution chronology is a PROCESS property of the corpus authoring and review
workflow, recorded in ``review_status`` — not a property provable from this
artifact alone.

Three claim kinds are kept apart and labelled per case:

* ``ENGINE_CONFORMANCE`` - the engine conforms to the documented algorithm
  (``ipbox_algorytm.md`` / module docstrings).
* ``INDEPENDENT_DERIVATION`` - the expected result is derived mathematically
  from the stated inputs and rates, independent of engine code.
* ``RULE_SOURCE`` - the underlying rule is attributed to a named source.
  ``YEAR_SPECIFIC_LAW`` entries cite the stable source IDs from
  ``docs/historical-tax-rules.md``. ``SYNTHETIC_POLICY`` entries are explicit
  test policies and never assert legal correctness.

Rounding policy (all cases): whole-PLN half-up rounding of tax bases and tax
amounts (Ordynacja podatkowa art. 63; engine contract ``tax_round``); money
preserved to the grosz with a deterministic largest-remainder split for
multi-IP allocation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SOURCE_TYPE_LAW = "YEAR_SPECIFIC_LAW"
SOURCE_TYPE_SYNTHETIC = "SYNTHETIC_POLICY"
SOURCE_TYPE_INTERNAL = "INTERNAL_SPECIFICATION"

CLAIM_INDEPENDENT = "INDEPENDENT_DERIVATION"
CLAIM_CONFORMANCE = "ENGINE_CONFORMANCE"

REVIEW_STATUS = (
    "self-derived; ChatGPT-MCP independent review round 1 CHANGES_REQUIRED, "
    "round 2 CHANGES_REQUIRED (provenance actions tracked); no claim of "
    "universal tax-law correctness"
)

# Complete synthetic month shared by report-level cases. Modeled on the public
# synthetic scenario 01_basic_linear; contains no real-world data.
_COVERAGE_COMPLETE = {
    "expected_months": 1,
    "imported_months": 1,
    "invoices_complete": True,
    "kpir_complete": True,
    "work_records_complete": True,
    "period_closed": True,
    "confirmed_by": "synthetic-reference-corpus",
}

_POLICY_MIX_DEFERRED = {
    "policy_id": "reference-corpus-policy",
    "przychody": {"metoda": "czasowa_W"},
    "koszty_MIX": {
        "metoda": "przychodowa_roczna",
        "źródło": "domyślna_wizard",
        "uzasadnienie": (
            "Jawna polityka testowa corpusu referencyjnego; "
            "przychody, MIX i NEXUS pozostają rozdzielone."
        ),
    },
}


def _linear_month() -> dict[str, Any]:
    return {
        "miesiac": "2025-01",
        "faktury": [
            {
                "kwota_PLN": 25000,
                "kontrahent": "ClientA",
                "kwalifikuje_IP": True,
            }
        ],
        "ewidencja": {
            "godziny_pracy": 160,
            "godziny_nie_IP": 0,
            "procent_faktury_IP": 100,
        },
        "koszty": [
            {
                "opis": "Licencja JetBrains",
                "kwota": 119,
                "kategoria": "IP",
                "allocation_source": "ewidencja_kosztu_IP",
                "nexus_source": "own_br",
                "nexus_evidence": "synthetic-nexus-reference-corpus",
            }
        ],
    }


def _report_input(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "coverage": dict(_COVERAGE_COMPLETE),
        "rok": 2025,
        "forma_opodatkowania": "liniowy_19%",
        "kwalifikowane_IP": True,
        "polityka_alokacji": _POLICY_MIX_DEFERRED.copy(),
        "zus": {"sposob": "brak"},
        "kontrahenci": [{"nazwa": "ClientA", "klauzula_IP": True}],
        "miesiace": [_linear_month()],
        "opis_projektu": "Rozwój i ulepszanie kwalifikowanego oprogramowania (corpus syntetyczny).",
    }
    base.update(overrides)
    return base


@dataclass(frozen=True, slots=True)
class ReferenceCase:
    """One independently derived reference case with its full provenance."""

    case_id: str
    year: int
    tax_form: str
    engine_call: str
    inputs: dict[str, Any]
    assumptions: tuple[str, ...]
    derivation: tuple[str, ...]
    expected: dict[str, Any]
    invariant: str
    source_ids: tuple[str, ...]
    source_type: str
    claim: str = CLAIM_INDEPENDENT
    rounding_policy: str = "whole-PLN half-up (Ordynacja art. 63); grosz-preserving allocation"
    review_status: str = REVIEW_STATUS
    expected_stops: tuple[str, ...] = field(default_factory=tuple)
    expected_reviews: tuple[str, ...] = field(default_factory=tuple)
    expected_status: str = "FINAL"


ENGINE_CASES: tuple[ReferenceCase, ...] = (
    ReferenceCase(
        case_id="REF01_LINEAR_NEXUS_REMAINDER",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="python_helper.tax_cascade.calculate_tax_for_year",
        inputs={
            "year": 2025,
            "non_ip_income": 0,
            "ip_income": 10000,
            "nexus": 0.65,
            "tax_form": "liniowy_19%",
        },
        assumptions=(
            "dochód IP 10 000 PLN; NEXUS 0,65; podatek liniowy 19%; brak odliczeń",
            "część dochodu IP poza preferencją podlega zwykłemu opodatkowaniu",
        ),
        derivation=(
            "kwalifikowany: 10000 x 0,65 = 6500",
            "poza preferencją: 10000 - 6500 = 3500",
            "podatek IP: 6500 x 5% = 325 (zaokrąglone do pełnych zł)",
            "podatek zwykły: 3500 x 19% = 665",
            "podatek łączny: 325 + 665 = 990",
        ),
        expected={
            "qualified_ip_income": 6500.0,
            "ordinary_ip_income": 3500.0,
            "ip_base_rounded": 6500,
            "ordinary_base_rounded": 3500,
            "ip_tax": 325,
            "non_ip_tax_final": 665,
            "total_tax": 990,
        },
        invariant=(
            "ordinary taxation of the non-qualified IP remainder (IP 5% + ordinary remainder)"
        ),
        source_ids=("MF_IPBOX_2019", "MF_LINEAR_CURRENT"),
        source_type=SOURCE_TYPE_LAW,
    ),
    ReferenceCase(
        case_id="REF02_NEXUS_ZERO",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="python_helper.tax_cascade.calculate_tax_for_year",
        inputs={
            "year": 2025,
            "non_ip_income": 0,
            "ip_income": 5000,
            "nexus": 0,
            "tax_form": "liniowy_19%",
        },
        assumptions=(
            "dochód IP 5 000 PLN; NEXUS = 0; brak kwalifikowanego dochodu",
            "zerowy NEXUS nie tworzy sztucznego podatku IP i nie zeruje opodatkowania",
        ),
        derivation=(
            "kwalifikowany: 5000 x 0 = 0",
            "poza preferencją: 5000 - 0 = 5000",
            "podatek IP: 0 x 5% = 0",
            "podatek zwykły: 5000 x 19% = 950",
            "podatek łączny: 0 + 950 = 950",
        ),
        expected={
            "qualified_ip_income": 0.0,
            "ordinary_ip_income": 5000.0,
            "ip_base_rounded": 0,
            "ordinary_base_rounded": 5000,
            "ip_tax": 0,
            "non_ip_tax_final": 950,
            "total_tax": 950,
        },
        invariant="NEXUS zero: no artificial IP tax, full ordinary taxation",
        source_ids=("MF_IPBOX_2019", "MF_LINEAR_CURRENT"),
        source_type=SOURCE_TYPE_LAW,
    ),
    ReferenceCase(
        case_id="REF03_SCALE_COMBINED",
        year=2025,
        tax_form="skala",
        engine_call="python_helper.tax_cascade.calculate_tax_for_year",
        inputs={
            "year": 2025,
            "non_ip_income": 10000,
            "ip_income": 100000,
            "nexus": 0.5,
            "tax_form": "skala",
        },
        assumptions=(
            "dochód IP 100 000 PLN; inny dochód skali 10 000 PLN; NEXUS 0,5",
            "skala 2025: 12% do 120 000 z kwotą zmniejszającą 3 600 zł",
        ),
        derivation=(
            "kwalifikowany: 100000 x 0,5 = 50000",
            "poza preferencją: 100000 - 50000 = 50000",
            "podstawa zwykła: 10000 + 50000 = 60000",
            "podatek skala: 60000 x 12% - 3600 = 3600",
            "podatek IP: 50000 x 5% = 2500",
            "podatek łączny: 3600 + 2500 = 6100",
        ),
        expected={
            "qualified_ip_income": 50000.0,
            "ordinary_ip_income": 50000.0,
            "ip_base_rounded": 50000,
            "ordinary_base_rounded": 60000,
            "ip_tax": 2500,
            "non_ip_tax_final": 3600,
            "total_tax": 6100,
        },
        invariant="scale tax combines other scale income with the non-qualified IP remainder",
        source_ids=("MF_IPBOX_2019", "MF_SCALE_CURRENT"),
        source_type=SOURCE_TYPE_LAW,
    ),
    ReferenceCase(
        case_id="REF05_NEXUS_ARITHMETIC",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="python_helper.ipbox_calculator.calculate_nexus",
        inputs={"component_a": 50, "component_c": 50},
        assumptions=(
            "koszyki NEXUS A=50, C=50, B=D=0 → mnożnik 1,3 daje 0,65",
            "A=100, B=C=D=0 → wynik capped do 1, nie 1,3",
        ),
        derivation=(
            "(50 x 1,3) / (50 + 50) = 65 / 100 = 0,65",
            "(100 x 1,3) / 100 = 1,3 → min(1; 1,3) = 1,0",
        ),
        expected={"nexus_two_cases": 0.65, "nexus_capped_case": 1.0},
        invariant="NEXUS = min(1, ((A+B) x 1,3) / (A+B+C+D))",
        source_ids=("MF_IPBOX_2019", "MF_LINEAR_CURRENT"),
        source_type=SOURCE_TYPE_LAW,
    ),
    ReferenceCase(
        case_id="REF06_IKZE_YEAR_BOUNDARY",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="python_helper.tax_year_rules.validate_year_amounts",
        inputs={"year_2025_in_limit": 15611.40, "year_2025_over_limit": 15611.41},
        assumptions=(
            "limit IKZE dla przedsiębiorcy 2025 = 15 611,40 zł; 2026 = 16 956,00 zł",
            "kwota równa limitowi jest dopuszczalna; przekroczenie o 1 gr jest błędem",
            "użycie limitu innego roku jest błędem, nie cichym przemapowaniem",
        ),
        derivation=(
            "2025: 15611,40 ≤ 15611,40 → dopuszczalne",
            "2025: 15611,41 > 15611,40 → naruszenie IKZE_LIMIT_EXCEEDED",
            "2026: 16956,00 ≤ 16956,00 → dopuszczalne",
            "2026: 16956,01 > 16956,00 → naruszenie",
        ),
        expected={
            "limit_2025": 15611.40,
            "limit_2026": 16956.00,
        },
        invariant="year-specific IKZE limits, exact grosz boundary, no silent clipping",
        source_ids=("KNF_IKZE",),
        source_type=SOURCE_TYPE_LAW,
    ),
)

# Engine-level cases that are exercised through dedicated helper calls instead
# of the generic mapping above. Data is frozen here; the test module performs
# the calls and applies the checks.
MIX_POLICY_CASE: dict[str, Any] = {
    "case_id": "REF04_MIX_KEY_INDEPENDENCE",
    "cost": {"description": "Serwer MIX", "amount": 500, "basket": "MIX"},
    "policy": {
        "policy_id": "reference-corpus-mix-policy",
        "mix_method": "custom",
        "mix_key": 0.9,
        "justification": "Jawny, niezależny klucz MIX z polityki testowej corpusu.",
    },
    "w_coefficient": 87.5,
    "expected_costs_ip": 450.0,
    "expected_costs_non": 50.0,
    "expected_effective_key": 0.9,
    "w_substitution_would_give": 437.5,
    "invariant": "explicit documented MIX key is independent of the W coefficient",
    "year": "year-independent (allocation policy, 2019-2026)",
    "tax_form": "all supported forms",
    "rounding_policy": "grosz half-up (money()) on the MIX amount split",
    "expected_stops": (),
    "expected_reviews": (),
    "source_ids": (),
    "source_type": SOURCE_TYPE_SYNTHETIC,
    "assumptions": (
        "MIX 500 PLN; jawny klucz MIX 0,9 → IP 450, NON 50",
        "podstawienie współczynnika W=87,5% dałoby 437,50 - niezgodne z polityką",
    ),
    "derivation": ("MIX IP: 500 x 0,9 = 450", "MIX NON: 500 - 450 = 50"),
    "review_status": REVIEW_STATUS,
}

MULTI_IP_CONSERVATION_CASES: tuple[dict[str, Any], ...] = (
    {
        "case_id": "REF07A_MULTI_IP_EXACT_CENTS",
        "total_indirect_costs": 100.00,
        "software_ip_revenue": 50.00,
        "total_revenue": 100.00,
        "ip_revenues": {"projA": 25.0, "projB": 12.5, "projC": 12.5},
        "expected_stage1": 50.00,
        "expected_projects": {"projA": 25.00, "projB": 12.50, "projC": 12.50},
        "year": "year-independent (allocation policy, 2019-2026)",
        "tax_form": "all supported forms",
        "rounding_policy": "grosz largest-remainder, deterministic tie-break",
        "expected_stops": (),
        "expected_reviews": (),
        "source_ids": (),
        "source_type": SOURCE_TYPE_INTERNAL,
        "review_status": REVIEW_STATUS,
    },
    {
        "case_id": "REF07B_MULTI_IP_ODD_GROSZ_LARGEST_REMAINDER",
        "total_indirect_costs": 0.06,
        "software_ip_revenue": 0.01,
        "total_revenue": 0.02,
        "ip_revenues": {"a": 0.005, "b": 0.005},
        "expected_stage1": 0.03,
        # Documented engine policy: largest remainder with a descending
        # (fraction, name) sort, so the lexicographically LAST name gains
        # the retained grosz.
        "expected_projects": {"a": 0.01, "b": 0.02},
        "year": "year-independent (allocation policy, 2019-2026)",
        "tax_form": "all supported forms",
        "rounding_policy": "grosz largest-remainder, deterministic tie-break",
        "expected_stops": (),
        "expected_reviews": (),
        "source_ids": (),
        "source_type": SOURCE_TYPE_INTERNAL,
        "review_status": REVIEW_STATUS,
    },
)
MULTI_IP_INVARIANT = (
    "multi-IP allocation preserves every grosz with a deterministic "
    "largest-remainder tie-break (equal fractions: descending (fraction, name) sort - "
    "lexicographically last gains the grosz)"
)
MULTI_IP_SOURCE_TYPE = SOURCE_TYPE_INTERNAL
MULTI_IP_DERIVATION = (
    "REF07A: stage1 = 100 x 50 / 100 = 50,00; wagi 25/12,5/12,5 z 50 → 25,00/12,50/12,50",
    "REF07B: stage1 = 0,06 x 0,01 / 0,02 = 0,03; podział równy 0,03/2: "
    "surowe 0,015 → podłogi 0,01/0,01, reszta 1 gr → 'b' dostaje grosz "
    "(dokumentowana polityka: sortowanie malejąco po (ułamek, nazwa))",
)


REPORT_CASES: tuple[ReferenceCase, ...] = (
    ReferenceCase(
        case_id="REF11_RECONCILIATION_MISMATCH_STOP",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="tests.llm.oracle.compute_reference",
        inputs={
            "scenario": {
                "meta": {"id": "reference-corpus-case", "name": "reference corpus"},
                "assertions": {"rok": 2025},
                "input": _report_input(
                    polityka_alokacji={
                        "policy_id": "reference-corpus-reconciliation",
                        "przychody": {"metoda": "dokumentowa"},
                        "koszty_MIX": {
                            "metoda": "przychodowa_roczna",
                            "źródło": "użytkownik",
                            "uzasadnienie": "Dokumentowy podział przychodu (corpus syntetyczny).",
                        },
                    },
                    uzgodnienie_zeznania={
                        "przychod_IP": 75000,
                        "przychod_NIE": 25000,
                        "koszt_IP": 7500,
                        "koszt_NIE": 2500,
                    },
                    miesiace=[
                        {
                            "miesiac": "2025-12",
                            "faktury": [
                                {
                                    "kwota_PLN": 100000,
                                    "kwota_IP": 80000,
                                    "kontrahent": "ClientA",
                                    "kwalifikuje_IP": True,
                                }
                            ],
                            "ewidencja": {
                                "godziny_pracy": 160,
                                "godziny_nie_IP": 32,
                                "procent_faktury_IP": 100,
                            },
                            "koszty": [
                                {
                                    "opis": "Bezpośredni koszt IP",
                                    "kwota": 8000,
                                    "kategoria": "IP",
                                    "allocation_source": "syntetyczna-ewidencja-projektowa",
                                    "nexus_source": "own_br",
                                    "nexus_evidence": "synthetic-nexus-ref11",
                                },
                                {
                                    "opis": "Koszt wyłącznie działalności NIE",
                                    "kwota": 2000,
                                    "kategoria": "NON",
                                    "nexus_source": "outside_nexus",
                                },
                            ],
                            "opis_projektu": (
                                "Rozwój kwalifikowanego programu komputerowego (corpus)."
                            ),
                        }
                    ],
                ),
            }
        },
        assumptions=(
            "zeznanie i ewidencja mają równe sumy globalne, ale przesunięty podział IP/NIE",
            "zgodność sum nie może ukrywać zmiany klasyfikacji — wymaga STOP_12",
        ),
        derivation=(
            "ewidencja: przychód IP 80 000 / NIE 20 000; zeznanie: 75 000 / 25 000",
            "sumy równe (100 000), klasyfikacja przesunięta o 5 000 → STOP_12",
            "status STOPPED; finalne kwoty = 0",
        ),
        expected={
            "status": "STOPPED",
            "podatek_całościowy": 0,
            "dochod_IP": 0.0,
            "przychody_IP": 0.0,
            "classifications_empty": True,
        },
        invariant="equal grand totals never hide a return/ledger classification shift",
        expected_stops=("STOP_12",),
        expected_reviews=("REVIEW_09",),
        source_ids=(),
        source_type=SOURCE_TYPE_INTERNAL,
        claim=CLAIM_CONFORMANCE,
    ),
    ReferenceCase(
        case_id="REF08_STOP_ZEROES_FINALS",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="tests.llm.oracle.compute_reference",
        inputs={
            "scenario": {
                "meta": {"id": "reference-corpus-case", "name": "reference corpus"},
                "assertions": {"rok": 2025},
                "input": _report_input(
                    ulgi={
                        "ikze": 15611.41,
                        "weryfikacja": {
                            "ikze": {
                                "zweryfikowana": True,
                                "kategoria": "wpłata_IKZE",
                                "dowod": "synthetic-ikze-ref08",
                            }
                        },
                    },
                ),
            },
        },
        assumptions=(
            "IKZE 15 611,41 zł przekracza limit 2025 (15 611,40) o dokładnie 1 gr",
            "przekroczenie limitu aktywuje STOP_14 i zeruje finalne liczby (kontrakt wewnętrzny)",
        ),
        derivation=(
            "15611,41 > 15611,40 o 0,01 zł → IKZE_LIMIT_EXCEEDED → STOP_14",
            "W miesięczny = 100% → REVIEW_01; jeden klient, 100% faktury IP → REVIEW_09",
            "status STOPPED; finalne kwoty = 0; klasyfikacje wyczyszczone",
        ),
        expected={
            "status": "STOPPED",
            "podatek_całościowy": 0,
            "dochod_IP": 0.0,
            "przychody_IP": 0.0,
            "classifications_empty": True,
        },
        invariant="year limit produces STOP_14 and the STOP contract zeroes final outputs",
        expected_stops=("STOP_14",),
        expected_reviews=("REVIEW_01", "REVIEW_09"),
        source_ids=("KNF_IKZE",),
        source_type=SOURCE_TYPE_INTERNAL,
        claim=CLAIM_CONFORMANCE,
    ),
    ReferenceCase(
        case_id="REF09_HEALTH_DOUBLE_DIP_STOP",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="tests.llm.oracle.compute_reference",
        inputs={
            "scenario": {
                "meta": {"id": "reference-corpus-case", "name": "reference corpus"},
                "assertions": {"rok": 2025},
                "input": _report_input(
                    zus={
                        "sposob": "PIT",
                        "odliczenie_spoleczne_PIT": 1800,
                        "zdrowotna_w_KPiR": True,
                        "odliczenie_zdrowotne_PIT": 1000,
                        "weryfikacja": {
                            "odliczenie_spoleczne_PIT": {
                                "zweryfikowana": True,
                                "kategoria": "zaplacone_skladki_spoleczne",
                                "dowod": "synthetic-zus-ref09",
                            },
                            "odliczenie_zdrowotne_PIT": {
                                "zweryfikowana": True,
                                "kategoria": "zaplacone_skladki_zdrowotne",
                                "dowod": "synthetic-health-ref09",
                            },
                        },
                    },
                ),
            },
        },
        assumptions=(
            "składka zdrowotna jest jednocześnie w KPiR i odliczana w PIT",
            "podwójne odliczenie aktywuje STOP i zeruje finalne liczby",
        ),
        derivation=(
            "zdrowotna w KPiR + odliczenie w PIT → HEALTH_DOUBLE_DIP",
            "status STOPPED; podatek_całościowy = 0",
        ),
        expected={
            "status": "STOPPED",
            "podatek_całościowy": 0,
            "dochod_IP": 0.0,
        },
        invariant="no double deduction of the health contribution",
        expected_stops=("HEALTH_DOUBLE_DIP",),
        expected_reviews=("REVIEW_01", "REVIEW_09"),
        source_ids=(),
        source_type=SOURCE_TYPE_INTERNAL,
        claim=CLAIM_CONFORMANCE,
    ),
    ReferenceCase(
        case_id="REF10_INCOMPLETE_COVERAGE_IS_NOT_COMPLETE",
        year=2025,
        tax_form="liniowy_19%",
        engine_call="tests.llm.oracle.compute_reference",
        inputs={
            "scenario": {
                "meta": {"id": "reference-corpus-case", "name": "reference corpus"},
                "assertions": {"rok": 2025},
                "input": _report_input(
                    coverage={
                        "expected_months": 2,
                        "imported_months": 1,
                        "invoices_complete": True,
                        "kpir_complete": True,
                        "work_records_complete": True,
                        "period_closed": True,
                        "confirmed_by": "synthetic-reference-corpus",
                    },
                ),
            },
        },
        assumptions=(
            "brakujący miesiąc oznacza niekompletny pokrycie",
            "niekompletność daje REVIEW_19 i status PROVISIONAL, nigdy FINAL",
            "UNKNOWN (brak danych) nigdy nie jest traktowane jako kompletne ani jako zero",
        ),
        derivation=(
            "imported_months(1) != expected_months(2) → source_coverage_incomplete",
            "REVIEW_19; status PROVISIONAL; raport finalny bez STOP pozostaje policzalny",
        ),
        expected={
            "status": "PROVISIONAL",
            "reviews_contain": "REVIEW_19",
            "stops": (),
        },
        expected_reviews=("REVIEW_01", "REVIEW_09", "REVIEW_19"),
        invariant="missing data is UNKNOWN, never silently completed",
        source_ids=(),
        source_type=SOURCE_TYPE_INTERNAL,
        claim=CLAIM_CONFORMANCE,
    ),
)

ALL_CASE_IDS: tuple[str, ...] = tuple(
    [case.case_id for case in ENGINE_CASES]
    + [MIX_POLICY_CASE["case_id"]]
    + [entry["case_id"] for entry in MULTI_IP_CONSERVATION_CASES]
    + [case.case_id for case in REPORT_CASES]
)


# Per-case provenance clarifications: which part of each case is supported by
# the cited year-specific source and which part is the internal specification
# under test. The citation supports the rule value, never the arithmetic or the
# STOP/REVIEW application contract.
#
# Independence claims, separated explicitly:
# * Implementation independence holds BY CONSTRUCTION: this module is pure data
#   and an AST check forbids engine imports. It does not derive values from the
#   engine at test time.
# * Chronological freeze-before-execution is a PROCESS property of how this
#   corpus was authored and reviewed; it cannot be proven from this artifact
#   alone and is recorded in the corpus review status instead.
# * Legal authority: the cited sources support the rule VALUES for the stated
#   years; the arithmetic, rounding application, STOP/REVIEW contracts and
#   allocation policies are internal specifications under test, not claims of
#   legal correctness.
PROVENANCE_NOTES: dict[str, str] = {
    "REF01_LINEAR_NEXUS_REMAINDER": (
        "MF_IPBOX_2019 supports the 5% qualified-IP rate and the ordinary-rate "
        "treatment of the remainder; MF_LINEAR_CURRENT supports the 19% linear "
        "business rate for the relevant years; the arithmetic derivation is the "
        "internal specification under test."
    ),
    "REF02_NEXUS_ZERO": (
        "MF_IPBOX_2019 supports zero qualified income without preferential tax; "
        "MF_LINEAR_CURRENT supports the 19% ordinary business rate; the arithmetic "
        "is internal."
    ),
    "REF03_SCALE_COMBINED": (
        "MF_SCALE_CURRENT supports the 2025 scale (12%/32%, 120k threshold, "
        "3600 reduction); the combined split arithmetic is internal."
    ),
    "REF04_MIX_KEY_INDEPENDENCE": (
        "SYNTHETIC_POLICY: the explicit 0.9 MIX key is a stated test policy; "
        "no legal interpretation is claimed."
    ),
    "REF05_NEXUS_ARITHMETIC": (
        "MF_IPBOX_2019 supports the A+B 1.3 bonus and the cap at 1; the exact "
        "division arithmetic is internal."
    ),
    "REF06_IKZE_YEAR_BOUNDARY": (
        "KNF_IKZE supports both year limits and the exact grosz boundary; "
        "fail-closed rejection of over-limit amounts is the internal contract."
    ),
    "REF07B_MULTI_IP_ODD_GROSZ_LARGEST_REMAINDER": (
        "The largest-remainder tie-break (descending (fraction, name)) is the "
        "documented engine allocation policy, not tax law."
    ),
    "REF08_STOP_ZEROES_FINALS": (
        "KNF_IKZE supports only the 2025 IKZE limit; the STOP_14 application, "
        "REVIEW codes and zeroing are the internal report contract."
    ),
    "REF09_HEALTH_DOUBLE_DIP_STOP": (
        "INTERNAL_SPECIFICATION: the no-double-deduction contract; podatki.gov.pl "
        "(MF_HEALTH) separately supports single-deduction of health contributions."
    ),
    "REF10_INCOMPLETE_COVERAGE_IS_NOT_COMPLETE": (
        "INTERNAL_SPECIFICATION: missing data stays UNKNOWN (REVIEW_19 / "
        "PROVISIONAL), never silently completed."
    ),
    "REF11_RECONCILIATION_MISMATCH_STOP": (
        "INTERNAL_SPECIFICATION: a return/ledger classification shift with equal "
        "grand totals must produce STOP_12; Ordynacja-style reconciliation "
        "expectation is modelled, not claimed as legal authority."
    ),
}
