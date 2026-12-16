"""Immutable recording provenance and separate offline-validation identity.

This module is the single canonical owner of *what was actually recorded* versus
*what the current engine can revalidate offline*. The two are deliberately
different objects:

* :class:`RecordingProvenance` is written once by the recorder and is immutable
  for a given recording identity. Offline refresh must never rewrite it.
* :class:`ValidationRecord` is derived, refreshable and versioned. It records
  the current request identity, the current engine identity and the resulting
  compatibility classification.

Trust boundary (documented, not implied): SHA-256 proves integrity relative to a
trusted reference. It is not a provider signature and not independent proof of
authenticity. ``response_content_sha256`` is the identity of the *persisted model
text*; this repository never stores a raw HTTP response body, so no function here
may claim wire-byte identity. ``transport_payload_hash`` is the canonical
identity of the JSON payload handed to the transport layer, not of the bytes
that travelled on the wire.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

CASSETTE_SCHEMA_VERSION = "cassette/v2"
PROVENANCE_SCHEMA_VERSION = "recording-provenance/v1"
VALIDATION_SCHEMA_VERSION = "validation/v1"

SPEC_DOMAIN = "ipbox.vcr.request-spec/v1"
TRANSPORT_DOMAIN = "ipbox.vcr.transport-payload/v1"
RESPONSE_DOMAIN = "ipbox.vcr.response-content/v1"

PAYLOAD_SOURCE_CAPTURED = "captured-at-transport"
PAYLOAD_SOURCE_RECONSTRUCTED = "reconstructed-from-recording-revision"
PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT = "reconstructed-from-current-revision"

VALIDATOR_IDENTITY = "ipbox.vcr.validator/v2"


class ProvenanceStatus(str, Enum):
    """Trust in the recording origin. Never inferred from semantic matching."""

    VERIFIED = "VERIFIED"
    UNKNOWN = "UNKNOWN"
    INVALID = "INVALID"


class Compatibility(str, Enum):
    """Relationship between the recorded request and the current request."""

    EXACT_REQUEST = "exact-request"
    HISTORICAL_ONLY = "historical-only"
    INCOMPATIBLE = "incompatible"


def _reject_nonfinite(value: Any, path: str = "$") -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"non-finite number is not allowed in canonical identity at {path}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_nonfinite(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_nonfinite(item, f"{path}[{index}]")


def canonical_json(value: Any) -> str:
    """Deterministic UTF-8 JSON: stable key order, list order preserved, no NaN."""
    _reject_nonfinite(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _domain_digest(domain: str, material: str) -> str:
    return hashlib.sha256(f"{domain}\0{material}".encode()).hexdigest()


def spec_identity(canonical_dict: Mapping[str, Any]) -> str:
    """Canonical request *specification* identity (the historic ``request_hash``)."""
    # Byte-for-byte the historical request_hash so committed recordings stay valid.
    return hashlib.sha256(canonical_json(canonical_dict).encode("utf-8")).hexdigest()


def transport_identity(payload: Mapping[str, Any]) -> str:
    """Canonical identity of the payload handed to the transport layer."""
    return _domain_digest(TRANSPORT_DOMAIN, canonical_json(dict(payload)))


def response_identity(content: str) -> str:
    """Identity of the exact persisted model text (not the HTTP wire body)."""
    if not isinstance(content, str):
        raise ValueError("response content must be a string")
    return _domain_digest(RESPONSE_DOMAIN, content)


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")
    return value


def _sha256(name: str, value: Any) -> str:
    text = _text(name, value)
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        raise ValueError(f"{name} must be 64 lowercase hexadecimal characters")
    return text


def _timestamp(name: str, value: Any) -> str:
    text = _text(name, value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return text


def _exact_fields(name: str, value: Mapping[str, Any], expected: frozenset[str]) -> None:
    actual = set(value)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        raise ValueError(f"{name} fields mismatch; missing={missing}, extra={extra}")


RECORDING_FIELDS = frozenset(
    {
        "schema_version",
        "spec_hash",
        "transport_payload_hash",
        "payload_identity_source",
        "response_content_sha256",
        "provenance_status",
        "evidence",
    }
)

_EVIDENCE_FIELDS = frozenset(
    {
        "recording_revision",
        "earliest_commit",
        "code_revision_evidence",
        "reconstruction",
    }
)

VALIDATION_FIELDS = frozenset(
    {
        "schema_version",
        "spec_hash",
        "transport_payload_hash",
        "engine_source_hash",
        "fingerprint",
        "validator",
        "compatibility",
        "validated_at",
    }
)


def _optional_text(name: str, value: Any) -> str | None:
    if value is None:
        return None
    return _text(name, value)


@dataclass(frozen=True, slots=True)
class RecordingEvidence:
    """Where the recording evidence comes from, with its explicit limitations."""

    recording_revision: str | None = None
    earliest_commit: str | None = None
    code_revision_evidence: str | None = None
    reconstruction: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "recording_revision",
            "code_revision_evidence",
            "reconstruction",
        ):
            _optional_text(name, getattr(self, name))
        if self.earliest_commit is not None:
            text = _text("earliest_commit", self.earliest_commit)
            if len(text) != 40 or any(c not in "0123456789abcdef" for c in text):
                raise ValueError("earliest_commit must be a 40-character lowercase git object id")

    def to_mapping(self) -> dict[str, Any]:
        return {
            "recording_revision": self.recording_revision,
            "earliest_commit": self.earliest_commit,
            "code_revision_evidence": self.code_revision_evidence,
            "reconstruction": self.reconstruction,
        }

    @classmethod
    def from_mapping(cls, value: Any) -> RecordingEvidence:
        if not isinstance(value, Mapping):
            raise ValueError("recording evidence must be a mapping")
        _exact_fields("recording evidence", value, _EVIDENCE_FIELDS)
        return cls(**value)


@dataclass(frozen=True, slots=True)
class RecordingProvenance:
    """Immutable, versioned provenance for one recording identity."""

    spec_hash: str
    transport_payload_hash: str
    response_content_sha256: str
    provenance_status: ProvenanceStatus
    payload_identity_source: str = PAYLOAD_SOURCE_RECONSTRUCTED
    evidence: RecordingEvidence = field(default_factory=RecordingEvidence)
    schema_version: str = PROVENANCE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != PROVENANCE_SCHEMA_VERSION:
            raise ValueError(f"recording schema_version must equal {PROVENANCE_SCHEMA_VERSION!r}")
        _sha256("recording spec_hash", self.spec_hash)
        _sha256("recording transport_payload_hash", self.transport_payload_hash)
        _sha256("recording response_content_sha256", self.response_content_sha256)
        if not isinstance(self.provenance_status, ProvenanceStatus):
            raise ValueError("provenance_status must be a ProvenanceStatus")
        allowed_sources = {
            PAYLOAD_SOURCE_CAPTURED,
            PAYLOAD_SOURCE_RECONSTRUCTED,
            PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT,
        }
        if self.payload_identity_source not in allowed_sources:
            raise ValueError(
                "payload_identity_source must be one of " + ", ".join(sorted(allowed_sources))
            )
        if not isinstance(self.evidence, RecordingEvidence):
            raise ValueError("evidence must be RecordingEvidence")
        if self.provenance_status is ProvenanceStatus.VERIFIED:
            # A recording is VERIFIED either because the controlled recorder
            # captured its payload/response directly, or because its committed
            # identity was reproduced at a historical revision. An engine hash is
            # not a recording revision and never qualifies on its own.
            captured = self.payload_identity_source == PAYLOAD_SOURCE_CAPTURED
            reconstructed = (
                self.evidence.earliest_commit is not None
                and self.evidence.code_revision_evidence is not None
            )
            if not self.evidence.recording_revision:
                raise ValueError("VERIFIED provenance requires a recording revision identity")
            if not (captured or reconstructed):
                raise ValueError(
                    "VERIFIED provenance requires either capture evidence or a historical "
                    "revision whose reconstruction binds this exact identity"
                )
            if self.payload_identity_source == PAYLOAD_SOURCE_RECONSTRUCTED_CURRENT:
                raise ValueError(
                    "provenance reconstructed from the current revision cannot be VERIFIED "
                    "historical evidence; re-migrate from the recording revision"
                )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "spec_hash": self.spec_hash,
            "transport_payload_hash": self.transport_payload_hash,
            "payload_identity_source": self.payload_identity_source,
            "response_content_sha256": self.response_content_sha256,
            "provenance_status": self.provenance_status.value,
            "evidence": self.evidence.to_mapping(),
        }

    @classmethod
    def from_mapping(cls, value: Any) -> RecordingProvenance:
        if not isinstance(value, Mapping):
            raise ValueError("recording must be a mapping")
        _exact_fields("recording", value, RECORDING_FIELDS)
        raw_status = value["provenance_status"]
        try:
            status = ProvenanceStatus(raw_status)
        except ValueError as exc:
            raise ValueError(f"invalid provenance_status {raw_status!r}") from exc
        return cls(
            schema_version=value["schema_version"],
            spec_hash=value["spec_hash"],
            transport_payload_hash=value["transport_payload_hash"],
            payload_identity_source=value["payload_identity_source"],
            response_content_sha256=value["response_content_sha256"],
            provenance_status=status,
            evidence=RecordingEvidence.from_mapping(value["evidence"]),
        )


@dataclass(frozen=True, slots=True)
class ValidationRecord:
    """Derived, refreshable identity of the current offline validation context."""

    spec_hash: str
    transport_payload_hash: str
    engine_source_hash: str
    fingerprint: str
    compatibility: Compatibility
    validated_at: str
    validator: str = VALIDATOR_IDENTITY
    schema_version: str = VALIDATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != VALIDATION_SCHEMA_VERSION:
            raise ValueError(f"validation schema_version must equal {VALIDATION_SCHEMA_VERSION!r}")
        _sha256("validation spec_hash", self.spec_hash)
        _sha256("validation transport_payload_hash", self.transport_payload_hash)
        _sha256("validation engine_source_hash", self.engine_source_hash)
        text = _text("validation fingerprint", self.fingerprint)
        if not text.startswith("canonical-source_"):
            raise ValueError("validation fingerprint must start with 'canonical-source_'")
        _sha256("validation fingerprint digest", text.removeprefix("canonical-source_"))
        if not isinstance(self.compatibility, Compatibility):
            raise ValueError("compatibility must be a Compatibility")
        _timestamp("validation validated_at", self.validated_at)
        _text("validation validator", self.validator)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "spec_hash": self.spec_hash,
            "transport_payload_hash": self.transport_payload_hash,
            "engine_source_hash": self.engine_source_hash,
            "fingerprint": self.fingerprint,
            "validator": self.validator,
            "compatibility": self.compatibility.value,
            "validated_at": self.validated_at,
        }

    @classmethod
    def from_mapping(cls, value: Any) -> ValidationRecord:
        if not isinstance(value, Mapping):
            raise ValueError("validation must be a mapping")
        _exact_fields("validation", value, VALIDATION_FIELDS)
        raw = value["compatibility"]
        try:
            compatibility = Compatibility(raw)
        except ValueError as exc:
            raise ValueError(f"invalid compatibility {raw!r}") from exc
        return cls(
            schema_version=value["schema_version"],
            spec_hash=value["spec_hash"],
            transport_payload_hash=value["transport_payload_hash"],
            engine_source_hash=value["engine_source_hash"],
            fingerprint=value["fingerprint"],
            validator=value["validator"],
            compatibility=compatibility,
            validated_at=value["validated_at"],
        )


def classify_compatibility(
    recorded_spec_hash: str,
    current_spec_hash: str,
    recorded_transport_hash: str,
    current_transport_hash: str,
) -> Compatibility:
    """Classify recorded-vs-current request identity without using file names.

    A material request change is detected through identity, never through the
    name of a changed source file: an engine change that alters
    ``expected_decision`` alters the prompt and therefore the spec identity.
    """
    if (
        recorded_spec_hash == current_spec_hash
        and recorded_transport_hash == current_transport_hash
    ):
        return Compatibility.EXACT_REQUEST
    # Anything else means the material request the model received differs from
    # the current request. That is historical evidence, never exact-request
    # evidence -- regardless of whether the response still passes semantics.
    return Compatibility.HISTORICAL_ONLY


def recording_identity_errors(cassette: Any, manifest_entry: Any) -> list[str]:
    """Cross-check cassette provenance against its manifest projection."""
    errors: list[str] = []
    pairs = (
        ("spec_hash", cassette.recording.spec_hash, manifest_entry.spec_hash),
        (
            "transport_payload_hash",
            cassette.recording.transport_payload_hash,
            manifest_entry.transport_payload_hash,
        ),
        (
            "response_content_sha256",
            cassette.recording.response_content_sha256,
            manifest_entry.response_content_sha256,
        ),
        (
            "provenance_status",
            cassette.recording.provenance_status.value,
            manifest_entry.provenance_status,
        ),
    )
    for name, recorded, projected in pairs:
        if recorded != projected:
            errors.append(f"manifest {name} mismatch")
    return errors


def exact_request_admission_errors(
    recording: RecordingProvenance,
    validation: ValidationRecord,
    *,
    current_spec_hash: str,
    current_transport_hash: str,
) -> list[str]:
    """Canonical exact-request admission policy shared by every consumer.

    A recording is exact-request eligible only when its *origin* is VERIFIED and
    both recorded identities equal the current ones and the derived validation
    record certifies the same thing. Possessing a matching hash is not enough:
    UNKNOWN provenance can never satisfy the required gate.
    """
    errors: list[str] = []
    if recording.provenance_status is not ProvenanceStatus.VERIFIED:
        errors.append(
            f"provenance_status is {recording.provenance_status.value}; "
            "not eligible for the exact-request recording gate"
        )
    if recording.spec_hash != current_spec_hash:
        errors.append("recorded request spec hash does not match the exact current request")
    if recording.transport_payload_hash != current_transport_hash:
        errors.append("recorded transport payload hash does not match the current payload")
    if validation.compatibility is not Compatibility.EXACT_REQUEST:
        errors.append(
            f"validation compatibility is {validation.compatibility.value}; "
            "not an exact-request recording"
        )
    if validation.spec_hash != current_spec_hash:
        errors.append("validation request spec hash is stale")
    if validation.transport_payload_hash != current_transport_hash:
        errors.append("validation transport payload hash is stale")
    return errors
