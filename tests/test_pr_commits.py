import json

import pytest

from tests.conftest import FakeResponse, assert_no_secrets, load_workflow
from tools import pr_commits
from tools.common import github, slack
from tools.common.github import GitHubError

REPO = "me/sandbox"
OLD, NEW = "a" * 40, "b" * 40
STATE = {"channel": "C123", "thread_ts": "1700.0001", "last_sha": OLD}


def make_commit(n, message=None, author="Kim"):
    sha = "{:07d}".format(n) + "f" * 33
    return {
        "sha": sha,
        "html_url": "https://github.com/me/sandbox/commit/" + sha,
        "commit": {"message": message or "commit {}\n\nlong body".format(n), "author": {"name": author}},
        "author": {"login": author.lower()},
    }


def make_pr(**overrides):
    pr = {"number": 12, "draft": False, "head": {"sha": NEW}}
    pr.update(overrides)
    return pr


class Env:
    def __init__(self):
        self.pr = make_pr()
        self.state = dict(STATE)
        self.compare_result = {"status": "ahead", "commits": [make_commit(1), make_commit(2)]}
        self.pr_commits = [make_commit(n) for n in range(100, 112)]
        self.posted = []
        self.state_writes = []
        self.calls = []


@pytest.fixture
def env(monkeypatch):
    e = Env()

    def get_pr(repo, pr):
        e.calls.append("get_pr")
        return e.pr

    def get_state(repo, pr):
        e.calls.append("get_state")
        return e.state

    def compare(repo, base, head):
        e.calls.append(("compare", base, head))
        if isinstance(e.compare_result, Exception):
            raise e.compare_result
        return e.compare_result

    def list_commits(repo, pr):
        e.calls.append("list_commits")
        return e.pr_commits

    def set_state(repo, pr, **kv):
        e.state_writes.append(kv)
        return kv

    def post_message(channel, text, blocks=None, thread_ts=None, dry_run=False):
        e.posted.append({"channel": channel, "text": text, "blocks": blocks,
                         "thread_ts": thread_ts, "dry_run": dry_run})
        return "1700.0002"

    monkeypatch.setattr(github, "get_pr", get_pr)
    monkeypatch.setattr(github, "get_state", get_state)
    monkeypatch.setattr(github, "compare", compare)
    monkeypatch.setattr(github, "list_commits", list_commits)
    monkeypatch.setattr(github, "set_state", set_state)
    monkeypatch.setattr(slack, "post_message", post_message)
    return e


def message_text(posted):
    return json.dumps(posted["blocks"], ensure_ascii=False) + posted["text"]


# ---- normal path --------------------------------------------------------

def test_replies_in_thread_with_new_commits_and_advances_last_sha(env):
    assert pr_commits.run(REPO, 12) == 0

    assert ("compare", OLD, NEW) in env.calls
    (posted,) = env.posted
    assert posted["channel"] == "C123"
    assert posted["thread_ts"] == "1700.0001"  # a reply, not a new top-level message
    text = message_text(posted)
    assert "새 커밋 2개" in text
    assert "0000001" in text and "0000002" in text  # short SHAs
    assert "commit 1" in text and "commit 2" in text
    assert "long body" not in text  # first line of the message only
    assert "Kim" in text
    assert "github.com/me/sandbox/commit/0000001" in text

    assert env.state_writes == [{"last_sha": NEW}]  # only last_sha is touched


def test_missed_pushes_are_sent_together_by_the_next_run(env):
    """An earlier run was cancelled: last_sha still points before BOTH pushes."""
    env.compare_result = {"status": "ahead", "commits": [make_commit(n) for n in (1, 2, 3)]}
    pr_commits.run(REPO, 12)
    (posted,) = env.posted
    assert "새 커밋 3개" in message_text(posted)
    assert env.state_writes == [{"last_sha": NEW}]


def test_uses_current_pr_head_not_event_payload(env):
    env.pr = make_pr(head={"sha": "c" * 40})
    pr_commits.run(REPO, 12)
    assert ("compare", OLD, "c" * 40) in env.calls
    assert env.state_writes == [{"last_sha": "c" * 40}]


def test_more_than_twenty_commits_are_folded(env):
    env.compare_result = {"status": "ahead", "commits": [make_commit(n) for n in range(1, 26)]}
    pr_commits.run(REPO, 12)
    text = message_text(env.posted[0])
    assert "새 커밋 25개" in text
    assert "commit 10" in text and "commit 11" not in text
    assert "외 15개" in text


def test_exactly_twenty_commits_are_all_shown(env):
    env.compare_result = {"status": "ahead", "commits": [make_commit(n) for n in range(1, 21)]}
    pr_commits.run(REPO, 12)
    text = message_text(env.posted[0])
    assert "commit 20" in text and "외 " not in text


def test_slack_markup_in_commit_message_is_escaped(env):
    env.compare_result = {"status": "ahead", "commits": [
        make_commit(1, message="fix <!channel> & <@U1>", author="<!here>")]}
    pr_commits.run(REPO, 12)
    text = message_text(env.posted[0])
    assert "<!channel>" not in text and "<!here>" not in text and "<@U1>" not in text
    assert "&lt;!channel&gt; &amp; &lt;@U1&gt;" in text


def test_author_falls_back_to_github_login(env):
    commit = make_commit(1)
    commit["commit"]["author"] = {}
    commit["author"] = {"login": "octocat"}
    env.compare_result = {"status": "ahead", "commits": [commit]}
    pr_commits.run(REPO, 12)
    assert "octocat" in message_text(env.posted[0])


# ---- skip conditions ----------------------------------------------------

def test_same_sha_is_skipped(env):
    env.state = {**STATE, "last_sha": NEW}
    assert pr_commits.run(REPO, 12) == 0
    assert env.posted == [] and env.state_writes == []
    assert not any(isinstance(c, tuple) for c in env.calls)  # compare never called


@pytest.mark.parametrize("state", [
    {},
    {"channel": "C123", "last_sha": OLD},         # no thread_ts
    {"thread_ts": "1.5", "last_sha": OLD},        # no channel
    {"channel": "C123", "thread_ts": "1.5"},      # no last_sha
])
def test_missing_state_logs_and_exits(env, state, capsys):
    env.state = state
    assert pr_commits.run(REPO, 12) == 0
    assert env.posted == [] and env.state_writes == []
    assert "no Slack thread state" in capsys.readouterr().out


def test_draft_pr_is_skipped(env):
    env.pr = make_pr(draft=True)
    assert pr_commits.run(REPO, 12) == 0
    assert env.calls == ["get_pr"]
    assert env.posted == []


# ---- force push ---------------------------------------------------------

@pytest.mark.parametrize("status", [404, 422])
def test_force_push_with_missing_last_sha_lists_current_commits(env, status):
    env.compare_result = GitHubError("compare failed", status_code=status)
    pr_commits.run(REPO, 12)

    (posted,) = env.posted
    text = message_text(posted)
    assert "히스토리가 다시 쓰였습니다" in text
    assert "최근 커밋 10개" in text
    assert "commit 111" in text and "commit 102" in text  # the latest 10 of 12
    assert "commit 101" not in text
    assert posted["thread_ts"] == "1700.0001"
    assert env.state_writes == [{"last_sha": NEW}]


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_rewritten_history_detected_from_compare_status(env, status):
    env.compare_result = {"status": status, "commits": [make_commit(1)]}
    pr_commits.run(REPO, 12)
    text = message_text(env.posted[0])
    assert "히스토리가 다시 쓰였습니다" in text
    assert "commit 111" in text  # PR commit list, not the compare list
    assert env.state_writes == [{"last_sha": NEW}]


def test_normal_message_has_no_rewrite_notice(env):
    pr_commits.run(REPO, 12)
    assert "히스토리" not in message_text(env.posted[0])


def test_transient_compare_failure_keeps_last_sha_for_next_run(env):
    env.compare_result = GitHubError("HTTP 500", status_code=500)
    with pytest.raises(GitHubError):
        pr_commits.run(REPO, 12)
    assert env.posted == [] and env.state_writes == []


# ---- failure ordering, dry-run, no LLM ----------------------------------

def test_last_sha_is_not_advanced_when_slack_fails(env, monkeypatch):
    def fail(*args, **kwargs):
        raise slack.SlackError("Slack API error: channel_not_found", error="channel_not_found")

    monkeypatch.setattr(slack, "post_message", fail)
    with pytest.raises(slack.SlackError):
        pr_commits.run(REPO, 12)
    assert env.state_writes == []  # next run will send these commits again


def test_state_save_failure_is_reported_and_raised(env, monkeypatch, capsys):
    def fail(repo, pr, **kv):
        raise GitHubError("PATCH HTTP 500", status_code=500)

    monkeypatch.setattr(github, "set_state", fail)
    with pytest.raises(GitHubError):
        pr_commits.run(REPO, 12)
    assert "ts=1700.0002" in capsys.readouterr().err


def test_dry_run_posts_nothing_and_saves_nothing(env, capsys):
    pr_commits.run(REPO, 12, dry_run=True)
    (posted,) = env.posted
    assert posted["dry_run"] is True
    assert env.state_writes == []
    assert "would save PR state: last_sha=" in capsys.readouterr().out


def test_module_does_not_use_llm():
    assert not hasattr(pr_commits, "llm")


# ---- CLI end to end (real clients, faked HTTP) --------------------------

def test_cli_end_to_end(http, capsys):
    state_body = github.build_state_body(STATE)
    posted = {}

    def handler(call):
        url, method = call["url"], call["method"]
        if method == "GET" and url.endswith("/pulls/12"):
            return FakeResponse(200, make_pr())
        if method == "GET" and url.endswith("/issues/12/comments"):
            return FakeResponse(200, [{"id": 77, "body": state_body, "user": {"login": "github-actions[bot]"}}])
        if method == "GET" and "/compare/" in url:
            assert url.endswith("/compare/{}...{}".format(OLD, NEW))
            return FakeResponse(200, {"status": "ahead", "commits": [make_commit(1)], "files": []})
        if method == "POST" and "slack.com" in url:
            posted["slack"] = call["json"]
            return FakeResponse(200, {"ok": True, "ts": "1700.0002"})
        if method == "PATCH" and url.endswith("/issues/comments/77"):
            posted["patch"] = call["json"]["body"]
            return FakeResponse(200, {"id": 77})
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler
    assert pr_commits.main(["--repo", REPO, "--pr", "12"]) == 0

    assert posted["slack"]["thread_ts"] == "1700.0001"
    assert posted["slack"]["channel"] == "C123"
    assert github.parse_state_body(posted["patch"]) == {**STATE, "last_sha": NEW}
    out, err = capsys.readouterr()
    assert_no_secrets(out, err)


def test_cli_reports_errors_without_traceback(monkeypatch, env, capsys):
    def boom(repo, pr):
        raise GitHubError("GET /repos/x -> HTTP 404: Not Found", status_code=404)

    monkeypatch.setattr(github, "get_pr", boom)
    assert pr_commits.main(["--repo", REPO, "--pr", "12"]) == 1
    assert "404" in capsys.readouterr().err


# ---- workflow -----------------------------------------------------------

def test_commits_job_condition_and_thin_steps():
    wf = load_workflow()
    job = wf["jobs"]["commits"]
    condition = " ".join(job["if"].split())
    assert "github.event.action == 'synchronize'" in condition
    assert "!github.event.pull_request.draft" in condition
    assert any("python -m tools.pr_commits" in s.get("run", "") for s in job["steps"])
    env = next(s["env"] for s in job["steps"] if "env" in s)
    assert set(env) == {"REPO", "PR_NUMBER", "GITHUB_TOKEN", "SLACK_BOT_TOKEN"}  # no LLM secrets
    assert set(wf["jobs"]) >= {"summary", "commits"}  # added next to summary, not replacing it
