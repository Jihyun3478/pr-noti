import json

import pytest
import requests

from tests.conftest import GITHUB_SECRET, FakeResponse, assert_no_secrets
from tools.common import github
from tools.common.github import GitHubError

REPO = "me/sandbox"


def ok(data, **kwargs):
    return FakeResponse(200, data, **kwargs)


# ---- HTTP layer ---------------------------------------------------------

def test_get_pr_sends_auth_and_returns_json(http):
    http.queue(ok({"number": 7}))
    assert github.get_pr(REPO, 7) == {"number": 7}
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.github.com/repos/me/sandbox/pulls/7"
    assert call["headers"]["Authorization"] == "Bearer " + GITHUB_SECRET


def test_missing_token_raises(http, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(GitHubError, match="GITHUB_TOKEN"):
        github.get_pr(REPO, 1)


def test_pagination_follows_link_header(http):
    next1 = "https://api.github.com/repositories/1/pulls/7/files?per_page=100&page=2"
    next2 = "https://api.github.com/repositories/1/pulls/7/files?per_page=100&page=3"
    http.queue(
        ok([{"filename": "a", "patch": "p1"}], links={"next": {"url": next1}}),
        ok([{"filename": "b"}], links={"next": {"url": next2}}),
        ok([{"filename": "c"}]),
    )
    files = github.list_pr_files(REPO, 7)
    assert [f["filename"] for f in files] == ["a", "b", "c"]
    assert files[0]["patch"] == "p1"
    assert [c["url"] for c in http.calls][1:] == [next1, next2]
    assert http.calls[0]["params"] == {"per_page": 100}
    assert http.calls[1]["params"] is None


def test_refuses_to_follow_link_to_other_host(http):
    http.queue(ok([{"id": 1}], links={"next": {"url": "https://evil.example.com/x"}}))
    with pytest.raises(GitHubError, match="non-GitHub"):
        github.list_commits(REPO, 1)
    assert len(http.calls) == 1  # the token was never sent to the other host


def test_retries_5xx_then_succeeds(http, sleeps):
    http.queue(FakeResponse(502, {"message": "bad gateway"}), ok({"number": 1}))
    assert github.get_pr(REPO, 1) == {"number": 1}
    assert len(http.calls) == 2
    assert len(sleeps) == 1


def test_gives_up_after_two_retries(http, sleeps):
    http.queue(*[FakeResponse(500, {"message": "boom"}) for _ in range(3)])
    with pytest.raises(GitHubError) as exc_info:
        github.get_pr(REPO, 1)
    assert exc_info.value.status_code == 500
    assert len(http.calls) == 3  # 1 attempt + 2 retries
    assert len(sleeps) == 2


def test_rate_limit_waits_retry_after(http, sleeps):
    limited = FakeResponse(
        403, {"message": "rate limit"},
        headers={"X-RateLimit-Remaining": "0", "Retry-After": "7"},
    )
    http.queue(limited, ok({"number": 1}))
    assert github.get_pr(REPO, 1) == {"number": 1}
    assert sleeps == [7.0]


def test_rate_limit_waits_until_reset_header(http, sleeps, monkeypatch):
    monkeypatch.setattr("time.time", lambda: 1_000.0)
    limited = FakeResponse(
        403, {"message": "rate limit"},
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1012"},
    )
    http.queue(limited, ok({}))
    github.get_pr(REPO, 1)
    assert sleeps == [12.0]


def test_plain_403_is_not_retried(http):
    http.queue(FakeResponse(403, {"message": "forbidden"}))
    with pytest.raises(GitHubError) as exc_info:
        github.get_pr(REPO, 1)
    assert exc_info.value.status_code == 403
    assert len(http.calls) == 1


def test_client_error_keeps_body_for_callers(http):
    body = {"message": "Unprocessable", "errors": [{"field": "comments[0].line"}]}
    http.queue(FakeResponse(422, body))
    with pytest.raises(GitHubError) as exc_info:
        github.request("POST", "/repos/me/sandbox/pulls/1/reviews", json_body={})
    assert exc_info.value.status_code == 422
    assert exc_info.value.body == body


def test_network_error_is_retried_then_raised(http, sleeps):
    http.queue(*[requests.ConnectionError("boom") for _ in range(3)])
    with pytest.raises(GitHubError, match="ConnectionError"):
        github.get_pr(REPO, 1)
    assert len(http.calls) == 3


def test_compare_merges_pages(http):
    next_url = "https://api.github.com/repositories/1/compare/a...b?per_page=100&page=2"
    http.queue(
        ok({"status": "ahead", "commits": [{"sha": "1"}], "files": [{"filename": "x"}]},
           links={"next": {"url": next_url}}),
        ok({"commits": [{"sha": "2"}], "files": [{"filename": "y"}]}),
    )
    result = github.compare(REPO, "a", "b")
    assert http.calls[0]["url"].endswith("/compare/a...b")
    assert result["status"] == "ahead"
    assert [c["sha"] for c in result["commits"]] == ["1", "2"]
    assert [f["filename"] for f in result["files"]] == ["x", "y"]


def test_graphql_returns_data_and_raises_on_errors(http):
    http.queue(ok({"data": {"viewer": {"login": "me"}}}))
    assert github.graphql("query { viewer { login } }", {"a": 1}) == {"viewer": {"login": "me"}}
    assert http.calls[0]["json"] == {"query": "query { viewer { login } }", "variables": {"a": 1}}

    http.queue(ok({"errors": [{"message": "Field 'x' doesn't exist"}]}))
    with pytest.raises(GitHubError, match="Field 'x'"):
        github.graphql("query { x }")


@pytest.mark.parametrize("query", [
    "mutation { addComment(input: {}) { clientMutationId } }",
    "  \n mutation Resolve($id: ID!) { resolveReviewThread(input: {threadId: $id}) { clientMutationId } }",
])
def test_graphql_refuses_mutations(http, query):
    with pytest.raises(GitHubError, match="mutation"):
        github.graphql(query)
    assert http.calls == []


# ---- PR state -----------------------------------------------------------

BOT = "github-actions[bot]"


def state_comment(comment_id, state, header=github.STATE_HEADER, author=BOT):
    body = "{}\n<!-- gh-noti:state {} -->".format(header, json.dumps(state))
    return {"id": comment_id, "body": body, "user": {"login": author}}


def comments_api(http, comments):
    """Serve `comments` for list calls and record POST/PATCH writes."""
    def handler(call):
        if call["method"] == "GET":
            return ok(comments)
        return FakeResponse(201, {"id": 999})
    http.handler = handler


def writes(http):
    return [c for c in http.calls if c["method"] != "GET"]


def test_get_state_returns_empty_when_no_comment(http):
    comments_api(http, [{"id": 1, "body": "LGTM"}])
    assert github.get_state(REPO, 7) == {}


def test_get_state_reads_marked_comment_and_ignores_others(http):
    comments_api(http, [
        {"id": 1, "body": "looks good"},
        state_comment(2, {"channel": "C1", "thread_ts": "1.5"}),
    ])
    assert github.get_state(REPO, 7) == {"channel": "C1", "thread_ts": "1.5"}


def test_set_state_creates_comment_with_expected_format(http):
    comments_api(http, [])
    merged = github.set_state(REPO, 7, channel="C1", thread_ts="1.5", last_sha="abc")
    assert merged == {"channel": "C1", "thread_ts": "1.5", "last_sha": "abc"}

    (write,) = writes(http)
    assert write["method"] == "POST"
    assert write["url"].endswith("/repos/me/sandbox/issues/7/comments")
    first_line, second_line = write["json"]["body"].split("\n")
    assert first_line == "🔗 Slack 스레드 연결됨"
    assert second_line.startswith("<!-- gh-noti:state {") and second_line.endswith("} -->")
    assert github.parse_state_body(write["json"]["body"]) == merged


def test_set_state_patches_existing_and_merges(http):
    existing = {"channel": "C1", "thread_ts": "1.5", "last_sha": "old"}
    comments_api(http, [state_comment(42, existing)])
    merged = github.set_state(REPO, 7, last_sha="new", summarized_sha="s1")
    assert merged == {"channel": "C1", "thread_ts": "1.5", "last_sha": "new", "summarized_sha": "s1"}

    (write,) = writes(http)
    assert write["method"] == "PATCH"
    assert write["url"].endswith("/repos/me/sandbox/issues/comments/42")
    assert github.parse_state_body(write["json"]["body"]) == merged


def test_set_state_only_overwrites_given_keys(http):
    comments_api(http, [state_comment(42, {"channel": "C1", "last_sha": "a", "summarized_sha": "b"})])
    merged = github.set_state(REPO, 7, last_sha="c")
    assert merged == {"channel": "C1", "last_sha": "c", "summarized_sha": "b"}


def test_set_state_rejects_unknown_keys(http):
    comments_api(http, [])
    with pytest.raises(ValueError, match="unknown state keys"):
        github.set_state(REPO, 7, last_shaa="x")
    assert http.calls == []


def test_state_roundtrips_values_that_would_close_the_comment():
    state = {"channel": "C1", "thread_ts": "x --> <b>y</b>"}
    body = github.build_state_body(state)
    assert body.count("-->") == 1  # only the real terminator
    assert github.parse_state_body(body) == state


def test_corrupt_state_comment_is_overwritten_not_duplicated(http):
    comments_api(http, [{"id": 5, "body": "x\n<!-- gh-noti:state {not json} -->", "user": {"login": BOT}}])
    assert github.get_state(REPO, 7) == {}
    github.set_state(REPO, 7, channel="C1")
    (write,) = writes(http)
    assert write["method"] == "PATCH"


def test_oldest_state_comment_wins(http):
    comments_api(http, [
        state_comment(1, {"channel": "first"}),
        state_comment(2, {"channel": "second"}),
    ])
    assert github.get_state(REPO, 7) == {"channel": "first"}


# ---- state author check (forged comments) -------------------------------

FORGED = {"channel": "CEVIL", "thread_ts": "6.6", "last_sha": "f" * 40}


def test_forged_state_comment_is_ignored(http, capsys):
    comments_api(http, [state_comment(1, FORGED, author="mallory")])
    assert github.get_state(REPO, 7) == {}
    assert "untrusted author" in capsys.readouterr().err


def test_forged_comment_posted_before_the_real_one_does_not_win(http):
    comments_api(http, [
        state_comment(1, FORGED, author="mallory"),
        state_comment(2, {"channel": "C1", "thread_ts": "1.5"}),
    ])
    assert github.get_state(REPO, 7) == {"channel": "C1", "thread_ts": "1.5"}


def test_set_state_ignores_forged_comment_and_creates_its_own(http):
    comments_api(http, [state_comment(1, FORGED, author="mallory")])
    merged = github.set_state(REPO, 7, channel="C1")
    assert merged == {"channel": "C1"}  # nothing leaked in from the forged state
    (write,) = writes(http)
    assert write["method"] == "POST"  # the forged comment is neither read nor edited


def test_set_state_patches_the_trusted_comment_not_the_forged_one(http):
    comments_api(http, [
        state_comment(1, FORGED, author="mallory"),
        state_comment(2, {"channel": "C1"}),
    ])
    github.set_state(REPO, 7, last_sha="new")
    (write,) = writes(http)
    assert write["method"] == "PATCH" and write["url"].endswith("/issues/comments/2")


def test_comment_without_an_author_is_ignored(http):
    comments_api(http, [{"id": 1, "body": github.build_state_body(FORGED)}])
    assert github.get_state(REPO, 7) == {}


def test_author_match_is_case_insensitive(http):
    comments_api(http, [state_comment(1, {"channel": "C1"}, author="GitHub-Actions[bot]")])
    assert github.get_state(REPO, 7) == {"channel": "C1"}


def test_trusted_author_can_be_overridden_for_local_testing(http, monkeypatch):
    monkeypatch.setenv("PR_NOTI_STATE_AUTHOR", "jihyun")
    comments_api(http, [
        state_comment(1, FORGED, author=BOT),  # no longer trusted
        state_comment(2, {"channel": "mine"}, author="jihyun"),
    ])
    assert github.get_state(REPO, 7) == {"channel": "mine"}


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_override_falls_back_to_the_default_author(http, monkeypatch, value):
    monkeypatch.setenv("PR_NOTI_STATE_AUTHOR", value)
    comments_api(http, [state_comment(1, {"channel": "C1"}, author=BOT)])
    assert github.get_state(REPO, 7) == {"channel": "C1"}


# ---- secrets ------------------------------------------------------------

def test_token_never_appears_in_errors_or_logs(http, capsys, caplog):
    http.queue(*[FakeResponse(500, {"message": "server exploded"}) for _ in range(3)])
    with pytest.raises(GitHubError) as exc_info:
        github.get_pr(REPO, 1)
    http.queue(FakeResponse(404, {"message": "Not Found"}))
    with pytest.raises(GitHubError) as exc_info_404:
        github.list_commits(REPO, 1)
    http.queue(requests.ConnectionError("conn"))
    http.queue(requests.ConnectionError("conn"))
    http.queue(requests.ConnectionError("conn"))
    with pytest.raises(GitHubError) as exc_info_net:
        github.get_pr(REPO, 1)

    out, err = capsys.readouterr()
    assert_no_secrets(
        out, err, caplog.text,
        str(exc_info.value), repr(exc_info.value),
        str(exc_info_404.value), str(exc_info_net.value),
    )


# ---- review endpoints (used by tools.ai_review) -------------------------

def test_list_review_comments_and_reviews_use_the_pulls_endpoints(http):
    http.queue(FakeResponse(200, [{"id": 1}]), FakeResponse(200, [{"id": 2}]))
    assert github.list_review_comments("me/sandbox", 12) == [{"id": 1}]
    assert github.list_reviews("me/sandbox", 12) == [{"id": 2}]
    assert [c["url"] for c in http.calls] == [
        "https://api.github.com/repos/me/sandbox/pulls/12/comments",
        "https://api.github.com/repos/me/sandbox/pulls/12/reviews"]
    assert all(c["method"] == "GET" for c in http.calls)


def test_trusted_author_defaults_and_follows_the_env_override(monkeypatch):
    monkeypatch.delenv("PR_NOTI_STATE_AUTHOR", raising=False)
    assert github.trusted_author() == "github-actions[bot]"
    monkeypatch.setenv("PR_NOTI_STATE_AUTHOR", " Me ")
    assert github.trusted_author() == "me"
