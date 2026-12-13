"""Independent evidence dimensions.

A single status cannot answer whether a capability applies, how completely it is
covered, whether the producing tests executed, how trustworthy the artifact is,
whether its suite is an active gate and whether it matches the current checkout.
Each question keeps its own dimension so a PASS in one never implies another.
"""

from __future__ import annotations

from enum import StrEnum


class Applicability(StrEnum):
    APPLICABLE = "APPLICABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


class Coverage(StrEnum):
    DIRECT = "DIRECT"
    PARTIAL = "PARTIAL"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class Execution(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    SKIPPED = "SKIPPED"
    NOT_RUN = "NOT_RUN"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


class EvidenceKind(StrEnum):
    UNIT = "UNIT"
    CONTRACT = "CONTRACT"
    MOCK = "MOCK"
    REPLAY = "REPLAY"
    LIVE = "LIVE"


class Provenance(StrEnum):
    VERIFIED = "VERIFIED"
    UNKNOWN = "UNKNOWN"
    INVALID = "INVALID"


class Activation(StrEnum):
    ACTIVE = "ACTIVE"
    NOT_ACTIVE = "NOT_ACTIVE"
    PENDING_APPROVAL = "PENDING_APPROVAL"


class Compatibility(StrEnum):
    CURRENT = "CURRENT"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"
    INCOMPATIBLE = "INCOMPATIBLE"


class Milestone(StrEnum):
    INFRASTRUCTURE_READY = "INFRASTRUCTURE_READY"
    CAPABILITY_EVALUATED = "CAPABILITY_EVALUATED"
    REGRESSION_BASELINE_ACCEPTED = "REGRESSION_BASELINE_ACCEPTED"
    RELIABILITY_EVALUATED = "RELIABILITY_EVALUATED"


class MilestoneState(StrEnum):
    ACHIEVED = "ACHIEVED"
    NOT_ACHIEVED = "NOT_ACHIEVED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PENDING_APPROVAL = "PENDING_APPROVAL"


class ExecutionMode(StrEnum):
    LOCAL_UNIT = "local_unit"
    OFFLINE_REPLAY = "offline_replay"
    MIXED_OFFLINE = "mixed_offline"
    UNKNOWN = "UNKNOWN"


class EvidenceStatus(StrEnum):
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    INVALID = "INVALID"
    BLOCKED = "BLOCKED"
    FAIL = "FAIL"


NON_CONFIRMED_EXECUTION = frozenset(
    {
        Execution.SKIPPED,
        Execution.NOT_RUN,
        Execution.BLOCKED,
        Execution.UNKNOWN,
    }
)

NON_CONFIRMED_COVERAGE = frozenset({Coverage.NONE, Coverage.UNKNOWN})
