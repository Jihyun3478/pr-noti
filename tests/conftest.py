"""Shared test helpers: a fake HTTP layer so no test ever touches the network."""

import json as jsonlib
import re
from pathlib import Path

import pytest
import requests
import yaml
from requests.structures import CaseInsensitiveDict

GITHUB_SECRET = "ghp_SECRET_github_token_123"
SLACK_SECRET = "xoxb-SECRET-slack-token-456"
LLM_SECRET = "sk-ant-SECRET-llm-key-789"
ALL_SECRETS = (GITHUB_SECRET, SLACK_SECRET, LLM_SECRET)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None, links=None,
                 text=None, invalid_json=False):
        self.status_code = status_code
        self._json = json_data
        self._invalid_json = invalid_json
        self.headers = CaseInsensitiveDict(headers or {})
        self.links = links or {}
        if text is not None:
            self.text = text
        elif json_data is not None and not invalid_json:
            self.text = jsonlib.dumps(json_data)
        else:
            self.text = ""

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        if self._invalid_json or self._json is None:
            raise ValueError("no JSON")
        return self._json


class FakeHTTP:
    """Replaces requests.request / requests.post.

    Queue responses with `queue(...)` (an Exception instance is raised), or set
    `handler` to a function(call_dict) -> FakeResponse. Every call is recorded in `calls`.
    """

    def __init__(self):
        self.responses = []
        self.calls = []
        self.handler = None

    def queue(self, *responses):
        self.responses.extend(responses)

    def request(self, method, url, **kwargs):
        call = {"method": method, "url": url, **kwargs}
        self.calls.append(call)
        if self.handler is not None:
            return self.handler(call)
        assert self.responses, "unexpected HTTP call: {} {}".format(method, url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


@pytest.fixture(autouse=True)
def secrets_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", GITHUB_SECRET)
    monkeypatch.setenv("SLACK_BOT_TOKEN", SLACK_SECRET)
    monkeypatch.setenv("LLM_API_KEY", LLM_SECRET)
    monkeypatch.setenv("LLM_MODEL", "test-model")


@pytest.fixture(autouse=True)
def fresh_llm_usage():
    from tools.common import llm, usage
    llm.reset_usage()
    usage.reset()
    yield
    llm.reset_usage()
    usage.reset()


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Record sleeps instead of waiting."""
    recorded = []
    monkeypatch.setattr("time.sleep", lambda seconds: recorded.append(seconds))
    return recorded


@pytest.fixture
def http(monkeypatch):
    fake = FakeHTTP()
    monkeypatch.setattr(requests, "request", fake.request)
    monkeypatch.setattr(requests, "post", fake.post)
    return fake


WORKFLOW_DIR = Path(__file__).resolve().parent.parent / ".github" / "workflows"
WORKFLOW_PATH = WORKFLOW_DIR / "pr-noti.yml"


def workflow_files():
    return sorted(WORKFLOW_DIR.glob("*.yml"))


def load_workflow(name="pr-noti.yml"):
    wf = yaml.safe_load((WORKFLOW_DIR / name).read_text())
    wf["on"] = wf.pop(True, wf.get("on"))  # PyYAML reads the bare key `on` as boolean True
    return wf


def evaluate_condition(condition, *, action="", draft=False, base="", target="", ref=""):
    """Evaluate a job `if:` built only from the atoms below, joined with && / || / ( ).

    Anything else in the expression fails the test, so a new kind of condition cannot slip
    through unchecked. `target` is the value of the repository variable TARGET_BASE_BRANCH.
    """
    expr = " ".join(str(condition).split())
    atoms = [
        (r"vars\.TARGET_BASE_BRANCH != ''", target != ""),
        (r"github\.event\.pull_request\.base\.ref == vars\.TARGET_BASE_BRANCH", base == target),
        (r"github\.ref == format\('refs/heads/\{0\}', vars\.TARGET_BASE_BRANCH\)",
         ref == "refs/heads/" + target),
    ]
    for pattern, value in atoms:
        expr = re.sub(pattern, str(value), expr)
    expr = re.sub(r"github\.event\.action == '(\w+)'", lambda m: str(action == m.group(1)), expr)
    expr = expr.replace("!github.event.pull_request.draft", "(not draft)")
    expr = expr.replace("||", " or ").replace("&&", " and ")
    assert re.fullmatch(r"(True|False|and|or|not|draft|\(|\)|\s)+", expr), expr  # nothing else
    return eval(expr, {"__builtins__": {}}, {"draft": draft})


def assert_no_secrets(*texts):
    for text in texts:
        for secret in ALL_SECRETS:
            assert secret not in text, "a secret leaked into: " + text[:200]
