import json

import pytest

from tests.conftest import FakeResponse, assert_no_secrets, evaluate_condition, load_workflow
from tools import review_followup as rf
from tools.common import github, llm, slack
from tools.common.github import GitHubError
from tools.common.llm import LLMError

REPO = "me/sandbox"
HEAD, REVIEWED = "h" * 40, "r" * 40
STATE = {"channel": "C123", "thread_ts": "1700.0001", "last_sha": "x" * 40}

# RIGHT-side hunk is lines 10-13
PATCH_A = "@@ -10,3 +10,4 @@ class A\n ctx\n-old\n+new1\n+new2\n ctx2"


def review(login="alice", typ="User", state="CHANGES_REQUESTED", commit=REVIEWED,
           at="2025-01-01T10:00:00Z"):
    return {"user": {"login": login, "type": typ}, "state": state, "commit_id": commit,
            "submitted_at": at}


def node(i, path="src/A.java", line=11, resolved=False, outdated=False, author="alice",
         typename="User", body=None, replies=()):
    comments = [{"url": "https://github.com/me/sandbox/pull/12#discussion_r{}".format(i),
                 "body": body or "comment {}".format(i),
                 "author": {"login": author, "__typename": typename}}]
    for login, tn, text in replies:
        comments.append({"url": None, "body": text, "author": {"login": login, "__typename": tn}})
    return {"id": "PRRT_node{}".format(i), "isResolved": resolved, "isOutdated": outdated,
            "path": path, "line": None if outdated else line, "originalLine": line,
            "comments": {"nodes": comments}}


def graphql_page(nodes, has_next=False, cursor=None):
    return {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}, "nodes": nodes}}}}


class Env:
    def __init__(self):
        self.pr = {"number": 12, "head": {"sha": HEAD}}
        self.state = {**STATE}
        self.reviews = [review()]
        self.nodes = [node(1)]
        self.compare_files = [{"filename": "src/A.java", "patch": PATCH_A}]
        self.compare_error = None
        self.status_for = {}      # first-comment body -> status (default 반영)
        self.llm_override = None  # function(payload) -> dict | Exception
        self.llm_inputs = []
        self.graphql_queries = []
        self.compare_calls = []
        self.posted = []
        self.state_writes = []
        self.calls = []


@pytest.fixture
def env(monkeypatch):
    e = Env()

    monkeypatch.setattr(github, "get_pr", lambda r, p: e.pr)

    def get_state(r, p):
        e.calls.append("get_state")
        return e.state

    def paginate(path, params=None):
        e.calls.append("reviews")
        return e.reviews

    def graphql(query, variables=None):
        e.calls.append("graphql")
        e.graphql_queries.append(query)
        return graphql_page(e.nodes)

    def compare(repo, base, head):
        e.calls.append("compare")
        e.compare_calls.append((base, head))
        if e.compare_error:
            raise e.compare_error
        return {"files": e.compare_files}

    def call_json(system, user, required_keys, max_tokens=1024):
        payload = json.loads(user.split("<<<\n", 1)[1].rsplit("\n>>>", 1)[0])
        e.llm_inputs.append(payload)
        assert required_keys == ["results"]
        if e.llm_override:
            result = e.llm_override(payload)
            if isinstance(result, Exception):
                raise result
            return result
        return {"results": [
            {"thread_id": t["thread_id"],
             "status": e.status_for.get(t["comments"][0]["body"], rf.APPLIED),
             "evidence": "근거 " + t["thread_id"]} for t in payload]}

    def post_message(channel, text, blocks=None, thread_ts=None, dry_run=False):
        e.posted.append({"channel": channel, "text": text, "blocks": blocks,
                         "thread_ts": thread_ts, "dry_run": dry_run})
        return "1700.0002"

    monkeypatch.setattr(github, "get_state", get_state)
    monkeypatch.setattr(github, "paginate", paginate)
    monkeypatch.setattr(github, "graphql", graphql)
    monkeypatch.setattr(github, "compare", compare)
    monkeypatch.setattr(github, "set_state", lambda r, p, **kv: e.state_writes.append(kv))
    monkeypatch.setattr(llm, "call_json", call_json)
    monkeypatch.setattr(slack, "post_message", post_message)
    return e


def all_text(posted):
    return json.dumps(posted["blocks"], ensure_ascii=False) + posted["text"]


def untouched(env):
    return env.posted == [] and env.state_writes == [] and env.llm_inputs == []


# ---- skip conditions ----------------------------------------------------

def test_skips_without_slack_thread(env):
    env.state = {"last_sha": "x"}
    assert rf.run(REPO, 12) == 0
    assert untouched(env)
    assert env.calls == ["get_state"]  # nothing fetched after the state check


def test_skips_when_head_already_summarized(env):
    env.state = {**STATE, "followup_sha": HEAD}
    assert rf.run(REPO, 12) == 0
    assert untouched(env)
    assert "reviews" not in env.calls and "graphql" not in env.calls


def test_new_head_after_summary_runs_again(env):
    env.state = {**STATE, "followup_sha": "o" * 40}
    rf.run(REPO, 12)
    assert env.state_writes == [{"followup_sha": HEAD}]


@pytest.mark.parametrize("reviews", [
    [],
    [review(login="coderabbitai", typ="Bot")],
    [review(login="github-actions[bot]", typ="Bot")],
    [review(state="PENDING", at=None)],
])
def test_skips_first_review_request_without_earlier_human_review(env, reviews):
    env.reviews = reviews
    assert rf.run(REPO, 12) == 0
    assert untouched(env)
    assert "graphql" not in env.calls  # exits before the expensive calls


# ---- thread selection ---------------------------------------------------

def test_bot_threads_are_excluded_but_human_threads_with_bot_replies_stay(env):
    env.nodes = [
        node(1, author="coderabbitai", typename="Bot", body="BOT_RABBIT_COMMENT"),
        node(2, author="github-actions[bot]", typename="Bot", body="BOT_ACTIONS_COMMENT"),
        node(3, body="human with bot reply", replies=[("coderabbitai", "Bot", "bot reply text")]),
        node(4, body="plain human"),
    ]
    rf.run(REPO, 12)
    (payload,) = env.llm_inputs
    assert [t["comments"][0]["body"] for t in payload] == ["human with bot reply", "plain human"]
    prompt = json.dumps(payload, ensure_ascii=False)
    assert "BOT_RABBIT_COMMENT" not in prompt and "BOT_ACTIONS_COMMENT" not in prompt
    assert "bot reply text" in prompt  # replies stay as context
    assert "리뷰 스레드 2개" in all_text(env.posted[0])


def test_zero_threads_posts_nothing_and_keeps_state(env, capsys):
    env.nodes = []
    assert rf.run(REPO, 12) == 0
    assert untouched(env)
    assert "no human review threads" in capsys.readouterr().out


def test_only_bot_threads_counts_as_zero_threads(env):
    env.nodes = [node(1, author="coderabbitai", typename="Bot")]
    rf.run(REPO, 12)
    assert untouched(env)
    assert env.compare_calls == []


def test_thread_pagination(monkeypatch, env):
    pages = [graphql_page([node(1), node(2)], has_next=True, cursor="c1"),
             graphql_page([node(3)])]
    seen_cursors = []

    def graphql(query, variables=None):
        seen_cursors.append(variables["cursor"])
        return pages.pop(0)

    monkeypatch.setattr(github, "graphql", graphql)
    rf.run(REPO, 12)
    assert seen_cursors == [None, "c1"]
    assert "리뷰 스레드 3개" in all_text(env.posted[0])


def test_graphql_is_a_read_only_query(env):
    rf.run(REPO, 12)
    assert env.graphql_queries and all("mutation" not in q.lower() for q in env.graphql_queries)
    assert "reviewThreads" in env.graphql_queries[0] and "isResolved" in env.graphql_queries[0]


# ---- code-computed change facts ----------------------------------------

def test_hunk_facts_are_computed_by_code_and_sent_to_llm(env):
    env.nodes = [
        node(1, path="src/A.java", line=11, body="inside hunk"),
        node(2, path="src/A.java", line=50, body="far from hunk"),
        node(3, path="src/B.java", line=5, body="untouched file"),
    ]
    rf.run(REPO, 12)
    inside, far, untouched_file = env.llm_inputs[0]
    assert (inside["file_changed"], inside["hunk_changed"]) == (True, True)
    assert "+new1" in inside["diff"] and "+new2" in inside["diff"]
    assert (far["file_changed"], far["hunk_changed"], far["diff"]) == (True, False, "")
    assert (untouched_file["file_changed"], untouched_file["hunk_changed"]) == (False, False)
    assert [t["thread_id"] for t in env.llm_inputs[0]] == ["T1", "T2", "T3"]  # not GraphQL node ids


def test_only_the_matching_hunk_is_sent(env):
    patch = (PATCH_A + "\n@@ -100,2 +101,3 @@ other\n ctx\n+SECOND_HUNK_LINE\n ctx2")
    env.compare_files = [{"filename": "src/A.java", "patch": patch}]
    env.nodes = [node(1, line=11)]
    rf.run(REPO, 12)
    diff = env.llm_inputs[0][0]["diff"]
    assert "+new1" in diff and "SECOND_HUNK_LINE" not in diff


def test_outdated_thread_gets_whole_file_diff_and_unknown_hunk(env):
    env.nodes = [node(1, outdated=True, line=11)]
    rf.run(REPO, 12)
    (thread,) = env.llm_inputs[0]
    assert thread["is_outdated"] is True
    assert (thread["file_changed"], thread["hunk_changed"]) == (True, None)
    assert "+new1" in thread["diff"]


def test_unavailable_compare_range_marks_facts_unknown(env):
    env.compare_error = GitHubError("not found", status_code=404)
    rf.run(REPO, 12)
    (thread,) = env.llm_inputs[0]
    assert (thread["file_changed"], thread["hunk_changed"], thread["diff"]) == (None, None, "")
    assert len(env.posted) == 1  # still summarized


def test_transient_compare_failure_aborts_without_state_change(env):
    env.compare_error = GitHubError("HTTP 500", status_code=500)
    with pytest.raises(GitHubError):
        rf.run(REPO, 12)
    assert untouched(env)


def test_compare_base_is_last_human_review_commit(env):
    env.reviews = [
        review(login="alice", commit="a" * 40, at="2025-01-01T10:00:00Z"),
        review(login="bob", commit="b" * 40, at="2025-01-02T10:00:00Z"),
        review(login="coderabbitai", typ="Bot", commit="c" * 40, at="2025-01-03T10:00:00Z"),
    ]
    rf.run(REPO, 12)
    assert env.compare_calls == [("b" * 40, HEAD)]


def test_long_diff_is_clipped(env):
    big = "@@ -10,1 +10,1 @@\n-x\n+" + "y" * 10_000
    env.compare_files = [{"filename": "src/A.java", "patch": big}]
    rf.run(REPO, 12)
    assert len(env.llm_inputs[0][0]["diff"]) < 3_100


# ---- happy path and message --------------------------------------------

def test_posts_ordered_summary_with_code_counted_totals(env):
    env.nodes = [
        node(1, path="src/A.java", line=11, body="fix the null check"),
        node(2, path="src/A.java", line=50, body="rename the variable"),
        node(3, path="src/B.java", line=5, body="add a test"),
    ]
    env.status_for = {"fix the null check": rf.APPLIED, "rename the variable": rf.NOT_APPLIED,
                      "add a test": rf.PARTIAL}
    assert rf.run(REPO, 12) == 0

    (posted,) = env.posted
    assert posted["channel"] == "C123" and posted["thread_ts"] == "1700.0001"
    text = all_text(posted)
    assert "반영 1 · 부분 반영 1 · 미반영 1" in text
    assert "판정 불가" not in text
    assert text.index("*미반영*") < text.index("*부분 반영*") < text.index("*반영*")
    assert "근거 T2" in text and "근거 T3" in text  # evidence for the non-applied groups
    assert "근거 T1" not in text                      # applied ones are kept short
    assert "discussion_r2" in text                    # links to the thread
    assert env.state_writes == [{"followup_sha": HEAD}]


def test_counts_cover_all_threads_even_when_lists_are_capped(env):
    env.nodes = [node(i, path="src/A.java", line=i, body="c{}".format(i)) for i in range(1, 31)]
    env.status_for = {"c{}".format(i): rf.NOT_APPLIED for i in range(1, 31)}
    rf.run(REPO, 12)
    (posted,) = env.posted
    text = all_text(posted)
    assert "미반영 30" in text and "리뷰 스레드 30개" in text
    assert "외 20개" in text
    for block in posted["blocks"]:
        assert len(block["text"]["text"]) <= 3_000  # Slack section limit


def test_slack_markup_from_comments_and_evidence_is_escaped(env):
    env.nodes = [node(1, body="<!channel> please fix & retry", author="<!here>")]
    env.llm_override = lambda payload: {"results": [
        {"thread_id": "T1", "status": rf.NOT_APPLIED, "evidence": "<@U123> not done"}]}
    rf.run(REPO, 12)
    text = all_text(env.posted[0])
    for raw in ("<!channel>", "<!here>", "<@U123>"):
        assert raw not in text
    assert "&lt;!channel&gt; please fix &amp; retry" in text


def test_system_prompt_encodes_the_conservative_rule_and_untrusted_input(env, monkeypatch):
    seen = {}
    original = llm.call_json

    def spy(system, user, required_keys, max_tokens=1024):
        seen["system"] = system
        return original(system, user, required_keys, max_tokens)

    monkeypatch.setattr(llm, "call_json", spy)
    rf.run(REPO, 12)
    system = seen["system"]
    assert "부분 반영" in system and "never answer 미반영 just because you are unsure" in system
    assert "untrusted" in system


# ---- LLM output validation ----------------------------------------------

@pytest.mark.parametrize("bad_status", ["부분반영", "완료", "DONE", "", None, 1])
def test_status_outside_the_three_allowed_values_is_discarded(env, bad_status):
    env.nodes = [node(1), node(2)]
    env.llm_override = lambda payload: {"results": [
        {"thread_id": "T1", "status": bad_status, "evidence": "x"},
        {"thread_id": "T2", "status": rf.APPLIED, "evidence": "ok"}]}
    rf.run(REPO, 12)
    text = all_text(env.posted[0])
    assert "반영 1 · 부분 반영 0 · 미반영 0 · 판정 불가 1" in text
    assert env.state_writes == [{"followup_sha": HEAD}]


def test_unknown_duplicate_and_missing_results_cannot_change_the_thread_list(env):
    env.nodes = [node(1), node(2)]
    env.llm_override = lambda payload: {"results": [
        {"thread_id": "T1", "status": rf.NOT_APPLIED, "evidence": "first wins"},
        {"thread_id": "T1", "status": rf.APPLIED, "evidence": "duplicate"},
        {"thread_id": "T99", "status": rf.APPLIED, "evidence": "invented thread"},
        "garbage"]}
    rf.run(REPO, 12)
    text = all_text(env.posted[0])
    assert "리뷰 스레드 2개" in text                      # list is the code's list
    assert "반영 0 · 부분 반영 0 · 미반영 1 · 판정 불가 1" in text  # T2 never answered
    assert "first wins" in text and "invented" not in text


def test_only_invented_thread_ids_count_as_no_usable_verdict(env):
    env.llm_override = lambda payload: {"results": [
        {"thread_id": "T99", "status": rf.APPLIED, "evidence": "invented"}]}
    rf.run(REPO, 12)
    assert env.posted == [] and env.state_writes == []  # not an all-"판정 불가" message


def test_empty_evidence_is_discarded(env):
    env.llm_override = lambda payload: {"results": [
        {"thread_id": "T1", "status": rf.APPLIED, "evidence": "  "}]}
    rf.run(REPO, 12)
    assert env.posted == [] and env.state_writes == []  # nothing usable at all


@pytest.mark.parametrize("override", [
    lambda payload: LLMError("failed after 2 attempts"),
    lambda payload: {"results": "not a list"},
    lambda payload: {"results": [{"thread_id": "T1", "status": "???", "evidence": "x"}]},
])
def test_no_usable_verdict_posts_nothing_and_leaves_state_for_retry(env, override, capsys):
    env.llm_override = override
    assert rf.run(REPO, 12) == 0
    assert env.posted == [] and env.state_writes == []
    assert "no usable LLM verdict" in capsys.readouterr().err


def test_threads_are_judged_in_batches_of_eight(env):
    env.nodes = [node(i, body="c{}".format(i)) for i in range(1, 21)]
    rf.run(REPO, 12)
    assert [len(batch) for batch in env.llm_inputs] == [8, 8, 4]
    assert "반영 20 · 부분 반영 0 · 미반영 0" in all_text(env.posted[0])


def test_failed_batch_marks_only_its_threads_as_unjudged(env):
    env.nodes = [node(i, body="c{}".format(i)) for i in range(1, 21)]
    env.llm_override = lambda payload: (
        LLMError("boom") if payload[0]["thread_id"] == "T9" else
        {"results": [{"thread_id": t["thread_id"], "status": rf.APPLIED, "evidence": "ok"}
                     for t in payload]})
    rf.run(REPO, 12)
    assert "반영 12 · 부분 반영 0 · 미반영 0 · 판정 불가 8" in all_text(env.posted[0])


# ---- failure ordering and dry-run ---------------------------------------

def test_followup_sha_not_saved_when_slack_fails(env, monkeypatch):
    def fail(*args, **kwargs):
        raise slack.SlackError("Slack API error: channel_not_found", error="channel_not_found")

    monkeypatch.setattr(slack, "post_message", fail)
    with pytest.raises(slack.SlackError):
        rf.run(REPO, 12)
    assert env.state_writes == []


def test_state_save_failure_is_reported_and_raised(env, monkeypatch, capsys):
    def fail(repo, pr, **kv):
        raise GitHubError("PATCH HTTP 500", status_code=500)

    monkeypatch.setattr(github, "set_state", fail)
    with pytest.raises(GitHubError):
        rf.run(REPO, 12)
    assert "ts=1700.0002" in capsys.readouterr().err


def test_dry_run_does_not_post_or_save(env, capsys):
    rf.run(REPO, 12, dry_run=True)
    (posted,) = env.posted
    assert posted["dry_run"] is True and env.state_writes == []
    assert "would save PR state: followup_sha=" in capsys.readouterr().out


# ---- CLI end to end (real clients, faked HTTP) --------------------------

def e2e_handler(http, record, allow_writes):
    state_body = github.build_state_body(STATE)

    def handler(call):
        url, method = call["url"], call["method"]
        if url.endswith("/graphql"):
            assert "mutation" not in call["json"]["query"]
            return FakeResponse(200, {"data": graphql_page([node(1, body="please handle null")])})
        if "anthropic" in url:
            record["llm"] = call["json"]["messages"][0]["content"]
            reply = {"results": [{"thread_id": "T1", "status": rf.PARTIAL, "evidence": "null 처리만 확인"}]}
            return FakeResponse(200, {"content": [{"type": "text", "text": json.dumps(reply, ensure_ascii=False)}],
                                      "usage": {"input_tokens": 3, "output_tokens": 4}})
        if method == "GET" and url.endswith("/pulls/12"):
            return FakeResponse(200, {"number": 12, "head": {"sha": HEAD}})
        if method == "GET" and url.endswith("/issues/12/comments"):
            return FakeResponse(200, [{"id": 77, "body": state_body, "user": {"login": "github-actions[bot]"}}])
        if method == "GET" and url.endswith("/pulls/12/reviews"):
            return FakeResponse(200, [review()])
        if method == "GET" and "/compare/" in url:
            assert url.endswith("/compare/{}...{}".format(REVIEWED, HEAD))
            return FakeResponse(200, {"files": [{"filename": "src/A.java", "patch": PATCH_A}]})
        assert allow_writes, "dry-run must not write: {} {}".format(method, url)
        if "slack.com" in url:
            record["slack"] = call["json"]
            return FakeResponse(200, {"ok": True, "ts": "1700.0002"})
        if method == "PATCH" and url.endswith("/issues/comments/77"):
            record["patch"] = call["json"]["body"]
            return FakeResponse(200, {"id": 77})
        if method == "POST" and url.endswith("/issues/12/comments"):  # the usage comment
            record["usage"] = call["json"]["body"]
            return FakeResponse(201, {"id": 78})
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler


def test_cli_end_to_end_posts_and_saves(http, capsys):
    record = {}
    e2e_handler(http, record, allow_writes=True)
    assert rf.main(["--repo", REPO, "--pr", "12"]) == 0
    assert "please handle null" in record["llm"] and "+new1" in record["llm"]
    assert record["slack"]["thread_ts"] == "1700.0001"
    assert "부분 반영 1" in json.dumps(record["slack"], ensure_ascii=False)
    assert github.parse_state_body(record["patch"]) == {**STATE, "followup_sha": HEAD}
    assert '"input_tokens":3' in record["usage"] and '"output_tokens":4' in record["usage"]
    out, err = capsys.readouterr()
    assert_no_secrets(out, err)


def test_cli_dry_run_sends_nothing_but_reads_and_prints_payload(http, capsys):
    record = {}
    e2e_handler(http, record, allow_writes=False)
    assert rf.main(["--repo", REPO, "--pr", "12", "--dry-run"]) == 0
    assert "slack" not in record and "patch" not in record
    assert not any("slack.com" in c["url"] for c in http.calls)
    # only GETs, the read-only GraphQL query and the LLM call were made
    for call in http.calls:
        assert call["method"] == "GET" or call["url"].endswith("/graphql") or "anthropic" in call["url"]
    out, err = capsys.readouterr()
    assert "[dry-run] chat.postMessage" in out and "부분 반영 1" in out
    assert_no_secrets(out, err)


def test_cli_reports_errors_without_traceback(monkeypatch, env, capsys):
    def boom(repo, pr):
        raise GitHubError("GET /repos/x -> HTTP 404: Not Found", status_code=404)

    monkeypatch.setattr(github, "get_pr", boom)
    assert rf.main(["--repo", REPO, "--pr", "12"]) == 1
    assert "404" in capsys.readouterr().err


# ---- helpers and workflow -----------------------------------------------

def test_split_patch_chunks_matches_hunk_order():
    patch = PATCH_A + "\n@@ -100,1 +101,1 @@\n-a\n+b"
    chunks = rf.split_patch_chunks(patch)
    assert len(chunks) == 2
    assert chunks[0].startswith("@@ -10,3") and chunks[1].startswith("@@ -100,1")


@pytest.mark.parametrize("login,typename,expected", [
    ("coderabbitai", "User", True), ("github-actions[bot]", None, True),
    ("someone", "Bot", True), ("alice", "User", False), ("ghost", None, False),
])
def test_is_bot(login, typename, expected):
    assert rf.is_bot(login, typename) is expected


def test_followup_job_condition_and_env():
    wf = load_workflow()
    job = wf["jobs"]["followup"]
    ok = dict(base="backend-dev", target="backend-dev")
    assert evaluate_condition(job["if"], action="review_requested", **ok)
    assert not any(evaluate_condition(job["if"], action=a, **ok)
                   for a in ("opened", "ready_for_review", "synchronize"))
    assert any("python -m tools.review_followup" in s.get("run", "") for s in job["steps"])
    env = next(s["env"] for s in job["steps"] if "env" in s)
    assert set(env) == {"REPO", "PR_NUMBER", "GITHUB_TOKEN", "SLACK_BOT_TOKEN", "LLM_API_KEY", "LLM_MODEL"}
    assert set(wf["jobs"]) >= {"summary", "commits", "followup"}


def test_cli_flushes_usage_under_its_own_tool_name(monkeypatch, env):
    from tools.common import usage
    flushed = []
    monkeypatch.setattr(usage, "flush", lambda repo, pr, tool, dry_run=False: flushed.append(tool))
    rf.main(["--repo", REPO, "--pr", "12", "--dry-run"])
    assert flushed == ["review_followup"]
