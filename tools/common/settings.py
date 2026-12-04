"""Tunable settings read from config/llm.yml (no secrets live here)."""

import sys
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "llm.yml"
DEFAULT_RESUMMARY_PERCENT = 30.0


def resummary_change_percent(path=None):
    """Percent change in changed lines that justifies re-summarizing a PR (default 30)."""
    path = Path(path) if path else CONFIG_PATH
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        print("[settings] cannot read {}; using the default {}%".format(
            path.name, DEFAULT_RESUMMARY_PERCENT), file=sys.stderr)
        return DEFAULT_RESUMMARY_PERCENT
    value = data.get("resummary_change_percent", DEFAULT_RESUMMARY_PERCENT) \
        if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        print("[settings] resummary_change_percent must be a number >= 0; using the default {}%"
              .format(DEFAULT_RESUMMARY_PERCENT), file=sys.stderr)
        return DEFAULT_RESUMMARY_PERCENT
    return float(value)
