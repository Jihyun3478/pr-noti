"""The single entry point for LLM calls (Anthropic Messages API over plain requests).

The API key comes from LLM_API_KEY and the model name from LLM_MODEL (never hardcoded).
The key is never logged or put in errors. Output must be a JSON object; anything
that fails to parse or lacks the required keys is discarded after one retry.
"""

import json
import os
import re
import sys

import requests

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
TIMEOUT_SECONDS = 120
MAX_ATTEMPTS = 2  # first try + one retry
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```\s*$", re.DOTALL)


class LLMError(Exception):
    """The LLM call failed or produced an unusable response."""


class _Retryable(LLMError):
    """A failure worth one more attempt (transient HTTP error, bad JSON, missing keys)."""


def _config():
    api_key = os.environ.get("LLM_API_KEY")
    model = os.environ.get("LLM_MODEL")
    if not api_key:
        raise LLMError("LLM_API_KEY is not set")
    if not model:
        raise LLMError("LLM_MODEL is not set")
    return api_key, model


def _request_text(api_key, model, system, user, max_tokens):
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }
    try:
        resp = requests.post(API_URL, headers=headers, json=body, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise _Retryable("request failed: " + type(exc).__name__) from None

    if resp.status_code >= 400:
        message = ""
        try:
            error = resp.json().get("error", {})
            message = str(error.get("message", ""))[:200] if isinstance(error, dict) else ""
        except ValueError:
            pass
        text = "HTTP {} from LLM API{}".format(resp.status_code, ": " + message if message else "")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise _Retryable(text)
        raise LLMError(text)  # 4xx (bad key, bad request) will not fix itself

    try:
        data = resp.json()
    except ValueError:
        raise _Retryable("LLM API returned a non-JSON response") from None

    usage = data.get("usage") or {}
    print("[llm] model={} input_tokens={} output_tokens={}".format(
        model, usage.get("input_tokens", "?"), usage.get("output_tokens", "?")), file=sys.stderr)

    blocks = data.get("content") or []
    return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")


def _parse_json_object(text):
    stripped = text.strip()
    fenced = _FENCE_RE.match(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    try:
        data = json.loads(stripped)
    except ValueError:
        raise _Retryable("response is not valid JSON") from None
    if not isinstance(data, dict):
        raise _Retryable("response JSON is not an object")
    return data


def call_json(system, user, required_keys, max_tokens=1024):
    """Call the model and return its JSON object response as a dict.

    Retries once if the response is not a JSON object containing every key in
    `required_keys` (or on a transient HTTP error), then raises LLMError.
    Input/output token counts of every call are written to stderr.
    """
    api_key, model = _config()
    last_error = None
    for _ in range(MAX_ATTEMPTS):
        try:
            data = _parse_json_object(_request_text(api_key, model, system, user, max_tokens))
            missing = [key for key in required_keys if key not in data]
            if missing:
                raise _Retryable("response is missing keys: " + ", ".join(missing))
            return data
        except _Retryable as exc:
            last_error = exc
    raise LLMError("LLM call failed after {} attempts: {}".format(MAX_ATTEMPTS, last_error))
