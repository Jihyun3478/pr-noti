import json

import pytest

from tests.conftest import FakeResponse, assert_no_secrets
from tools.common import github, llm, usage

REPO = "me/sandbox"
HEAD = "a" * 40
BOT = {"login": "github-actions[bot]"}


class Comments:
    """An in-memory PR comment list behind the faked HTTP layer."""

    def __init__(self, http, existing=None, fail_writes=False):
        self.items = list(existing or [])
        self.writes = []
        self.fail_writes = fail_writes
        http.handler = self.handle

    def handle(self, call):
        url, method = call["url"], call["method"]
        if method == "GET" and url.endswith("/issues/5/comments"):
            return FakeResponse(200, self.items)
        if method in ("POST", "PATCH"):
            if self.fail_writes:
                return FakeResponse(403, {"message": "Resource not accessible by integration"})
            self.writes.append((method, url, call["json"]["body"]))
            if method == "POST":
                self.items.append({"id": 100 + len(self.items), "body": call["json"]["body"], "user": BOT})
            else:
                cid = int(url.rsplit("/", 1)[1])
                for item in self.items:
                    if item["id"] == cid:
                        item["body"] = call["json"]["body"]
            return FakeResponse(200, {"id": 1})
        raise AssertionError("unexpected call {} {}".format(method, url))


def stored(comments, tool):
    return github.get_usage(REPO, 5)[tool]


def test_add_usage_creates_then_accumulates_in_one_comment(http):
    comments = Comments(http)
    github.add_usage(REPO, 5, "pr_summary", calls=1, input_tokens=100, output_tokens=20,
                     skips={"draft": 1})
    github.add_usage(REPO, 5, "pr_summary", calls=2, input_tokens=50, output_tokens=5,
                     skips={"draft": 2, "same_head": 1}, head_sha=HEAD)
    assert [w[0] for w in comments.writes] == ["POST", "PATCH"]  # one comment, updated in place
    assert stored(comments, "pr_summary") == {
        "calls": 3, "input_tokens": 150, "output_tokens": 25, "skipped": 4,
        "skip_reasons": {"draft": 3, "same_head": 1}, "head_sha": HEAD}


def test_each_tool_has_its_own_comment(http):
    comments = Comments(http)
    github.add_usage(REPO, 5, "pr_summary", calls=1, input_tokens=1, output_tokens=1)
    github.add_usage(REPO, 5, "ai_review", calls=1, input_tokens=2, output_tokens=2)
    assert [w[0] for w in comments.writes] == ["POST", "POST"]
    usage_by_tool = github.get_usage(REPO, 5)
    assert usage_by_tool["pr_summary"]["input_tokens"] == 1
    assert usage_by_tool["ai_review"]["input_tokens"] == 2


def test_usage_comment_does_not_look_like_pr_state(http):
    comments = Comments(http)
    github.add_usage(REPO, 5, "pr_summary", calls=1)
    assert github.STATE_MARKER not in comments.items[0]["body"]
    assert github.get_state(REPO, 5) == {}


def test_usage_comments_from_other_authors_are_ignored(http):
    forged = {"id": 1, "user": {"login": "mallory"}, "body":
              '<!-- gh-noti:usage:ai_review {"head_sha":"' + HEAD + '","calls":99} -->'}
    Comments(http, [forged])
    assert github.get_usage(REPO, 5) == {}  # a forged marker can neither skip nor inflate


def test_corrupt_or_hostile_stored_values_are_cleaned(http):
    body = ('<!-- gh-noti:usage:ai_review {"calls":"many","input_tokens":-5,"output_tokens":true,'
            '"skipped":2.5,"skip_reasons":{"x":"y"},"head_sha":"not a sha; rm -rf"} -->')
    Comments(http, [{"id": 1, "user": BOT, "body": body}])
    assert github.get_usage(REPO, 5)["ai_review"] == {
        "calls": 0, "input_tokens": 0, "output_tokens": 0, "skipped": 0, "skip_reasons": {"x": 0}}


def test_unparseable_usage_comment_is_ignored(http):
    Comments(http, [{"id": 1, "user": BOT, "body": "<!-- gh-noti:usage:ai_review {broken -->"}])
    assert github.get_usage(REPO, 5) == {}


def test_tool_name_is_validated(http):
    Comments(http)
    with pytest.raises(ValueError):
        github.add_usage(REPO, 5, "../x", calls=1)


# ---- flush -----------------------------------------------------------------

def fake_calls(*pairs):
    for input_tokens, output_tokens in pairs:
        llm._usage.append({"model": "m", "input_tokens": input_tokens,
                           "output_tokens": output_tokens, "max_tokens": 10})


def test_flush_sums_calls_and_skips_of_this_tool_only(http, capsys):
    comments = Comments(http)
    fake_calls((100, 10), (200, 20))
    usage.record_skip("pr_summary", "same_head")
    usage.record_skip("ai_review", "draft")  # another tool's skip is not ours
    assert usage.flush(REPO, 5, "pr_summary") == {"calls": 2, "input_tokens": 300, "output_tokens": 30}
    assert stored(comments, "pr_summary") == {
        "calls": 2, "input_tokens": 300, "output_tokens": 30, "skipped": 1,
        "skip_reasons": {"same_head": 1}}
    err = capsys.readouterr().err
    assert "[usage] pr_summary calls=2 input_tokens=300 output_tokens=30 skipped=1" in err
    assert_no_secrets(err)


def test_flush_resets_so_a_second_flush_records_nothing(http):
    comments = Comments(http)
    fake_calls((1, 1))
    usage.flush(REPO, 5, "pr_summary")
    assert usage.flush(REPO, 5, "pr_summary") is None
    assert len(comments.writes) == 1


def test_flush_without_anything_to_record_makes_no_request(http):
    comments = Comments(http)
    assert usage.flush(REPO, 5, "pr_summary") is None
    assert http.calls == [] and comments.writes == []


def test_flush_dry_run_writes_nothing(http, capsys):
    comments = Comments(http)
    fake_calls((1, 1))
    usage.record_skip("pr_summary", "draft")
    usage.flush(REPO, 5, "pr_summary", dry_run=True)
    assert http.calls == [] and comments.writes == []
    assert "[dry-run] would record usage for pr_summary on PR #5" in capsys.readouterr().out


def test_flush_failure_is_reported_but_never_raised_and_leaks_no_secret(http, capsys):
    Comments(http, fail_writes=True)
    fake_calls((1, 1))
    usage.flush(REPO, 5, "pr_summary")  # must not raise: bookkeeping cannot fail a run
    out, err = capsys.readouterr()
    assert "could not record usage" in err
    assert_no_secrets(out, err)


def test_head_sha_note_is_stored_with_the_usage(http):
    comments = Comments(http)
    usage.note_head(HEAD)
    usage.flush(REPO, 5, "ai_review")
    assert stored(comments, "ai_review")["head_sha"] == HEAD
    assert json.loads(comments.writes[0][2].split("ai_review ", 1)[1].rsplit(" -->", 1)[0])["calls"] == 0
