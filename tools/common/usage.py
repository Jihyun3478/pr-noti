"""LLM cost bookkeeping: calls that were skipped before reaching the LLM.

Token usage of calls that did happen lives in tools.common.llm (usage_records). This
module only counts what was *not* sent, with the reason, so reports can show how much
work the guards saved. Nothing here holds a token or key.
"""

import sys

_skips = []


def record_skip(tool, reason):
    """Remember (and log) that `tool` skipped an LLM call for `reason` (a short code)."""
    _skips.append({"tool": tool, "reason": reason})
    print("[{}] LLM call skipped: {}".format(tool, reason), file=sys.stderr)


def skip_records():
    return [dict(item) for item in _skips]


def reset():
    del _skips[:]


def is_bot_author(pr):
    """True when the PR was opened by a bot account (Dependabot, Renovate, ...)."""
    user = pr.get("user") or {}
    return user.get("type") == "Bot" or (user.get("login") or "").lower().endswith("[bot]")
