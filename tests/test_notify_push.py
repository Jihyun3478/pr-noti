import json
from pathlib import Path

import pytest
import yaml

from tests.conftest import FakeResponse, assert_no_secrets
from tools import notify_push as np
from tools.common import github, llm, slack
from tools.common.github import GitHubError

REPO = "me/sandbox"
BEFORE, AFTER = "a" * 40, "b" * 40
ZERO = "0" * 40
REF = "refs/heads/main"


def commit(n, message=None, author="Kim"):
    sha = "{:07d}".format(n) + "f" * 33
    return {"sha": sha, "html_url": "https://github.com/me/sandbox/commit/" + sha,
            "commit": {"message": message or "commit {}\n\nlong body".format(n), "author": {"name": author}},
            "author": {"login": author.lower()}}


class Env:
    def __init__(self):
        self.compare_result = {"status": "ahead", "commits": [commit(1), commit(2)],
                               "files": [{"filename": "a"}, {"filename": "b"}, {"filename": "c"}]}
        self.recent = [commit(n) for n in range(20, 8, -1)]   # newest first, 12 of them
        self.posted = []
        self.calls = []


@pytest.fixture
def env(monkeypatch):
    e = Env()

    def compare(repo, base, head):
        e.calls.append(("compare", base, head))
        if isinstance(e.compare_result, Exception):
            raise e.compare_result
        return e.compare_result

    def list_recent_commits(repo, sha, limit=10):
        e.calls.append(("recent", sha, limit))
        return e.recent[:limit]

    def post_message(channel, text, blocks=None, thread_ts=None, dry_run=False):
        e.posted.append({"channel": channel, "text": text, "blocks": blocks,
                         "thread_ts": thread_ts, "dry_run": dry_run})
        return "1700.0001"

    monkeypatch.setattr(github, "compare", compare)
    monkeypatch.setattr(github, "list_recent_commits", list_recent_commits)
    monkeypatch.setattr(slack, "post_message", post_message)
    return e


def run(before=BEFORE, after=AFTER, ref=REF, pusher="kim", **kwargs):
    return np.run(REPO, ref, before, after, pusher, channel="C1", **kwargs)


def text(posted):
    return json.dumps(posted["blocks"], ensure_ascii=False) + posted["text"]


# ----- normal path --------------------------------------------------------

def test_posts_branch_pusher_commits_file_count_and_compare_link(env):
    assert run() == 0
    posted = env.posted[0]
    out = text(posted)
    assert posted["channel"] == "C1" and posted["thread_ts"] is None and posted["dry_run"] is False
    assert "*main*" in out and "푸셔 kim" in out and "커밋 2개" in out
    assert "commit 1" in out and "commit 2" in out and "long body" not in out
    assert "`0000001`" in out and "— Kim" in out
    assert "변경 파일 3개" in out
    assert "https://github.com/me/sandbox/compare/{}...{}".format(BEFORE, AFTER) in out
    assert env.calls == [("compare", BEFORE, AFTER)]


def test_commit_list_keeps_the_order_of_the_comparison(env):
    run()
    out = text(env.posted[0])
    assert out.index("commit 1") < out.index("commit 2")


def test_no_pr_state_or_llm_is_involved(env, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(llm, "call_json", forbidden)
    monkeypatch.setattr(github, "get_state", forbidden)
    monkeypatch.setattr(github, "set_state", forbidden)
    run()
    assert len(env.posted) == 1


# ---- more than 20 commits ------------------------------------------------

def many(n):
    return [commit(i) for i in range(1, n + 1)]


def test_exactly_twenty_commits_are_all_listed(env):
    env.compare_result["commits"] = many(20)
    run()
    out = text(env.posted[0])
    assert "commit 20" in out and "외" not in out and "커밋 20개" in out


def test_more_than_twenty_commits_fold_to_ten_plus_remainder(env):
    env.compare_result["commits"] = many(27)
    run()
    out = text(env.posted[0])
    assert "commit 10" in out and "commit 11" not in out
    assert "외 17개" in out and "커밋 27개" in out


# ---- new branch ----------------------------------------------------------

def test_new_branch_shows_at_most_ten_recent_commits_oldest_first_without_compare(env):
    run(before=ZERO)
    out = text(env.posted[0])
    assert env.calls == [("recent", AFTER, 10)]               # compare is never attempted
    assert out.count("`00000") == 10 and "커밋 10개" in out
    assert out.index("commit 11") < out.index("commit 20")
    assert "새 브랜치" in out and "compare/" not in out
    assert "변경 파일 수는 표시하지 않습니다" in out and "tree/" + AFTER[:12] in out


def test_new_branch_with_fewer_commits_lists_them_all(env):
    env.recent = [commit(2), commit(1)]
    run(before=ZERO)
    assert "커밋 2개" in text(env.posted[0])


# ---- unusual pushes ------------------------------------------------------

def test_force_push_whose_old_sha_is_gone_falls_back_to_recent_commits(env):
    env.compare_result = GitHubError("GET compare -> HTTP 404", status_code=404)
    run()
    out = text(env.posted[0])
    assert "히스토리가 다시 쓰였습니다" in out and "커밋 10개" in out and "compare/" not in out


def test_diverged_comparison_is_shown_with_a_force_push_warning(env):
    env.compare_result["status"] = "diverged"
    run()
    out = text(env.posted[0])
    assert "force push" in out and "commit 1" in out and "변경 파일 3개" in out


def test_branch_reset_backwards_falls_back_to_recent_commits(env):
    env.compare_result = {"status": "behind", "commits": [], "files": []}
    run()
    assert "히스토리가 다시 쓰였습니다" in text(env.posted[0])


def test_300_or_more_files_are_shown_as_a_lower_bound(env):
    env.compare_result["files"] = [{"filename": str(i)} for i in range(300)]
    run()
    assert "변경 파일 300개 이상" in text(env.posted[0])


@pytest.mark.parametrize("kwargs", [
    {"ref": "refs/tags/v1"}, {"after": ZERO}, {"before": AFTER, "after": AFTER}])
def test_pushes_that_are_not_new_commits_on_a_branch_are_skipped(env, kwargs, capsys):
    assert run(**kwargs) == 0
    assert env.posted == [] and env.calls == []
    assert "nothing to do" in capsys.readouterr().out


def test_empty_comparison_on_an_ahead_status_posts_nothing_after_fallback_also_empty(env):
    env.compare_result = {"status": "ahead", "commits": [], "files": []}
    env.recent = []
    run()
    assert env.posted == []


def test_other_github_errors_abort_without_posting(env):
    env.compare_result = GitHubError("boom", status_code=500)
    with pytest.raises(GitHubError):
        run()
    assert env.posted == []


def test_plain_branch_names_work_too(env):
    run(ref="release/1.0")
    assert "*release/1.0*" in text(env.posted[0])


def test_slack_markup_in_user_controlled_fields_is_escaped(env):
    env.compare_result["commits"] = [commit(1, message="<!channel> & <script>")]
    run(pusher="<!here>")
    posted = env.posted[0]
    assert "<!channel>" not in text(posted) and "<!here>" not in text(posted)
    assert "&lt;!channel&gt;" in text(posted) and "&lt;!here&gt;" in text(posted)


def test_dry_run_flag_is_forwarded_to_slack(env):
    run(dry_run=True)
    assert env.posted[0]["dry_run"] is True


# ---- CLI end to end (real clients, faked HTTP) ---------------------------

def e2e(http, record, allow_post=True):
    def handler(call):
        url, method = call["url"], call["method"]
        if "slack.com" in url:
            assert allow_post, "dry-run must not post"
            record["slack"] = call["json"]
            return FakeResponse(200, {"ok": True, "ts": "1.1"})
        assert method == "GET", "unexpected write {} {}".format(method, url)
        if "/compare/" in url:
            assert url.endswith("/compare/{}...{}".format(BEFORE, AFTER))
            return FakeResponse(200, {"status": "ahead", "commits": [commit(1)], "files": [{"filename": "x"}]})
        if url.endswith("/commits"):
            record["recent_params"] = call["params"]
            return FakeResponse(200, [commit(3), commit(2), commit(1)])
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler


ARGV = ["--repo", REPO, "--ref", REF, "--before", BEFORE, "--after", AFTER, "--pusher", "kim"]


def test_cli_posts_to_the_channel(http, monkeypatch, capsys):
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C9")
    record = {}
    e2e(http, record)
    assert np.main(ARGV) == 0
    assert record["slack"]["channel"] == "C9" and "thread_ts" not in record["slack"]
    out, err = capsys.readouterr()
    assert_no_secrets(out, err)


def test_cli_dry_run_prints_the_payload_and_posts_nothing(http, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    record = {}
    e2e(http, record, allow_post=False)
    assert np.main(ARGV + ["--dry-run"]) == 0
    assert "slack" not in record and all(c["method"] == "GET" for c in http.calls)
    out, err = capsys.readouterr()
    assert "[dry-run] chat.postMessage" in out and "*main*" in out and "변경 파일 1개" in out
    assert_no_secrets(out, err)


def test_cli_new_branch_dry_run_asks_for_recent_commits_only(http, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    record = {}
    e2e(http, record, allow_post=False)
    argv = ["--repo", REPO, "--ref", REF, "--before", ZERO, "--after", AFTER, "--dry-run"]
    assert np.main(argv) == 0
    assert record["recent_params"] == {"sha": AFTER, "per_page": 10}
    assert not any("/compare/" in c["url"] for c in http.calls)
    assert "푸셔 unknown" in capsys.readouterr().out


def test_cli_requires_a_channel_unless_dry_run(http, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    assert np.main(ARGV) == 1
    assert "SLACK_CHANNEL_ID" in capsys.readouterr().err and http.calls == []


def test_cli_reports_errors_without_traceback(http, monkeypatch, capsys):
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C9")
    http.handler = lambda call: FakeResponse(500, {"message": "down"})
    assert np.main(ARGV) == 1
    err = capsys.readouterr().err
    assert "500" in err and "Traceback" not in err


def test_recent_commits_helper_sends_sha_and_limit(http):
    http.queue(FakeResponse(200, [{"sha": "x"}]))
    assert github.list_recent_commits(REPO, AFTER, 7) == [{"sha": "x"}]
    assert http.calls[0]["params"] == {"sha": AFTER, "per_page": 7}


# ---- workflow -------------------------------------------------------------

def test_push_workflow_is_a_separate_file_limited_to_one_branch():
    root = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    wf = yaml.safe_load((root / "notify-push.yml").read_text())
    push = (wf.get("on") or wf.get(True))["push"]
    assert push == {"branches": ["**"]}              # no hard-coded branch; the job's `if` decides
    assert "pull_request" not in (wf.get("on") or wf.get(True))
    assert wf["permissions"] == {"contents": "read"}
    step = next(s for s in wf["jobs"]["notify"]["steps"] if "tools.notify_push" in s.get("run", ""))
    assert "LLM_API_KEY" not in step["env"]
    assert "${{" not in step["run"]                       # event values arrive through env, quoted
    assert {"REPO", "REF", "BEFORE", "AFTER", "PUSHER", "SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID"} <= set(step["env"])
    assert "notify" not in (root / "pr-noti.yml").read_text().lower().replace("pr-noti", "")
