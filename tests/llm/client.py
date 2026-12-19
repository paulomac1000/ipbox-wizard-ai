"""Small OpenRouter client used only by explicit LLM benchmark runs."""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from os import environ
from typing import Any

import requests

from .attempt_ledger import (
    COST_UNKNOWN,
    COST_ZERO,
    OUTCOME_NOT_SENT,
    OUTCOME_REJECTED,
    OUTCOME_RESPONSE_RETURNED,
    AttemptLedger,
    BudgetBlockedError,
    UnknownCostBlockedError,
    classify_cost,
)

OPENROUTER_BASE = "https://openrouter.ai/api/v1/chat/completions"
MAX_RETRY_SLEEP_SECONDS = 300.0


class PaidCostLimitError(RuntimeError):
    """Raised when a paid run reaches/exceeds its durable budget."""


class ProviderResponseError(RuntimeError):
    """Raised when a provider payload is structurally malformed (controlled)."""


def _env_limit(name: str) -> float:
    value = environ.get(name)
    if value is None:
        raise ValueError(f"{name} is required for paid runs")
    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return number


def _transport_identity(payload: dict[str, Any]) -> str:
    from .vcr.provenance import transport_identity

    return transport_identity(payload)


def _refusal_digest(refusal: object) -> str:
    return hashlib.sha256(str(refusal).encode("utf-8", "replace")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    request_id: str | None
    requested_model: str
    returned_model: str | None
    finish_reason: str | None
    native_finish_reason: str | None
    system_fingerprint: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    cost: float | None
    provider_error: str | None = None


@dataclass(frozen=True, slots=True)
class TransportAttempt:
    """One transport call: the response plus the exact payload that was sent."""

    response: LLMResponse
    payload: dict[str, Any]


class LLMClient:
    def __init__(
        self,
        require_api_key: bool = True,
        *,
        enforce_cost_limits: bool = False,
        synthetic_transport: bool = False,
        transport: Callable[..., object] | None = None,
    ):
        provider = environ.get("LLM_PROVIDER", "openrouter")
        if provider != "openrouter":
            raise ValueError("Only OpenRouter is supported by the benchmark client")
        self.api_key = environ.get("OPENROUTER_API_KEY")
        if require_api_key and not self.api_key:
            raise ValueError("OPENROUTER_API_KEY is not set")
        if transport is not None and not synthetic_transport:
            raise ValueError("an injected transport requires synthetic_transport=True")
        if synthetic_transport and transport is requests.post:
            raise ValueError("synthetic transport must not be requests.post")
        if synthetic_transport and transport is None:
            raise ValueError("synthetic_transport requires an explicit fake transport")
        if transport is None and self.api_key and not enforce_cost_limits:
            raise ValueError(
                "real paid transport requires the durable attempt ledger; "
                "use enforce_cost_limits=True or inject an explicit fake transport"
            )
        self._transport = transport
        self._last_model = ""
        self.scenario_id: str | None = None
        if enforce_cost_limits:
            self.ledger: AttemptLedger | None = AttemptLedger.from_environment(
                per_model_limit=_env_limit("LLM_MAX_COST_PER_MODEL_USD"),
                total_limit=_env_limit("LLM_MAX_TOTAL_COST_USD"),
            )
        else:
            self.ledger = None

    def call(
        self,
        payload: dict[str, Any],
        timeout: int = 180,
        *,
        retry_index: int = 0,
        scenario_id: str | None = None,
    ) -> LLMResponse:
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY is not set")
        model = str(payload["model"])
        self._last_model = model
        attempt_id: str | None = None
        if self.ledger is not None:
            try:
                attempt_id = self.ledger.admit(
                    model,
                    request_hash=_transport_identity(payload),
                    scenario_id=scenario_id if scenario_id is not None else self.scenario_id,
                    retry_index=retry_index,
                )
            except BudgetBlockedError as exc:
                raise PaidCostLimitError(f"{exc}. No further provider request is allowed.") from exc
            except UnknownCostBlockedError as exc:
                raise PaidCostLimitError(
                    f"paid response could not be cost-accounted fail-closed: {exc}. "
                    "No further provider request is allowed."
                ) from exc
        post = self._transport if self._transport is not None else requests.post
        try:
            response = post(
                OPENROUTER_BASE,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://github.com/paulomac1000/ipbox-wizard-ai",
                    "X-Title": "ipbox-wizard-ai model benchmark",
                },
                json=payload,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.ConnectTimeout:
            # Connect phase timed out before request bytes were sent: no charge.
            if attempt_id is not None:
                self.ledger.settle_cost(attempt_id, COST_ZERO, 0)
                self.ledger.settle_terminal(attempt_id, OUTCOME_NOT_SENT)
            raise
        except requests.ReadTimeout:
            if attempt_id is not None:
                self.ledger.mark_unresolved(
                    attempt_id,
                    "read timeout: outcome unknown",
                    reason_kind="ambiguous_transport",
                )
            raise
        except requests.RequestException as exc:
            if attempt_id is not None:
                self.ledger.mark_unresolved(
                    attempt_id,
                    f"ambiguous transport failure: {type(exc).__name__}",
                    reason_kind="ambiguous_transport",
                )
            raise
        redirected = 300 <= response.status_code < 400
        http_error: requests.HTTPError | None = None
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            http_error = exc
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            if attempt_id is not None:
                self._settle_unknown(
                    attempt_id, "invalid JSON: cost unknown", reason_kind="unknown_cost"
                )
            if http_error is not None:
                raise http_error from exc
            raise
        if not isinstance(data, dict):
            if attempt_id is not None:
                self._settle_unknown(
                    attempt_id, "non-object JSON root: cost unknown", reason_kind="unknown_cost"
                )
            if http_error is not None:
                raise http_error
            raise ValueError("OpenRouter response root must be an object")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        if attempt_id is not None:
            # Account known cost durably before any later failure can discard it.
            cost_state, cost_value = classify_cost(usage.get("cost"))
            self.ledger.settle_cost(attempt_id, cost_state, cost_value)
            if cost_state == COST_UNKNOWN:
                self.ledger.mark_unresolved(
                    attempt_id,
                    "missing or invalid provider cost",
                    reason_kind="unknown_cost",
                )
                # One authoritative cost-admission decision: a cost the canonical
                # ledger classifies as UNKNOWN must never return an admissible
                # response to the recorder, or a cassette could be published for
                # an attempt the ledger cannot financially qualify.
                self.ledger.settle_terminal(attempt_id, OUTCOME_REJECTED)
                raise ProviderResponseError(
                    "provider cost is not admissible: durable attempt ledger "
                    "classified the reported cost as UNKNOWN; response rejected "
                    "before cassette publication"
                )
        if redirected:
            if attempt_id is not None:
                self.ledger.settle_terminal(attempt_id, OUTCOME_REJECTED)
            raise ProviderResponseError("provider redirect is not admitted")
        if http_error is not None:
            if attempt_id is not None:
                self.ledger.settle_terminal(attempt_id, OUTCOME_REJECTED)
            raise http_error
        try:
            content, provider_error = self._admit_message(data)
        except ProviderResponseError:
            if attempt_id is not None:
                self.ledger.settle_terminal(attempt_id, OUTCOME_REJECTED)
            raise
        choice = data["choices"][0]
        result = LLMResponse(
            content=content,
            request_id=data.get("id") or response.headers.get("x-request-id"),
            requested_model=str(payload["model"]),
            returned_model=data.get("model"),
            finish_reason=choice.get("finish_reason"),
            native_finish_reason=choice.get("native_finish_reason"),
            system_fingerprint=data.get("system_fingerprint"),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            cost=usage.get("cost"),
            provider_error=provider_error,
        )
        if attempt_id is not None:
            self.ledger.settle_terminal(attempt_id, OUTCOME_RESPONSE_RETURNED)
        return result

    @staticmethod
    def _admit_message(data: dict[str, Any]) -> tuple[str, str | None]:
        """One canonical admission for content/refusal shapes.

        Every refusal shape is sanitized to a bounded digest; raw refusal text is
        never embedded, so it cannot leak into exceptions or rejected records.
        """
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("OpenRouter returned no choices")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderResponseError(
                f"OpenRouter choice is not an object: {type(choice).__name__}"
            )
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderResponseError(
                f"OpenRouter message is not an object: {type(message).__name__}"
            )
        raw_content = message.get("content")
        refusal = message.get("refusal")
        refusal_present = refusal is not None and not (
            isinstance(refusal, str) and not refusal.strip()
        )
        digest = _refusal_digest(refusal) if refusal_present else None
        if isinstance(raw_content, str) and raw_content.strip():
            if refusal_present:
                raise ProviderResponseError(
                    "provider returned an explicit refusal; response rejected "
                    f"(refusal_sha256={digest})"
                )
            return raw_content, None
        if isinstance(raw_content, str):
            if refusal_present:
                return "", f"empty content; refusal_sha256={digest}"
            return "", "empty content"
        if refusal_present:
            return "", f"non-string content; refusal_sha256={digest}"
        return "", f"non-string content: {type(raw_content).__name__}"

    def _settle_unknown(
        self,
        attempt_id: str,
        reason: str,
        *,
        reason_kind: str = "generic",
    ) -> None:
        assert self.ledger is not None
        self.ledger.settle_cost(attempt_id, COST_UNKNOWN, 0)
        self.ledger.mark_unresolved(attempt_id, reason, reason_kind=reason_kind)

    def raise_if_cost_limit_exceeded(self) -> None:
        if self.ledger is not None:
            try:
                self.ledger.assert_qualified(self._last_model)
            except BudgetBlockedError as exc:
                raise PaidCostLimitError(f"{exc}. No further provider request is allowed.") from exc
            except UnknownCostBlockedError as exc:
                raise PaidCostLimitError(
                    f"paid response could not be cost-accounted fail-closed: {exc}. "
                    "No further provider request is allowed."
                ) from exc

    @staticmethod
    def _retry_after_seconds(response: requests.Response | None) -> float | None:
        if response is None:
            return None
        value = response.headers.get("Retry-After")
        if not value:
            return None
        value = value.strip()
        try:
            seconds = float(value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            seconds = (retry_at - datetime.now(UTC)).total_seconds()
        if seconds != seconds:  # NaN
            return None
        if seconds == float("inf"):
            return MAX_RETRY_SLEEP_SECONDS
        if seconds < 0:
            return 0.0
        return min(seconds, MAX_RETRY_SLEEP_SECONDS)

    def call_with_retry(
        self,
        payload: dict[str, Any],
        *,
        retries: int = 2,
        delay: int = 10,
        timeout: int = 180,
        scenario_id: str | None = None,
    ) -> LLMResponse:
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            sleep_seconds: float | None = None
            try:
                return self.call(
                    payload,
                    timeout=timeout,
                    retry_index=attempt,
                    scenario_id=scenario_id,
                )
            except requests.HTTPError as exc:
                last_error = exc
                status = exc.response.status_code if exc.response is not None else None
                if status not in {429, 503} or attempt == retries:
                    raise
                sleep_seconds = self._retry_after_seconds(exc.response)
            except requests.ConnectTimeout as exc:
                last_error = exc
                if attempt == retries:
                    raise
            if attempt < retries:
                wait = sleep_seconds if sleep_seconds is not None else delay * (attempt + 1)
                time.sleep(min(max(0.0, wait), MAX_RETRY_SLEEP_SECONDS))
        assert last_error is not None
        raise last_error
