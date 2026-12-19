"""Minimal OpenRouter transport shim for P03 orchestration tests.

Only the surface used by tests.llm.client is implemented. Every call appends a
line to FAKE_POST_LOG so tests can count physical attempts.
"""

from __future__ import annotations

import json
import os


class RequestException(Exception):  # noqa: N818 - mirrors requests.exceptions name
    pass


class ConnectTimeout(RequestException):
    pass


class ReadTimeout(RequestException):
    pass


class HTTPError(RequestException):
    def __init__(self, *args, response=None):
        super().__init__(*args)
        self.response = response


class Response:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(f"status {self.status_code}", response=self)


def post(url, *, headers=None, json=None, timeout=None, **kwargs):
    log = os.environ.get("FAKE_POST_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{url}\n")
    content = os.environ.get("FAKE_LLM_CONTENT", '{"status":"FINAL","stops":[],"reviews":[]}')
    raw_cost = os.environ.get("FAKE_LLM_COST", "0")
    try:
        cost = float(raw_cost)
    except ValueError:
        cost = None
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    if cost is not None:
        usage["cost"] = cost
    payload = {
        "id": "fake-openrouter",
        "model": os.environ.get("LLM_MODEL") or "fake-openrouter",
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": usage,
    }
    return Response(200, payload, {"x-request-id": "fake-openrouter"})
