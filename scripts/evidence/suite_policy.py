"""Suite activation policy and milestone ownership.

An active suite is a hard gate. A suite that is not implemented yet is reported as
NOT_ACTIVE or PENDING_APPROVAL with an owning issue; it is never reported as a
passing required gate. Milestones are separate because infrastructure readiness is
not capability evaluation or an accepted regression baseline.
"""

from __future__ import annotations

from dataclasses import dataclass

from .dimensions import Activation, Milestone
from .registry import DECISION_REPLAY_SUITE, DETERMINISTIC_UNIT_SUITE


@dataclass(frozen=True, slots=True)
class SuitePolicy:
    suite_id: str
    activation: Activation
    required: bool
    owner_issue: int | None
    reason: str
    required_milestones: tuple[Milestone, ...]
    producers: tuple[str, ...] = ()
    reliability_owner_issue: int | None = None

    def __post_init__(self) -> None:
        if not self.suite_id.strip():
            raise ValueError("suite id must be non-empty")
        if not isinstance(self.required, bool):
            raise ValueError(f"{self.suite_id}: required must be a boolean")
        if self.activation is Activation.ACTIVE:
            if not self.required:
                raise ValueError(f"{self.suite_id}: an active suite must be required")
            if not self.required_milestones:
                raise ValueError(f"{self.suite_id}: an active suite needs milestones")
            if not self.producers:
                raise ValueError(f"{self.suite_id}: an active suite needs producers")
        else:
            if self.required:
                raise ValueError(f"{self.suite_id}: non-active suite cannot be required")
            if not self.reason.strip():
                raise ValueError(f"{self.suite_id}: non-active suite needs a reason")
            if self.owner_issue is None:
                raise ValueError(f"{self.suite_id}: future suite needs an owning issue")


SUITE_POLICIES: tuple[SuitePolicy, ...] = (
    SuitePolicy(
        suite_id=DETERMINISTIC_UNIT_SUITE,
        activation=Activation.ACTIVE,
        required=True,
        owner_issue=None,
        reason="Deterministic unit tests are a mandatory free gate.",
        required_milestones=(
            Milestone.INFRASTRUCTURE_READY,
            Milestone.CAPABILITY_EVALUATED,
            Milestone.REGRESSION_BASELINE_ACCEPTED,
        ),
        producers=("unit-tests", "free-suite", "cassette-policy"),
    ),
    SuitePolicy(
        suite_id=DECISION_REPLAY_SUITE,
        activation=Activation.ACTIVE,
        required=True,
        owner_issue=None,
        reason="The 8x46 offline decision-protocol replay matrix is a mandatory gate.",
        required_milestones=(
            Milestone.INFRASTRUCTURE_READY,
            Milestone.CAPABILITY_EVALUATED,
            Milestone.REGRESSION_BASELINE_ACCEPTED,
        ),
        producers=("vcr-precommit", "benchmark-report", "playback-all"),
        reliability_owner_issue=18,
    ),
    SuitePolicy(
        suite_id="security.adversarial",
        activation=Activation.NOT_ACTIVE,
        required=False,
        owner_issue=11,
        reason="Adversarial untrusted-intake evaluation is owned by issue #11 and has no producer.",
        required_milestones=(),
    ),
    SuitePolicy(
        suite_id="llm.recording.publication",
        activation=Activation.NOT_ACTIVE,
        required=False,
        owner_issue=14,
        reason="The transactional publication capability (llm.recording.publication) is "
        "delivered inside deterministic.unit; a broader standalone publication suite "
        "remains not active.",
        required_milestones=(),
    ),
    SuitePolicy(
        suite_id="tax.mutation",
        activation=Activation.PENDING_APPROVAL,
        required=False,
        owner_issue=15,
        reason="The bounded issue #15 catalog runs inside deterministic.unit (capability "
        "tax.reference.mutation_testing); a broader standalone mutation suite remains "
        "unapproved (issue #15).",
        required_milestones=(),
    ),
    SuitePolicy(
        suite_id="document.extraction",
        activation=Activation.NOT_ACTIVE,
        required=False,
        owner_issue=16,
        reason="Document extraction corpus and grader are owned by issue #16.",
        required_milestones=(),
    ),
    SuitePolicy(
        suite_id="agent.workflow",
        activation=Activation.NOT_ACTIVE,
        required=False,
        owner_issue=17,
        reason="Agent traces and workflow grader are owned by issue #17.",
        required_milestones=(),
    ),
    SuitePolicy(
        suite_id="llm.reliability",
        activation=Activation.PENDING_APPROVAL,
        required=False,
        owner_issue=18,
        reason="Repeated live trials need separate cost approval and a complete baseline "
        "(issue #18).",
        required_milestones=(),
    ),
)

SUITE_POLICY_BY_ID = {policy.suite_id: policy for policy in SUITE_POLICIES}


def suite_policy(suite_id: str) -> SuitePolicy:
    try:
        return SUITE_POLICY_BY_ID[suite_id]
    except KeyError as exc:
        raise ValueError(f"unknown suite {suite_id!r}") from exc


def validate_suite_policies(policies: tuple[SuitePolicy, ...] = SUITE_POLICIES) -> None:
    seen: set[str] = set()
    for policy in policies:
        if policy.suite_id in seen:
            raise ValueError(f"duplicate suite policy {policy.suite_id!r}")
        seen.add(policy.suite_id)


def required_active_suites() -> tuple[SuitePolicy, ...]:
    return tuple(policy for policy in SUITE_POLICIES if policy.activation is Activation.ACTIVE)
