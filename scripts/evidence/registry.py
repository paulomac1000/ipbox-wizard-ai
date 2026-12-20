"""Canonical capability registry.

The registry is the single source of truth for *what* each declared capability
means, *which* concrete producer evidence must exist for it, and *who* owns the
integration while it is still missing. It binds capabilities to exact test node
ids and to the canonical scenario inventory; it never copies model or scenario
lists and it never treats file existence as coverage.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .dimensions import Applicability, EvidenceKind

CAPABILITY_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")

DETERMINISTIC_UNIT_SUITE = "deterministic.unit"
DECISION_REPLAY_SUITE = "llm.replay.decision_protocol"

SUITE_IDS = frozenset({DETERMINISTIC_UNIT_SUITE, DECISION_REPLAY_SUITE})


@dataclass(frozen=True, slots=True)
class Capability:
    """One functional capability and the evidence required to claim it."""

    capability_id: str
    title: str
    invariant: str
    suite_id: str
    applicability: Applicability = Applicability.APPLICABLE
    applicability_reason: str | None = None
    unit_tests: tuple[str, ...] = ()
    requires_full_matrix: bool = False
    evidence_kinds: tuple[EvidenceKind, ...] = ()
    limitations: tuple[str, ...] = ()
    future_owner_issue: int | None = None
    not_implemented: bool = False

    def __post_init__(self) -> None:
        if not CAPABILITY_ID_PATTERN.fullmatch(self.capability_id):
            raise ValueError(f"invalid capability id {self.capability_id!r}")
        for name in ("title", "invariant"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{self.capability_id}: {name} must be non-empty")
        if self.suite_id not in SUITE_IDS:
            raise ValueError(f"{self.capability_id}: unknown suite_id {self.suite_id!r}")
        if self.applicability is Applicability.NOT_APPLICABLE and not self.applicability_reason:
            raise ValueError(
                f"{self.capability_id}: NOT_APPLICABLE requires an applicability reason"
            )
        if self.applicability is Applicability.APPLICABLE and self.applicability_reason:
            raise ValueError(f"{self.capability_id}: applicability reason only allowed when N/A")
        if self.not_implemented:
            if self.future_owner_issue is None:
                raise ValueError(f"{self.capability_id}: unimplemented capability needs an owner")
            if self.unit_tests or self.requires_full_matrix:
                raise ValueError(
                    f"{self.capability_id}: unimplemented capability cannot declare "
                    "required evidence"
                )
            if self.applicability is Applicability.NOT_APPLICABLE:
                if self.evidence_kinds:
                    raise ValueError(
                        f"{self.capability_id}: N/A capability cannot declare evidence kinds"
                    )
            elif not self.evidence_kinds:
                raise ValueError(
                    f"{self.capability_id}: implemented-applicable pending capability needs "
                    "the evidence kinds that will prove it"
                )
        else:
            if not self.unit_tests and not self.requires_full_matrix:
                raise ValueError(
                    f"{self.capability_id}: implemented capability needs required evidence"
                )
            if not self.evidence_kinds:
                raise ValueError(
                    f"{self.capability_id}: implemented capability needs evidence kinds"
                )
        for test_id in self.unit_tests:
            if (
                "::" not in test_id
                or not test_id.startswith("tests/unit/")
                or not test_id.endswith("")
            ):
                raise ValueError(
                    f"{self.capability_id}: unit test id must look like "
                    f"tests/unit/test_x.py::test_y, got {test_id!r}"
                )


CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        capability_id="tax.engine.arithmetic",
        title="Deterministic money rounding and tax cascade arithmetic",
        invariant="Half-up money rounding and the linear/scale cascade use one canonical engine.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_calculator_core.py::test_money_and_tax_round_half_up",
            "tests/unit/test_calculator_core.py::test_money_rejects_nonfinite",
            "tests/unit/test_tax_fx_verification.py::test_tax_cascade_linear_and_scale",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.revenue_allocation",
        title="Qualified versus non-qualified revenue allocation",
        invariant="Revenue split rejects bad money and contract errors; no silent fixing.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_allocations.py::test_revenue_allocation_document_and_key",
            "tests/unit/test_allocations.py::test_revenue_allocation_rejects_contract_errors",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.mix_allocation",
        title="MIX indirect-cost allocation",
        invariant="MIX allocation follows the documented key and rejects per-item overrides.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_allocations.py::test_monthly_cost_allocation_trace_and_deferred",
            "tests/unit/test_allocations.py::test_annual_mix_allocation",
            "tests/unit/test_cost_audit.py::test_annual_revenue_mix_rejects_per_item_override",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.nexus",
        title="NEXUS coefficient and ordinary-tax remainder",
        invariant="NEXUS is min(1, ((A+B)*1.3)/(A+B+C+D)) and the remainder is taxed ordinarily.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_allocations.py::test_nexus_classification_and_aggregation",
            "tests/unit/test_allocations.py::test_calculate_nexus_zero_and_mixed",
            "tests/unit/test_nexus_ordinary_tax_and_w_policy.py::"
            "test_linear_taxes_nexus_remainder_at_ordinary_rate",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.year_specific_rules",
        title="Year-specific rule packs (2019-2026)",
        invariant="Supported years expose their limits and unsupported years fail closed.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_tax_year_rules.py::test_all_ipbox_years_are_supported",
            "tests/unit/test_tax_year_rules.py::test_historical_limits",
            "tests/unit/test_tax_year_rules.py::test_unsupported_years_fail_closed",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.deductions",
        title="Deductions and reliefs",
        invariant="Health contribution, donations and reliefs apply once and require evidence.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_tax_fx_verification.py::"
            "test_health_contribution_is_deducted_once_from_linear_income",
            "tests/unit/test_tax_year_rules.py::test_donation_requires_explicit_verified_limit",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.rounding_conservation",
        title="Cent-preserving allocation",
        invariant="Monthly pools and multi-IP splits preserve every grosz.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_cost_audit.py::"
            "test_monthly_pool_preserves_the_pool_target_and_distributes_cents",
            "tests/unit/test_allocations.py::test_multi_ip_preserves_cents_and_zero_software",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.reconciliation",
        title="Ledger and return reconciliation",
        invariant="Equal grand totals must not hide a classification shift between ledgers.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_allocation_audit.py::test_return_reconciliation_detects_total_mismatch",
            "tests/unit/test_real_world_regressions_synthetic.py::"
            "test_equal_grand_totals_do_not_hide_return_ledger_shift",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="tax.engine.stop_review",
        title="STOP and REVIEW decision channels",
        invariant="STOP zeroes final figures and STOP/REVIEW channels stay independent.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_scenarios_and_evaluator.py::"
            "test_stopped_report_zeros_every_financial_output",
            "tests/unit/test_scenarios_and_evaluator.py::"
            "test_atomic_decision_facts_prevent_stop_cascades",
        ),
        evidence_kinds=(EvidenceKind.UNIT, EvidenceKind.CONTRACT),
    ),
    Capability(
        capability_id="tax.engine.correction_preview",
        title="Correction preview without automatic posting",
        invariant="A correction preview is produced without booking entries or filing returns.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_real_world_regressions_synthetic.py::"
            "test_private_non_kup_produces_source_and_return_correction_preview",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
    ),
    Capability(
        capability_id="llm.transport.contract",
        title="Provider transport identity and schema boundary",
        invariant="Any material request change invalidates identity; transport never weakens "
        "local schema.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_vcr_and_client.py::test_request_hash_changes_for_every_material_field",
            "tests/unit/test_final_benchmark_gate.py::"
            "test_transport_schema_compatibility_never_weakens_local_validation",
        ),
        evidence_kinds=(EvidenceKind.UNIT, EvidenceKind.CONTRACT),
    ),
    Capability(
        capability_id="llm.decision_protocol.replay",
        title="Historical decision-protocol replay across the full model matrix",
        invariant="Every required model replays every required scenario offline and passes.",
        suite_id=DECISION_REPLAY_SUITE,
        unit_tests=(
            "tests/unit/test_scenarios_and_evaluator.py::"
            "test_runner_assembles_deterministic_report_after_small_model_decision",
        ),
        requires_full_matrix=True,
        evidence_kinds=(EvidenceKind.REPLAY, EvidenceKind.CONTRACT),
        limitations=(
            "Replay proves protocol portability, not current live model quality.",
            "It does not evaluate document extraction, agent behaviour or prompt-injection safety.",
            "A passing cassette is still not evidence of live provider behaviour; recording "
            "provenance is delivered separately by llm.recording.provenance.durable (#12).",
        ),
    ),
    Capability(
        capability_id="llm.recording.provenance",
        title="Local cassette request identity and tamper detection",
        invariant="Playback rejects request, manifest and parsed-response tampering.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_vcr_and_client.py::test_playback_rejects_manifest_identity_tampering",
            "tests/unit/test_vcr_and_client.py::test_playback_detects_stale_request",
            "tests/unit/test_vcr_and_client.py::test_playback_rejects_tampered_parsed_response",
        ),
        evidence_kinds=(EvidenceKind.UNIT, EvidenceKind.CONTRACT),
        limitations=(
            "Integrity of supplied data is not proof of a trustworthy producer.",
            "Durable request/response provenance is delivered by "
            "llm.recording.provenance.durable (#12); this capability covers local tamper "
            "detection only.",
        ),
        future_owner_issue=12,
    ),
    Capability(
        capability_id="llm.recording.provenance.durable",
        title="Durable immutable request/response provenance",
        invariant="Recorded requests and responses need an immutable producer-written provenance.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_vcr_recording_provenance.py::"
            "test_refresh_cannot_relabel_a_historical_response",
            "tests/unit/test_vcr_recording_provenance.py::"
            "test_recording_identity_is_bound_to_the_actual_transport_payload",
            "tests/unit/test_vcr_recording_provenance.py::"
            "test_material_payload_mutation_at_transport_is_rejected",
            "tests/unit/test_vcr_recording_provenance.py::test_raw_response_tampering_is_detected",
            "tests/unit/test_vcr_recording_provenance.py::"
            "test_committed_audit_covers_the_full_required_matrix",
        ),
        evidence_kinds=(EvidenceKind.UNIT, EvidenceKind.CONTRACT),
        limitations=(
            "Verified origin means the committed request identity is reproducible from the "
            "recording generation's own revision.",
            "It is not provider attestation, not a signature and not raw HTTP wire-byte identity.",
            "A valid exact-request historical recording does not prove current live provider "
            "behaviour.",
        ),
    ),
    Capability(
        capability_id="llm.recording.attempt_accounting",
        title="Local rejected-attempt accounting",
        invariant="Rejected, billed attempts are immutable and counted, never discarded.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_vcr_and_client.py::"
            "test_rejected_attempts_are_immutable_and_all_costs_are_counted",
            "tests/unit/test_final_audit_regressions.py::"
            "test_global_paid_cost_counts_accepted_and_rejected_calls",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
        limitations=(
            "The evidence report cost covers accepted cassettes only; the durable ledger "
            "records every physical attempt separately.",
        ),
    ),
    Capability(
        capability_id="llm.recording.attempt_accounting.durable",
        title="Durable HTTP admission and attempt ledger",
        invariant="Every billed transport attempt needs a durable, reconcilable ledger entry.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_attempt_ledger.py::test_missing_explicit_scope_fails_closed",
            "tests/unit/test_attempt_ledger.py::test_new_scope_then_resume_preserves_cost",
            "tests/unit/test_attempt_ledger.py::test_resume_may_not_raise_limits",
            "tests/unit/test_attempt_ledger.py::test_cross_process_billed_failure_blocks_next",
            "tests/unit/test_attempt_ledger.py::test_cross_process_unknown_blocks_next",
            "tests/unit/test_attempt_ledger.py::test_cross_process_remaining_budget_admits",
            "tests/unit/test_attempt_ledger.py::"
            "test_cross_process_restart_without_scope_fails_closed",
            "tests/unit/test_attempt_ledger.py::test_known_cost_cannot_be_lowered",
            "tests/unit/test_attempt_ledger.py::test_unknown_resolved_with_qualified_authority",
            "tests/unit/test_attempt_ledger.py::test_conflicting_cost_settlement_rejected",
            "tests/unit/test_attempt_ledger.py::test_torn_ledger_rejected",
            "tests/unit/test_attempt_ledger.py::test_persistence_failure_fails_closed",
            "tests/unit/test_attempt_ledger.py::test_retry_attempts_are_counted_separately",
            "tests/unit/test_attempt_ledger.py::test_crash_after_admit_leaves_unresolved",
            "tests/unit/test_attempt_ledger.py::test_crash_after_cost_preserves_cost",
            "tests/unit/test_attempt_ledger.py::test_concurrent_processes_no_double_count",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
        limitations=(
            "Verified with a fake HTTP transport and real subprocesses; no real paid "
            "provider execution was performed for this campaign.",
            "This is not an exactly-once guarantee for external provider billing.",
            "Durable across processes on one host filesystem; it does not survive loss of "
            "that host or make a new run automatically resume a prior scope.",
        ),
    ),
    Capability(
        capability_id="llm.recording.publication",
        title="Transactional cassette generation publication",
        invariant="The accepted collection is published as one identified generation with "
        "validated candidates, a single commit point and typed recovery.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_vcr_publication.py::"
            "test_first_generation_promotion_binds_validated_bytes",
            "tests/unit/test_vcr_publication.py::"
            "test_single_model_publication_through_real_refresh_entrypoint",
            "tests/unit/test_vcr_publication.py::"
            "test_later_model_failure_leaves_accepted_collection_unchanged",
            "tests/unit/test_vcr_publication.py::"
            "test_candidate_substitution_after_validation_detected",
            "tests/unit/test_vcr_publication.py::"
            "test_two_concurrent_promotions_cannot_silently_lose_update",
            "tests/unit/test_vcr_publication.py::"
            "test_concurrent_recorders_do_not_lose_staged_manifest_entries",
            "tests/unit/test_vcr_publication.py::"
            "test_process_interruption_at_publication_boundaries_recovers_without_guessing",
            "tests/unit/test_vcr_publication.py::"
            "test_billed_cost_survives_publication_failure_and_resume_skips_transport",
            "tests/unit/test_vcr_publication.py::test_policy_refuses_tampered_accepted_generation",
        ),
        evidence_kinds=(EvidenceKind.UNIT, EvidenceKind.CONTRACT),
        limitations=(
            "Publication is a single-writer cooperating protocol on one local filesystem; "
            "it does not protect against arbitrary trusted-operator filesystem edits.",
            "No power-loss durability or distributed-filesystem guarantee is claimed; "
            "recovery resolves application crashes and process interruptions only.",
            "Staged candidates are never accepted: an incomplete recording stays resumable "
            "in the coordination area and is excluded from public artifacts.",
        ),
    ),
    Capability(
        capability_id="tax.reference.independent_oracle",
        title="Independent tax reference oracle",
        invariant="Independent correctness needs a reference that does not share engine sources.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_independent_reference_corpus.py::"
            "test_engine_matches_frozen_reference_case[REF01_LINEAR_NEXUS_REMAINDER]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_engine_matches_frozen_reference_case[REF05_NEXUS_ARITHMETIC]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_engine_matches_frozen_reference_case[REF06_IKZE_YEAR_BOUNDARY]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_ref04_mix_key_is_independent_of_w",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_ref07_multi_ip_conservation[REF07B_MULTI_IP_ODD_GROSZ_LARGEST_REMAINDER]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_report_matches_frozen_reference_case[REF08_STOP_ZEROES_FINALS]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_report_matches_frozen_reference_case[REF10_INCOMPLETE_COVERAGE_IS_NOT_COMPLETE]",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_corpus_module_never_imports_the_engine",
            "tests/unit/test_independent_reference_corpus.py::"
            "test_stop_zeroes_financial_outputs_contract",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
        limitations=(
            "Expected values are frozen in tests/fixtures/reference_corpus.py; the "
            "derivations never execute the engine.",
            "Rule sources are cited per case (docs/historical-tax-rules.md ids); "
            "SYNTHETIC_POLICY entries assert no legal correctness.",
            "The in-repo Python oracle (tests/llm/oracle.py) stays protocol-internal and is "
            "never presented as an independent tax authority.",
        ),
    ),
    Capability(
        capability_id="tax.reference.mutation_testing",
        title="Mutation testing of the tax engine",
        invariant="Mutation results would show whether tests detect injected faults.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        unit_tests=(
            "tests/unit/test_mutation_campaign.py::"
            "test_mandatory_mutation_catalog_is_substantively_killed",
            "tests/unit/test_mutation_campaign.py::test_catalog_is_complete_and_frozen",
        ),
        evidence_kinds=(EvidenceKind.UNIT,),
        limitations=(
            "Bounded 12-mutant domain catalog executed offline in disposable workspaces; "
            "not a full mutation score of the engine.",
            "The campaign artifact reports/mutation/mutation-campaign.json is locally "
            "integrity-sealed (SHA-256), not a signed attestation.",
            "Survivors of mandatory mutants fail the gate until a qualified test or a "
            "reviewed scope decision exists.",
        ),
    ),
    Capability(
        capability_id="document.extraction",
        title="Tax-document extraction and evidence-grounded facts",
        invariant="Extraction correctness needs a corpus and a grader bound to documents.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=16,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=("Owned by issue #16; decision-protocol replay does not test extraction.",),
    ),
    Capability(
        capability_id="agent.workflow",
        title="End-to-end agent workflow and tool use",
        invariant="Agent correctness needs execution traces and a workflow grader.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=17,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=("Owned by issue #17; protocol replay is not agent end-to-end evaluation.",),
    ),
    Capability(
        capability_id="security.untrusted_intake",
        title="Adversarial untrusted document intake",
        invariant="Prompt-injection and archive bounds need an adversarial security boundary.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=11,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=("Owned by issue #11; no adversarial intake evaluation exists yet.",),
    ),
    Capability(
        capability_id="llm.reliability.repeated_trials",
        title="Repeated-trial reliability",
        invariant="Reliability needs repeated live trials with statistical reporting.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=18,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=("Owned by issue #18; a single replay pass is not a reliability estimate.",),
    ),
    Capability(
        capability_id="llm.reliability.metamorphic",
        title="Metamorphic model evaluation",
        invariant="Metamorphic relations would test behaviour under meaning-preserving changes.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=18,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=("Owned by issue #18.",),
    ),
    Capability(
        capability_id="llm.reliability.drift",
        title="Model drift evaluation",
        invariant="Drift needs a dated live baseline compared against current live behaviour.",
        suite_id=DETERMINISTIC_UNIT_SUITE,
        not_implemented=True,
        future_owner_issue=18,
        evidence_kinds=(EvidenceKind.LIVE,),
        limitations=(
            "Owned by issue #18.",
            "Historical cassettes are never recalculated into a fresh success probability.",
        ),
    ),
)

CAPABILITY_IDS = tuple(capability.capability_id for capability in CAPABILITIES)


def capability_by_id(capability_id: str) -> Capability:
    for capability in CAPABILITIES:
        if capability.capability_id == capability_id:
            return capability
    raise KeyError(capability_id)


def validate_registry(capabilities: tuple[Capability, ...] = CAPABILITIES) -> None:
    """Reject duplicate ids and dangling required test references within one registry."""
    seen: set[str] = set()
    for capability in capabilities:
        if capability.capability_id in seen:
            raise ValueError(f"duplicate capability id {capability.capability_id!r}")
        seen.add(capability.capability_id)
    owners = {capability.capability_id: capability for capability in capabilities}
    for capability in capabilities:
        for test_id in capability.unit_tests:
            module_path, _, test_name = test_id.partition("::")
            if not test_name or "/" in test_name:
                raise ValueError(f"{capability.capability_id}: malformed test id {test_id!r}")
            if not module_path.endswith(".py"):
                raise ValueError(f"{capability.capability_id}: test module must be a .py path")
        if capability.future_owner_issue is not None and capability.future_owner_issue <= 0:
            raise ValueError(f"{capability.capability_id}: future owner must be a positive issue")
    del owners
