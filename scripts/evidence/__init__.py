"""Capability-level coverage and evaluation evidence reporting.

This package turns real producer artifacts (pytest JUnit XML, producer exit codes,
the existing benchmark summary, git identity) into a single machine-readable report
that keeps coverage, execution, provenance, activation and compatibility separate.
"""

from __future__ import annotations

SCHEMA_VERSION = "capability-evidence/1"
PRODUCER_RECEIPT_VERSION = "producer-receipt/1"
RUN_CONTEXT_VERSION = "evidence-run/1"

__all__ = ["PRODUCER_RECEIPT_VERSION", "RUN_CONTEXT_VERSION", "SCHEMA_VERSION"]
