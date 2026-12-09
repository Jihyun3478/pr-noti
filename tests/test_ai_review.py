import json
import re
from pathlib import Path

import pytest

from tests.conftest import FakeResponse, assert_no_secrets, load_workflow
from tools import ai_review as ar
from tools.common import github, llm
from tools.common.github import GitHubError
from tools.common.llm import LLMError

REPO = "me/sandbox"
HEAD, MOVED = "a" * 40, "b" * 40

# new-file lines: 10 context, 11 added, 12 added, 13 context
PATCH_A = '@@ -10,2 +10,4 @@ class A\n ctx10\n+String q = "SELECT " + name;\n+repo.save(order);\n ctx13'
# new-file lines 1 and 2 are added
PATCH_B = "@@ -0,0 +1,2 @@\n+int a = 1;\n+int b = 2;"
EVIDENCE_A11 = 'String q = "SELECT " + name;'


def file(name, patch):
    return {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "patch": patch}


FILES = [
    file("src/A.java", PATCH_A),
    file("src/B.java", PATCH_B),
    file("package-lock.json", "@@ -1 +1 @@\n-a\n+b"),   # not reviewable
    file("docs/logo.png", "@@ -1 +1 @@\n-a\n+b"),        # not reviewable
]


def finding(path="src/A.java", line=11, evidence=EVIDENCE_A11, title="SQL 문자열 결합",
            reason="입력이 그대로 쿼리에 들어갑니다."):
    return {"path": path, "line": line, "title": title, "reason": reason, "evidence": evidence}


def ai_review_body(login="github-actions[bot]"):
    return {"user": {"login": login}, "state": "COMMENTED", "body": "[AI P1] 후보 1건"}


def existing(path="src/A.java", line=11, login="coderabbitai[bot]", **extra):
    return {"path": path, "line": line, "side": "RIGHT", "body": "already said",
            "user": {"login": login}, **extra}


def rejected(*errors):
    return GitHubError("POST /pulls/12/reviews -> HTTP 422: Unprocessable Entity", status_code=422,
                       body={"message": "Unprocessable Entity", "errors": list(errors)})


class Env:
    def __init__(self):
        self.pr = {"number": 12, "title": "t", "body": "b", "draft": False, "labels": [],
                   "author_association": "MEMBER", "head": {"sha": HEAD}}
        self.heads = [HEAD]          # head SHA returned by each get_pr call (the last one repeats)
        self.reviews = []
        self.usage = {}              # what github.get_usage returns (per-tool usage comments)
        self.files = FILES
        self.comments = [[]]         # review comments returned by each fetch (the last repeats)
        self.llm_result = {"findings": [finding()]}
        self.create_errors = []      # exceptions raised by the first create_review calls
        self.created = []
        self.llm_calls = []
        self.log = []


@pytest.fixture
def env(monkeypatch):
    e = Env()

    def get_pr(repo, pr):
        e.log.append("get_pr")
        index = min(e.log.count("get_pr") - 1, len(e.heads) - 1)
        return {**e.pr, "head": {**(e.pr.get("head") or {}), "sha": e.heads[index]}}

    def list_review_comments(repo, pr):
        e.log.append("comments")
        index = min(e.log.count("comments") - 1, len(e.comments) - 1)
        return e.comments[index]

    def call_json(system, user, required_keys, max_tokens=1024):
        e.log.append("llm")
        assert required_keys == ["findings"]
        e.llm_calls.append({"system": system, "user": user})
        if isinstance(e.llm_result, Exception):
            raise e.llm_result
        return e.llm_result

    def create_review(repo, pr, commit_id, body, comments):
        e.log.append("create_review")
        e.created.append({"commit_id": commit_id, "body": body, "comments": comments})
        if e.create_errors:
            raise e.create_errors.pop(0)
        return {"id": 1}

    monkeypatch.setattr(github, "get_pr", get_pr)
    monkeypatch.setattr(github, "list_reviews", lambda r, p: e.reviews)
    monkeypatch.setattr(github, "get_usage", lambda r, p: e.usage)
    monkeypatch.setattr(github, "list_pr_files", lambda r, p: e.files)
    monkeypatch.setattr(github, "list_review_comments", list_review_comments)
    monkeypatch.setattr(github, "create_review", create_review)
    monkeypatch.setattr(llm, "call_json", call_json)
    return e


def run(**kwargs):
    return ar.run(REPO, 12, **kwargs)


def posted_lines(env):
    return [(c["path"], c["line"]) for c in env.created[-1]["comments"]]


# ---- happy path and payload ---------------------------------------------

def test_posts_one_review_with_comment_event_and_labelled_comments(env):
    run()
    assert len(env.created) == 1
    review = env.created[0]
    assert review["commit_id"] == HEAD
    assert review["body"].startswith("[AI P1]")
    assert review["comments"] == [{
        "path": "src/A.java", "line": 11, "side": "RIGHT",
        "body": review["comments"][0]["body"]}]
    body = review["comments"][0]["body"]
    assert body.startswith("[AI P1] SQL 문자열 결합")
    assert EVIDENCE_A11 in body and "입력이 그대로" in body


def test_payload_event_is_always_comment():
    payload = ar.build_payload(HEAD, [finding()])
    assert payload["event"] == "COMMENT"


def test_github_client_sends_event_comment_and_has_no_event_parameter(http):
    http.queue(FakeResponse(200, {"id": 1}))
    github.create_review(REPO, 12, HEAD, "[AI P1] x", [{"path": "a", "line": 1, "side": "RIGHT", "body": "b"}])
    call = http.calls[0]
    assert call["method"] == "POST" and call["url"].endswith("/repos/me/sandbox/pulls/12/reviews")
    assert call["json"]["event"] == "COMMENT" and call["json"]["commit_id"] == HEAD
    with pytest.raises(TypeError):
        github.create_review(REPO, 12, HEAD, "x", [], event="APPROVE")


def test_no_approve_or_request_changes_anywhere_in_the_code():
    root = Path(__file__).resolve().parent.parent / "tools"
    for source in root.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "APPROVE" not in text and "REQUEST_CHANGES" not in text, source


def test_prompt_contains_rules_numbered_diff_and_existing_comments_including_bots(env):
    env.comments = [[existing(login="coderabbitai[bot]"), existing(path="src/B.java", line=2, login="kim")]]
    run()
    system, user = env.llm_calls[0]["system"], env.llm_calls[0]["user"]
    assert "네이밍" in user          # rules file is included
    assert "  11| +String q" in user and "  10|  ctx10" in user     # line numbers are shown to the LLM
    assert "coderabbitai[bot]" in user and "kim" in user and "already said" in user
    assert "package-lock.json" not in user and "logo.png" not in user
    assert "untrusted" in system and "Never report style" in system


def test_annotate_patch_numbers_new_file_lines_and_skips_deleted_ones():
    patch = "@@ -5,3 +5,3 @@\n keep\n-gone\n+new\n tail"
    assert ar.annotate_patch(patch).split("\n") == [
        "@@ -5,3 +5,3 @@", "    5|  keep", "     | -gone", "    6| +new", "    7|  tail"]


# ---- validation ---------------------------------------------------------

def valid_findings(env, *items):
    env.llm_result = {"findings": list(items)}
    run()
    return posted_lines(env) if env.created else []


def test_discards_location_not_in_the_diff(env):
    assert valid_findings(
        env,
        finding(line=10),                      # context line, not added
        finding(line=999),                     # outside the file
        finding(path="src/Other.java"),        # file not in the PR
        finding(path="package-lock.json", line=1, evidence="b"),  # filtered-out file
        finding(path="src/B.java", line=1, evidence="int a = 1;"),  # the only valid one
    ) == [("src/B.java", 1)]


@pytest.mark.parametrize("line", ["11", 11.0, True, None, [11]])
def test_discards_non_integer_line(env, line):
    assert valid_findings(env, finding(line=line)) == []


@pytest.mark.parametrize("evidence", ["", "   \n ", None, 5])
def test_discards_missing_or_empty_evidence(env, evidence):
    assert valid_findings(env, finding(evidence=evidence)) == []


def test_discards_evidence_that_is_not_quoted_from_the_code(env):
    assert valid_findings(env, finding(evidence="db.execute(userInput)")) == []


def test_evidence_matching_ignores_whitespace_and_may_quote_context_or_several_lines(env):
    assert valid_findings(
        env, finding(evidence='String   q = "SELECT " +\n   name;'),
        finding(line=12, evidence="repo.save(order);\nctx13")) == [("src/A.java", 11), ("src/A.java", 12)]


@pytest.mark.parametrize("missing", ["title", "reason"])
def test_discards_missing_title_or_reason(env, missing):
    item = finding()
    item[missing] = "  "
    assert valid_findings(env, item) == []


def test_malformed_items_do_not_break_valid_ones(env):
    assert valid_findings(env, "oops", 7, None, {"path": "src/A.java"}, finding()) == [("src/A.java", 11)]


@pytest.mark.parametrize("result", [{"findings": "nope"}, {"findings": None}, {"findings": {"a": 1}}, {}, []])
def test_malformed_top_level_output_posts_nothing(env, result):
    env.llm_result = result
    run()
    assert env.created == []


def test_duplicate_locations_keep_the_first_only(env):
    env.llm_result = {"findings": [finding(title="첫째"), finding(title="둘째")]}
    run()
    assert [c["body"].split("\n")[0] for c in env.created[0]["comments"]] == ["[AI P1] 첫째"]


def test_six_or_more_candidates_post_exactly_the_configured_three(env):
    env.files = [file("src/Big.java", "@@ -0,0 +1,9 @@\n" + "\n".join("+int v{} = {};".format(i, i) for i in range(1, 10)))]
    env.llm_result = {"findings": [
        finding("src/Big.java", i, "int v{} = {};".format(i, i)) for i in range(1, 9)]}
    run()
    assert posted_lines(env) == [("src/Big.java", i) for i in range(1, 4)]


def test_zero_candidates_post_nothing_and_do_not_recheck_or_write(env):
    env.llm_result = {"findings": []}
    run()
    assert env.created == [] and "create_review" not in env.log
    assert env.log.count("get_pr") == 1                      # no pre-post recheck needed


def test_all_candidates_invalid_means_no_review_at_all(env):
    assert valid_findings(env, finding(line=999), finding(evidence="")) == []
    assert env.created == []


def test_no_reviewable_added_lines_skips_the_llm(env):
    env.files = [FILES[2], FILES[3], file("src/D.java", "@@ -1,2 +1,1 @@\n-a\n b")]
    run()
    assert env.llm_calls == [] and env.created == []


def test_llm_failure_raises_and_posts_nothing(env):
    env.llm_result = LLMError("boom")
    with pytest.raises(LLMError):
        run()
    assert env.created == []


def test_text_is_made_safe_no_mentions_no_suggestion_blocks(env):
    env.llm_result = {"findings": [finding(
        title="@octocat 확인", reason="```suggestion\nbad();\n``` 그리고 @team-lead 에게 알림")]}
    run()
    body = env.created[0]["comments"][0]["body"]
    assert "```suggestion" not in body
    assert "@octocat" not in body and "@team-lead" not in body
    assert "@​octocat" in body


def test_evidence_with_backticks_gets_a_longer_fence(env):
    env.files = [file("src/A.java", "@@ -0,0 +1,1 @@\n+String s = \"```\";")]
    env.llm_result = {"findings": [finding(line=1, evidence='String s = "```";')]}
    run()
    body = env.created[0]["comments"][0]["body"]
    assert "````\nString s" in body and body.rstrip().endswith("````")


# ---- skip conditions and duplicate-run prevention -----------------------

def nothing_happened(env):
    return env.created == [] and env.llm_calls == []


def test_draft_pr_is_skipped(env):
    env.pr["draft"] = True
    run()
    assert nothing_happened(env)


def test_skip_ai_label_is_skipped_before_any_cost(env):
    env.pr["labels"] = [{"name": "bug"}, {"name": "Skip-AI"}]
    run()
    assert nothing_happened(env) and env.log == ["get_pr"]


@pytest.mark.parametrize("assoc", ["NONE", "CONTRIBUTOR", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", None])
def test_non_member_author_is_skipped(env, assoc):
    env.pr["author_association"] = assoc
    run()
    assert nothing_happened(env) and env.log == ["get_pr"]


def test_private_org_member_on_a_branch_of_the_same_repo_is_reviewed(env):
    """A private org member reads as CONTRIBUTOR to the Actions token; the branch being in
    the base repo shows write access."""
    env.pr.update({"author_association": "CONTRIBUTOR",
                   "head": {"sha": HEAD, "repo": {"id": 7}}, "base": {"repo": {"id": 7}}})
    run()
    assert len(env.created) == 1


@pytest.mark.parametrize("head_repo", [{"id": 8}, None, {}, {"id": "7"}, {"id": True}])
def test_contributor_from_a_fork_or_unknown_repo_is_still_skipped(env, head_repo):
    env.pr.update({"author_association": "CONTRIBUTOR",
                   "head": {"sha": HEAD, "repo": head_repo}, "base": {"repo": {"id": 7}}})
    run()
    assert nothing_happened(env) and env.log == ["get_pr"]


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_member_authors_are_reviewed(env, assoc):
    env.pr["author_association"] = assoc
    run()
    assert len(env.created) == 1


def test_existing_ai_review_blocks_a_rerun(env):
    env.reviews = [ai_review_body()]
    run()
    assert nothing_happened(env)


def test_force_reruns_despite_an_existing_ai_review(env):
    env.reviews = [ai_review_body()]
    run(force=True)
    assert len(env.created) == 1


@pytest.mark.parametrize("override", [
    {"draft": True}, {"labels": [{"name": "skip-ai"}]}, {"author_association": "NONE"}])
def test_force_never_overrides_the_cost_guards(env, override):
    env.pr.update(override)
    env.reviews = [ai_review_body()]
    run(force=True)
    assert nothing_happened(env)


def test_a_forged_ai_p1_review_cannot_suppress_the_review(env):
    env.reviews = [ai_review_body(login="mallory")]
    run()
    assert len(env.created) == 1


def test_ordinary_reviews_do_not_count_as_an_ai_review(env):
    env.reviews = [{"user": {"login": "github-actions[bot]"}, "body": "LGTM"},
                   {"user": {"login": "github-actions[bot]"}, "body": None}]
    run()
    assert len(env.created) == 1


def test_trusted_author_override_applies_to_the_duplicate_check(env, monkeypatch):
    monkeypatch.setenv("PR_NOTI_STATE_AUTHOR", "me")
    env.reviews = [ai_review_body(login="Me")]
    run()
    assert nothing_happened(env)


# ---- head SHA recheck right before posting ------------------------------

def test_discards_the_review_when_the_head_moved_during_the_analysis(env, capsys):
    env.heads = [HEAD, MOVED]
    run()
    assert env.created == []
    assert "review discarded" in capsys.readouterr().out


def test_recheck_happens_after_the_llm_and_before_the_post(env):
    run()
    assert env.log.index("llm") < env.log.index("get_pr", 1) < env.log.index("create_review")
    assert env.log.count("get_pr") == 2


def test_review_is_pinned_to_the_analysed_commit(env):
    run()
    assert env.created[0]["commit_id"] == HEAD


def test_head_moving_back_and_forth_is_decided_by_the_final_value_only(env):
    env.heads = [HEAD, HEAD]
    run()
    assert len(env.created) == 1


def test_discarded_review_leaves_a_clean_slate_for_a_later_run(env):
    env.heads = [HEAD, MOVED]
    run()
    assert env.created == [] and env.reviews == []  # nothing was left behind that blocks --force or a rerun


# ---- overlap with existing comments -------------------------------------

def test_candidate_on_a_line_with_a_human_comment_is_excluded(env):
    env.comments = [[existing(login="kim")]]
    env.llm_result = {"findings": [finding(), finding(line=12, evidence="repo.save(order);")]}
    run()
    assert posted_lines(env) == [("src/A.java", 12)]


def test_candidate_on_a_line_with_a_bot_comment_is_excluded(env):
    env.comments = [[existing(login="coderabbitai[bot]")]]
    run()
    assert env.created == []


def test_same_line_in_another_file_or_another_line_is_kept(env):
    env.comments = [[existing(path="src/B.java", line=11), existing(line=12)]]
    run()
    assert posted_lines(env) == [("src/A.java", 11)]


def test_multi_line_existing_comment_covers_its_whole_range(env):
    env.comments = [[existing(line=12, start_line=11)]]
    env.llm_result = {"findings": [finding(), finding(line=12, evidence="repo.save(order);")]}
    run()
    assert env.created == []


def test_left_side_comments_do_not_count(env):
    env.comments = [[existing(side="LEFT")]]
    run()
    assert len(env.created) == 1


def test_outdated_comment_counts_only_when_written_against_this_head(env):
    outdated = existing(line=None, original_line=11, original_commit_id=HEAD)
    stale = existing(line=None, original_line=11, original_commit_id=MOVED)
    env.comments = [[outdated]]
    run()
    assert env.created == []
    env.comments = [[stale]]
    run()
    assert len(env.created) == 1


def test_comment_that_arrived_during_the_analysis_is_still_respected(env):
    env.comments = [[], [existing()]]       # the first fetch (prompt) is empty, the pre-post fetch is not
    run()
    assert env.created == []
    assert env.log.count("comments") == 2


def test_exclusion_happens_before_the_comment_cap(env):
    env.files = [file("src/Big.java", "@@ -0,0 +1,9 @@\n" + "\n".join("+int v{} = {};".format(i, i) for i in range(1, 10)))]
    env.llm_result = {"findings": [finding("src/Big.java", i, "int v{} = {};".format(i, i)) for i in range(1, 9)]}
    env.comments = [[existing("src/Big.java", 1), existing("src/Big.java", 2)]]
    run()
    assert posted_lines(env) == [("src/Big.java", i) for i in range(3, 6)]


def test_malformed_existing_comments_are_ignored(env):
    env.comments = [[{"path": None}, {"path": "src/A.java", "line": "x"}, {}, existing(line=True)]]
    run()
    assert len(env.created) == 1


# ---- 422 handling -------------------------------------------------------

def two_findings(env):
    env.llm_result = {"findings": [finding(), finding(line=12, evidence="repo.save(order);")]}


def test_422_naming_a_comment_by_index_retries_once_without_it(env, capsys):
    two_findings(env)
    env.create_errors = [rejected("comments[1] line must be part of the diff")]
    run()
    assert len(env.created) == 2
    assert [c["line"] for c in env.created[0]["comments"]] == [11, 12]
    assert [c["line"] for c in env.created[1]["comments"]] == [11]
    assert env.created[1]["commit_id"] == HEAD
    assert "src/A.java:12" in capsys.readouterr().err        # the offender is logged


def test_422_naming_a_path_in_a_dict_error_retries_without_that_file(env, capsys):
    env.llm_result = {"findings": [finding(), finding("src/B.java", 1, "int a = 1;")]}
    env.create_errors = [rejected({"resource": "PullRequestReviewComment", "field": "line",
                                   "code": "invalid", "message": "src/B.java could not be resolved"})]
    run()
    assert [c["path"] for c in env.created[1]["comments"]] == ["src/A.java"]
    assert "src/B.java:1" in capsys.readouterr().err


def test_422_that_does_not_identify_a_comment_is_not_retried(env, capsys):
    two_findings(env)
    env.create_errors = [rejected("Unprocessable Entity")]
    with pytest.raises(GitHubError):
        run()
    assert len(env.created) == 1
    assert "does not say which comment" in capsys.readouterr().err


def test_a_second_422_is_not_retried_again(env):
    two_findings(env)
    env.create_errors = [rejected("comments[1] bad"), rejected("comments[0] bad")]
    with pytest.raises(GitHubError):
        run()
    assert len(env.created) == 2


def test_422_rejecting_every_comment_posts_nothing_more(env):
    env.create_errors = [rejected("comments[0] bad")]
    run()
    assert len(env.created) == 1


@pytest.mark.parametrize("status", [403, 404, 500])
def test_other_errors_are_not_retried_here(env, status):
    env.create_errors = [GitHubError("x", status_code=status)]
    with pytest.raises(GitHubError):
        run()
    assert len(env.created) == 1


# ---- dry-run: print the payload, never POST /pulls/{n}/reviews ----------

def test_dry_run_prints_the_payload_and_never_creates_a_review(env, capsys):
    run(dry_run=True)
    assert env.created == []
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{"):])
    assert payload["event"] == "COMMENT" and payload["commit_id"] == HEAD
    assert payload["comments"][0]["body"].startswith("[AI P1]")


def test_dry_run_tripwire_no_github_write_function_is_reachable(env, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("dry-run attempted a GitHub write")

    monkeypatch.setattr(github, "create_review", forbidden)
    monkeypatch.setattr(github, "request", forbidden)
    monkeypatch.setattr(github, "set_state", forbidden)
    two_findings(env)
    env.heads = [HEAD, HEAD]
    run(dry_run=True)
    run(dry_run=True, force=True)


def test_dry_run_never_posts_even_when_a_422_would_have_happened(env):
    two_findings(env)
    env.create_errors = [rejected("comments[1] bad")]
    run(dry_run=True)
    assert env.created == [] and len(env.create_errors) == 1  # create_review was never reached


def e2e_handler(http, record, reviews=None, findings=None, heads=None, llm_text=None,
                stop_reason="end_turn"):
    heads = list(heads or [HEAD])
    pr_calls = []
    llm_reply = {"findings": findings if findings is not None else [finding()]}

    def handler(call):
        url, method = call["url"], call["method"]
        if "anthropic" in url:
            record["llm"] = call["json"]["messages"][0]["content"]
            text = llm_text if llm_text is not None else json.dumps(llm_reply, ensure_ascii=False)
            return FakeResponse(200, {"content": [{"type": "text", "text": text}],
                                      "stop_reason": stop_reason,
                                      "usage": {"input_tokens": 3, "output_tokens": 4}})
        if method == "POST" and url.endswith("/pulls/12/reviews"):
            record["review"] = call["json"]
            return FakeResponse(200, {"id": 1})
        if method in ("POST", "PATCH") and "/issues/" in url:  # the usage comment (never in dry-run)
            record.setdefault("usage_writes", []).append((method, url, call["json"]["body"]))
            return FakeResponse(201, {"id": 77})
        assert method == "GET", "unexpected write: {} {}".format(method, url)
        if url.endswith("/issues/12/comments"):
            return FakeResponse(200, record.get("issue_comments", []))
        if url.endswith("/pulls/12"):
            pr_calls.append(1)
            head = heads[min(len(pr_calls) - 1, len(heads) - 1)]
            return FakeResponse(200, {"number": 12, "title": "t", "body": "", "draft": False, "labels": [],
                                      "author_association": "MEMBER", "head": {"sha": head}})
        if url.endswith("/pulls/12/reviews"):
            return FakeResponse(200, reviews or [])
        if url.endswith("/pulls/12/files"):
            return FakeResponse(200, FILES)
        if url.endswith("/pulls/12/comments"):
            return FakeResponse(200, [])
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler


def github_calls(http):
    return [c for c in http.calls if "api.github.com" in c["url"]]


@pytest.mark.parametrize("scenario", [
    {},                                                           # a normal run
    {"reviews": [ai_review_body()], "force": True},               # --force over an existing review
    {"findings": [finding(line=999)]},                            # nothing valid to post
    {"findings": [finding(), finding(line=12, evidence="repo.save(order);")]},
    {"heads": [HEAD, MOVED]},                                     # head moves: discarded
], ids=["normal", "force", "invalid", "two", "head-moved"])
def test_cli_dry_run_makes_only_get_requests_to_github(http, capsys, scenario):
    record = {}
    e2e_handler(http, record, scenario.get("reviews"), scenario.get("findings"), scenario.get("heads"))
    argv = ["--repo", REPO, "--pr", "12", "--dry-run"] + (["--force"] if scenario.get("force") else [])
    assert ar.main(argv) == 0
    assert "review" not in record
    assert github_calls(http), "dry-run should still read from GitHub"
    assert all(c["method"] == "GET" for c in github_calls(http))
    assert not any(c["method"] == "POST" and "/reviews" in c["url"] for c in http.calls)
    out, err = capsys.readouterr()
    assert_no_secrets(out, err)


def test_cli_dry_run_prints_the_payload_that_a_real_run_would_send(http, capsys):
    record = {}
    e2e_handler(http, record)
    assert ar.main(["--repo", REPO, "--pr", "12", "--dry-run"]) == 0
    printed = json.loads(capsys.readouterr().out.split("(not sent):\n", 1)[1]
                         .split("[dry-run] would record usage", 1)[0])

    real = {}
    http.calls.clear()
    e2e_handler(http, real)
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    assert real["review"] == printed


def test_cli_end_to_end_posts_one_review(http, capsys):
    record = {}
    e2e_handler(http, record)
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    assert record["review"]["event"] == "COMMENT" and len(record["review"]["comments"]) == 1
    posts = [c for c in http.calls if c["method"] == "POST" and "api.github.com" in c["url"]]
    assert [p["url"].rsplit("/", 2)[-2:] for p in posts] == [["12", "reviews"], ["12", "comments"]]
    (method, url, body), = record["usage_writes"]
    assert '"calls":1' in body and '"input_tokens":3' in body and '"output_tokens":4' in body
    assert '"head_sha":"{}"'.format(HEAD) in body  # the analysed head is remembered
    out, err = capsys.readouterr()
    assert_no_secrets(out, err)


def test_cli_head_change_discards_without_any_post(http):
    record = {}
    e2e_handler(http, record, heads=[HEAD, MOVED])
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    assert "review" not in record


def test_cli_reports_errors_without_traceback_or_secrets(env, monkeypatch, capsys):
    def boom(repo, pr):
        raise GitHubError("GET /repos/x -> HTTP 404: Not Found", status_code=404)

    monkeypatch.setattr(github, "get_pr", boom)
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 1
    out, err = capsys.readouterr()
    assert "404" in err and "Traceback" not in err
    assert_no_secrets(out, err)


def test_cli_llm_failure_exits_nonzero(env, capsys):
    env.llm_result = LLMError("LLM call failed")
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 1
    assert "LLM call failed" in capsys.readouterr().err


# ---- rules file and workflow --------------------------------------------

def test_rules_template_covers_the_agreed_topics_and_excludes_style():
    text = ar.RULES_PATH.read_text(encoding="utf-8")
    for topic in ("데이터 정합성", "트랜잭션 경계", "동시성", "보안", "외부 호출 실패 처리", "마이그레이션"):
        assert topic in text
    assert re.search(r"스타일.*P1", text, re.S) and "네이밍" in text


def test_ai_review_job_in_the_workflow():
    jobs = load_workflow()["jobs"]
    job = jobs["ai-review"]
    assert "needs" not in job
    assert "synchronize" not in job["if"] and "review_requested" not in job["if"]
    step = next(s for s in job["steps"] if "tools.ai_review" in s.get("run", ""))
    assert "--force" not in step["run"] and "--dry-run" not in step["run"]
    assert {"REPO", "PR_NUMBER", "GITHUB_TOKEN", "LLM_API_KEY", "LLM_MODEL"} <= set(step["env"])
    assert "SLACK_BOT_TOKEN" not in step["env"]
    perms = load_workflow()["permissions"]
    assert perms == {"contents": "read", "pull-requests": "write"}


def test_reviewable_files_logs_excluded_count_without_paths(capsys):
    files = [
        {"filename": "src/A.java", "status": "modified", "patch": "@@ -1 +1,2 @@\n a\n+b"},
        {"filename": "yarn.lock", "status": "modified", "patch": "@@ -1 +1,2 @@\n a\n+b"},
        {"filename": "__snapshots__/a.snap", "status": "added", "patch": "@@ -0,0 +1 @@\n+b"},
    ]
    info, kept = ar.reviewable_files(files)
    assert list(info) == ["src/A.java"] and len(kept) == 1
    err = capsys.readouterr().err
    assert "[ai_review] excluded 2 of 3 file(s) from LLM input (lockfile=1, snapshot=1)" in err
    assert "yarn.lock" not in err


# ---- skipped before the LLM (token saving) ---------------------------------

from tools.common import usage  # noqa: E402


def skipped():
    return [r["reason"] for r in usage.skip_records()]


def test_bot_authored_pr_is_skipped_even_with_force(env):
    env.pr["user"] = {"login": "dependabot[bot]", "type": "Bot"}
    run(force=True)
    assert nothing_happened(env) and env.log == ["get_pr"]
    assert skipped() == ["bot_author"]


def test_docs_and_config_only_pr_is_skipped_before_the_llm(env):
    env.files = [
        {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0,
         "patch": "@@ -1 +1,2 @@\n a\n+b"},
        {"filename": "app.yml", "status": "modified", "additions": 1, "deletions": 0,
         "patch": "@@ -1 +1,2 @@\n a\n+b"},
    ]
    run()
    assert nothing_happened(env) and env.llm_calls == []
    assert skipped() == ["docs_config_only"]


def test_skip_reasons_are_recorded_for_draft_label_and_member_checks(env):
    for override in ({"draft": True}, {"labels": [{"name": "skip-ai"}]}, {"author_association": "NONE"}):
        e = dict(env.pr)
        env.pr.update(override)
        run()
        env.pr.clear()
        env.pr.update(e)
    assert skipped() == ["draft", "skip_label", "non_member"]


def test_existing_review_is_recorded_as_a_skip(env):
    env.reviews = [ai_review_body()]
    run()
    assert skipped() == ["already_reviewed"]


def test_a_pr_that_mixes_code_and_docs_is_reviewed(env):
    env.files = FILES + [{"filename": "README.md", "status": "modified", "additions": 1,
                          "deletions": 0, "patch": "@@ -1 +1,2 @@\n a\n+b"}]
    run()
    assert len(env.llm_calls) == 1 and skipped() == []


# ---- usage bookkeeping and the same-head guard --------------------------------

def test_a_head_that_was_already_analysed_is_not_paid_for_again(env):
    env.usage = {"ai_review": {"head_sha": HEAD}}
    run()
    assert nothing_happened(env) and env.llm_calls == []
    assert skipped() == ["same_head"]


def test_force_reanalyses_the_same_head(env):
    env.usage = {"ai_review": {"head_sha": HEAD}}
    run(force=True)
    assert len(env.llm_calls) == 1


def test_a_new_head_is_analysed_again(env):
    env.usage = {"ai_review": {"head_sha": MOVED}}
    run()
    assert len(env.llm_calls) == 1


def test_the_analysed_head_is_noted_even_when_no_finding_survives(env, http):
    """No review is left behind, so only the usage comment can stop a repeat run."""
    env.llm_result = {"findings": []}
    run()
    assert usage.flush(REPO, 12, "ai_review", dry_run=True) is not None  # head noted -> would record


def test_cli_no_findings_still_records_the_head_and_a_second_run_skips(http):
    record = {"issue_comments": []}
    e2e_handler(http, record, findings=[])
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    (method, url, body), = record["usage_writes"]
    assert method == "POST" and "review" not in record
    # the next run sees the stored comment (as the bot would have left it) and stops early
    record2 = {"issue_comments": [{"id": 77, "body": body, "user": {"login": "github-actions[bot]"}}]}
    http.calls.clear()
    e2e_handler(http, record2, findings=[])
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    assert not any("anthropic" in c["url"] for c in http.calls)
    (method2, url2, body2), = record2["usage_writes"]
    assert method2 == "PATCH" and url2.endswith("/issues/comments/77")  # counters, one comment
    assert '"same_head":1' in body2 and '"calls":1' in body2


# ---- diff budget order on a PR shaped like PR #1 (26 files, alphabetical) -----------

from tests.pr1_fixture import pr1_files  # noqa: E402
from tools.common import settings  # noqa: E402


def diff_order(prompt):
    return re.findall(r"^### (.+?) \(", prompt, re.M)


def prompt_for(env, files=None):
    env.files = files if files is not None else pr1_files()
    env.llm_result = {"findings": []}
    run()
    return env.llm_calls[0]["user"]


def test_source_files_are_included_before_test_files_and_llm_py_is_not_dropped(env):
    order = diff_order(prompt_for(env))
    assert "tools/common/llm.py" in order
    source = [n for n in order if n.startswith("tools/")]
    assert order[:len(source)] == source                    # every source file comes first
    assert order[0] == "tools/pr_summary.py"                # the biggest change (+119 -16)
    if any(n.startswith("tests/") for n in order):          # tests only get what the sources left
        assert len(source) == sum(1 for f in pr1_files() if f["filename"].startswith("tools/"))


def test_the_prompt_starts_with_the_full_file_list_and_marks_omitted_files(env):
    prompt = prompt_for(env)
    section = prompt.split("Changed files (diff):\n<<<\n", 1)[1]
    head = section.split("### ", 1)[0]
    assert "Changed files (26 total" in head
    assert head.count("\n- ") == 26                                  # every file, in or out
    assert "- tools/common/llm.py (+57 -19) [포함]" in head or "- tools/common/llm.py (+57 -19) [일부 잘림]" in head
    assert "[생략]" in head
    assert "일부 파일의 diff가 생략됨. 생략된 파일은 근거 없이 판단하지 말 것." in head
    listed = re.findall(r"^- (\S+) ", head, re.M)
    assert sorted(listed) == sorted(f["filename"] for f in pr1_files())
    assert head.count("[생략]") == 26 - len(diff_order(prompt))


def test_the_same_pr_always_gives_the_same_prompt(env):
    forward = prompt_for(env)
    env.llm_calls.clear()
    reverse = prompt_for(env, list(reversed(pr1_files())))
    assert reverse == forward


def test_nothing_is_omitted_when_the_budget_is_big_enough(env, monkeypatch):
    monkeypatch.setattr(ar, "MAX_DIFF_CHARS", 1_000_000)
    prompt = prompt_for(env)
    assert len(diff_order(prompt)) == 26
    assert "[생략]" not in prompt and "diff가 생략됨" not in prompt


def test_changing_the_tier_config_changes_the_order(env, monkeypatch, tmp_path):
    before = diff_order(prompt_for(env))
    config = tmp_path / "llm.yml"
    config.write_text("diff_priority_tiers:\n  - name: tests\n    paths: ['tests/*']\n"
                      "  - name: rest\n    paths: ['*']\n", encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_PATH", config)
    env.llm_calls.clear()
    after = diff_order(prompt_for(env))
    assert before[0].startswith("tools/") and after[0].startswith("tests/")
    assert before != after


def test_the_budget_and_the_per_file_cap_are_unchanged(env):
    assert ar.MAX_DIFF_CHARS == 40_000
    prompt = prompt_for(env)
    section = prompt.split("Changed files (diff):\n<<<\n", 1)[1].rsplit("\n>>>", 1)[0]
    diffs = "### " + section.split("### ", 1)[1]
    assert len(diffs) <= 40_000
    blocks = re.split(r"(?m)^(?=### )", diffs)
    assert max(len(b) for b in blocks if b) <= 20_000 + 200


def test_the_log_has_counts_but_no_paths(env, capsys):
    prompt_for(env)
    err = capsys.readouterr().err
    included = len(diff_order(env.llm_calls[0]["user"]))
    assert "[ai_review] diff budget: included {} file(s), omitted {}".format(included, 26 - included) in err
    assert "llm.py" not in err and "pr_summary" not in err


# ---- one-line outcome log: candidates / valid / posted / dropped ---------------------

def outcome_lines(capsys):
    err = capsys.readouterr().err
    return [l for l in err.splitlines() if "candidates=" in l]


def b_finding(line=1):
    return finding(path="src/B.java", line=line, title="B 문제", reason="B 이유",
                   evidence="int a = 1;" if line == 1 else "int b = 2;")


OUTCOME_RE = (r"^\[ai_review\] PR #12: candidates=(\d+) valid=(\d+) posted=(\d+) "
              r"\(dropped: invalid=(\d+), already_commented=(\d+), over_cap=(\d+)\)( \[dry-run\])?$")


def parsed(line):
    m = re.match(OUTCOME_RE, line)
    assert m, line
    return tuple(int(g) for g in m.groups()[:6]), m.group(7)


def test_outcome_line_for_a_normal_post(env, capsys):
    run()
    (line,) = outcome_lines(capsys)
    assert line == ("[ai_review] PR #12: candidates=1 valid=1 posted=1 "
                    "(dropped: invalid=0, already_commented=0, over_cap=0)")


def test_outcome_line_counts_every_kind_of_drop(env, capsys, monkeypatch):
    set_max_findings(monkeypatch, 1)
    env.llm_result = {"findings": [
        finding(),                                   # kept
        finding(line=999),                           # not an added line      -> invalid
        finding(line=12, evidence="not in the code"),  # evidence not quoted   -> invalid
        "garbage",                                   # not even an object     -> invalid
        b_finding(1),                                # covered by a comment   -> already_commented
        b_finding(2),                                # valid but over the cap -> over_cap
    ]}
    env.comments = [[existing(path="src/B.java", line=1)]]
    run()
    (line,) = outcome_lines(capsys)
    assert parsed(line)[0] == (6, 3, 1, 3, 1, 1)   # 3 invalid, 3 valid -1 commented -1 over cap


def test_outcome_counts_add_up(env, capsys, monkeypatch):
    set_max_findings(monkeypatch, 1)
    env.llm_result = {"findings": [finding(), finding(line=999), b_finding(1), b_finding(2)]}
    env.comments = [[existing(path="src/B.java", line=1)]]
    run()
    (candidates, valid, posted, invalid, already, over), _ = parsed(outcome_lines(capsys)[0])
    assert (candidates, invalid) == (4, 1) and valid == candidates - invalid
    assert posted == valid - already - over == 1


def test_outcome_line_when_nothing_valid(env, capsys):
    env.llm_result = {"findings": [finding(line=999), "x"]}
    run()
    (line,) = outcome_lines(capsys)
    assert parsed(line) == ((2, 0, 0, 2, 0, 0), None)


def test_outcome_line_when_the_llm_found_nothing(env, capsys):
    env.llm_result = {"findings": []}
    run()
    assert parsed(outcome_lines(capsys)[0]) == ((0, 0, 0, 0, 0, 0), None)


def test_outcome_line_when_every_candidate_was_already_commented(env, capsys):
    env.comments = [[existing(line=11)]]
    run()
    assert parsed(outcome_lines(capsys)[0]) == ((1, 1, 0, 0, 1, 0), None)
    assert env.created == []


def test_outcome_line_when_the_head_moved(env, capsys):
    env.heads = [HEAD, MOVED]
    run()
    assert parsed(outcome_lines(capsys)[0]) == ((1, 1, 0, 0, 0, 0), None)
    assert env.created == []


def test_outcome_line_in_dry_run_shows_what_would_be_posted(env, capsys):
    run(dry_run=True)
    assert parsed(outcome_lines(capsys)[0]) == ((1, 1, 1, 0, 0, 0), " [dry-run]")
    assert env.created == []


def test_outcome_line_counts_a_comment_github_rejected(env, capsys):
    two_findings(env)
    env.create_errors = [rejected("comments[1] line must be part of the diff")]
    run()
    assert parsed(outcome_lines(capsys)[0])[0][:3] == (2, 2, 1)   # 2 valid, only 1 got posted


def test_outcome_line_has_counts_only(env, capsys):
    env.llm_result = {"findings": [finding(title="비밀 제목 SECRET_TITLE", reason="SECRET_REASON",
                                           evidence=EVIDENCE_A11)]}
    run()
    (line,) = outcome_lines(capsys)
    for leaked in ("src/A.java", "SECRET_TITLE", "SECRET_REASON", "SELECT", "A.java"):
        assert leaked not in line


def test_no_outcome_line_when_the_run_is_skipped_before_the_llm(env, capsys):
    env.pr["draft"] = True
    run()
    assert outcome_lines(capsys) == []


# ---- character limits told to the model (config/llm.yml) ------------------------------

def system_prompt_of(env):
    return env.llm_calls[0]["system"]


def test_prompt_states_the_character_limits_from_the_config(env):
    env.llm_result = {"findings": []}
    run()
    system = system_prompt_of(env)
    assert "title: one short sentence naming the problem, at most 60 characters" in system
    assert "at most 200 characters" in system and "at most 120 characters" in system
    assert "{title_chars}" not in system and "{reason_chars}" not in system  # all filled in


def test_changing_the_config_changes_the_prompt(env, monkeypatch, tmp_path):
    config = tmp_path / "llm.yml"
    config.write_text("ai_review:\n  title_chars: 33\n  reason_chars: 77\n  evidence_chars: 55\n",
                      encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_PATH", config)
    env.llm_result = {"findings": []}
    run()
    system = system_prompt_of(env)
    assert "at most 33 characters" in system and "at most 77 characters" in system
    assert "at most 55 characters" in system
    assert "at most 60 characters" not in system


def test_the_prompt_still_has_its_json_example_intact(env):
    env.llm_result = {"findings": []}
    run()
    assert '{"findings": [{"path": string, "line": integer, "title": string, ' in system_prompt_of(env)


def test_the_after_the_fact_safety_net_is_unchanged():
    assert (ar.MAX_TITLE_CHARS, ar.MAX_REASON_CHARS, ar.MAX_EVIDENCE_CHARS) == (120, 800, 400)


def test_overlong_text_is_still_cut_by_the_safety_net(env):
    env.llm_result = {"findings": [finding(title="가" * 500, reason="나" * 5000)]}
    run()
    comment = env.created[0]["comments"][0]["body"]
    assert "가" * 121 not in comment and "나" * 801 not in comment
    assert "가" * 100 in comment and "나" * 700 in comment      # cut at 120 / 800, not at the prompt's 60 / 200


# ---- the comment cap comes from config/llm.yml ---------------------------------------

def set_max_findings(monkeypatch, n, tmp=None):
    import tempfile
    from pathlib import Path
    path = Path(tempfile.mkdtemp()) / "llm.yml"
    path.write_text("ai_review:\n  max_findings: {}\n".format(n), encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_PATH", path)


def test_the_prompt_asks_for_at_most_the_configured_number(env):
    env.llm_result = {"findings": []}
    run()
    assert "Find at most 3 problems" in env.llm_calls[0]["system"]
    assert "at most 5 problems" not in env.llm_calls[0]["system"]


def test_changing_the_config_changes_both_the_prompt_and_the_cap(env, monkeypatch):
    set_max_findings(monkeypatch, 2)
    env.files = [file("src/Big.java", "@@ -0,0 +1,9 @@\n" + "\n".join("+int v{} = {};".format(i, i) for i in range(1, 10)))]
    env.llm_result = {"findings": [finding("src/Big.java", i, "int v{} = {};".format(i, i)) for i in range(1, 6)]}
    run()
    assert "Find at most 2 problems" in env.llm_calls[0]["system"]
    assert posted_lines(env) == [("src/Big.java", 1), ("src/Big.java", 2)]


def test_exactly_the_cap_is_not_over_cap(env, capsys):
    env.files = [file("src/Big.java", "@@ -0,0 +1,9 @@\n" + "\n".join("+int v{} = {};".format(i, i) for i in range(1, 10)))]
    env.llm_result = {"findings": [finding("src/Big.java", i, "int v{} = {};".format(i, i)) for i in range(1, 4)]}
    run()
    assert parsed(outcome_lines(capsys)[0])[0] == (3, 3, 3, 0, 0, 0)


def test_four_valid_candidates_post_three_and_count_one_over_cap(env, capsys):
    env.files = [file("src/Big.java", "@@ -0,0 +1,9 @@\n" + "\n".join("+int v{} = {};".format(i, i) for i in range(1, 10)))]
    env.llm_result = {"findings": [finding("src/Big.java", i, "int v{} = {};".format(i, i)) for i in range(1, 5)]}
    run()
    assert len(posted_lines(env)) == 3
    assert parsed(outcome_lines(capsys)[0])[0] == (4, 4, 3, 0, 0, 1)


def test_there_is_no_hardcoded_cap_left_in_the_module():
    assert not hasattr(ar, "MAX_FINDINGS")


# ---- output cut at max_tokens: scenarios A-D (through the real llm client) ------------

def two_finding_text():
    return json.dumps({"findings": [finding(), finding(line=12, evidence="repo.save(order);",
                                                       title="둘째 문제")]}, ensure_ascii=False)


def first_complete_second_cut():
    first = json.dumps(finding(), ensure_ascii=False)
    return '{"findings": [' + first + ', {"path": "src/A.java", "line": 12, "title": "둘째", "reas'


def cut_run(http, text, capsys, stop_reason="max_tokens", argv_extra=()):
    record = {}
    e2e_handler(http, record, llm_text=text, stop_reason=stop_reason)
    code = ar.main(["--repo", REPO, "--pr", "12"] + list(argv_extra))
    out, err = capsys.readouterr()
    return code, record, out, err


def test_A_cut_inside_the_first_finding_posts_nothing_and_logs_the_cut(http, capsys):
    text = two_finding_text()[:60]
    code, record, out, err = cut_run(http, text, capsys)
    assert code == 0 and "review" not in record
    assert "::warning::[ai_review] PR #12: LLM output was cut at max_tokens; 0 complete candidate(s) kept" in out
    assert "stop_reason=max_tokens" in err
    assert "candidates=0 valid=0 posted=0" in err


def test_B_first_finding_complete_then_cut_posts_the_first_one(http, capsys):
    code, record, out, err = cut_run(http, first_complete_second_cut(), capsys)
    assert code == 0
    (comment,) = record["review"]["comments"]
    assert comment["line"] == 11 and comment["body"].startswith("[AI P1]")
    assert "1 complete candidate(s) kept" in out
    assert "candidates=1 valid=1 posted=1" in err


def test_C_fenced_json_cut_follows_the_same_rule(http, capsys):
    text = "```json\n" + first_complete_second_cut()
    code, record, out, err = cut_run(http, text, capsys)
    assert code == 0 and len(record["review"]["comments"]) == 1
    assert "1 complete candidate(s) kept" in out


def test_D_complete_json_at_max_tokens_is_posted_and_the_cut_is_logged(http, capsys):
    code, record, out, err = cut_run(http, two_finding_text(), capsys)
    assert code == 0 and len(record["review"]["comments"]) == 2
    assert "::warning::[ai_review] PR #12: LLM output was cut at max_tokens; 2 complete candidate(s) kept" in out


def test_a_salvaged_finding_still_has_to_pass_the_normal_validation(http, capsys):
    bad = json.dumps(finding(line=999), ensure_ascii=False)             # not an added line
    text = '{"findings": [' + bad + ', ' + json.dumps(finding(), ensure_ascii=False) + ', {"path": "x'
    code, record, out, err = cut_run(http, text, capsys)
    assert [c["line"] for c in record["review"]["comments"]] == [11]
    assert "candidates=2 valid=1 posted=1 (dropped: invalid=1" in err


def test_a_normal_answer_is_unchanged_and_logs_no_cut(http, capsys):
    code, record, out, err = cut_run(http, two_finding_text(), capsys, stop_reason="end_turn")
    assert code == 0 and len(record["review"]["comments"]) == 2
    assert "cut at max_tokens" not in err + out and "::warning::" not in out


def test_broken_json_without_a_cut_still_fails_with_exit_1(http, capsys):
    code, record, out, err = cut_run(http, two_finding_text()[:60], capsys, stop_reason="end_turn")
    assert code == 1 and "review" not in record
    assert "not valid JSON" in err and "cut at max_tokens" not in err + out and "::warning::" not in out


# ---- salvage_findings itself -----------------------------------------------------------

@pytest.mark.parametrize("text,expected_count", [
    ('{"findings": [', 0),
    ('{"findings": [{"a": 1}, {"b": 2}]}', 2),
    ('{"findings": [{"a": 1}, {"b": 2', 1),
    ('{"findings": [{"a": 1},\n  {"b": 2},\n  {"c"', 2),
    ('```json\n{"findings": [{"a": 1}, {"b"', 1),
    ('{"findings":[{"a":1},{"b":2},', 2),
    ('{"other": [{"a": 1}]}', 0),
    ('', 0), ('not json at all', 0),
    ('{"findings": [{"a": "has ] and } inside"}, {"b": ', 1),
])
def test_salvage_returns_only_complete_objects(text, expected_count):
    assert len(ar.salvage_findings(text)) == expected_count


def test_salvage_keeps_order_and_content():
    items = ar.salvage_findings('{"findings": [{"n": 1}, {"n": 2}, {"n": 3')
    assert items == [{"n": 1}, {"n": 2}]


def test_salvage_stops_at_the_first_malformed_object():
    assert ar.salvage_findings('{"findings": [{"n": 1}, {oops}, {"n": 3}]}') == [{"n": 1}]


def test_non_object_items_are_salvaged_but_dropped_by_validation(http, capsys):
    code, record, out, err = cut_run(http, '{"findings": [42, "text", ' + json.dumps(finding()) + ', {"p', capsys)
    assert len(record["review"]["comments"]) == 1
    assert "candidates=3 valid=1" in err and "invalid=2" in err


# ---- a cut is a warning, not a failure ----------------------------------------------

def test_a_cut_answer_exits_zero_with_a_warning_annotation_on_its_own_line(http, capsys):
    code, record, out, err = cut_run(http, first_complete_second_cut(), capsys)
    assert code == 0
    warnings = [l for l in out.splitlines() if l.startswith("::warning::")]
    assert len(warnings) == 1 and "error" not in out.lower().replace("::warning::", "")
    assert "::error" not in out + err


def test_the_warning_has_counts_only(http, capsys):
    text = first_complete_second_cut().replace("SQL 문자열 결합", "SECRET_TITLE_TEXT")
    code, record, out, err = cut_run(http, text, capsys)
    (warning,) = [l for l in out.splitlines() if l.startswith("::warning::")]
    for leaked in ("src/A.java", "SECRET_TITLE_TEXT", "SELECT", "repo.save"):
        assert leaked not in warning
    assert_no_secrets(out, err)


def test_a_cut_answer_in_dry_run_warns_and_writes_nothing(http, capsys):
    record = {}
    e2e_handler(http, record, llm_text=first_complete_second_cut(), stop_reason="max_tokens")
    assert ar.main(["--repo", REPO, "--pr", "12", "--dry-run"]) == 0
    out, err = capsys.readouterr()
    assert "::warning::" in out and "review" not in record
    assert all(c["method"] == "GET" or "anthropic" in c["url"] for c in http.calls)


@pytest.mark.parametrize("text,stop", [
    ("not json", "end_turn"), ('{"findings": "x" ', "end_turn"), ("[1, 2]", "end_turn"),
    ('{"other": 1}', "end_turn"),
])
def test_every_other_json_problem_still_exits_one(http, capsys, text, stop):
    code, record, out, err = cut_run(http, text, capsys, stop_reason=stop)
    assert code == 1 and "review" not in record and "::warning::" not in out


# ---- when the analysed head is remembered (usage comment head_sha) -----------------------

def head_written(record):
    """The head_sha stored by the run's usage write, or None."""
    for _method, _url, body in record.get("usage_writes", []):
        m = re.search(r'"head_sha":"([0-9a-f]+)"', body)
        if m:
            return m.group(1)
    return None


def test_head_is_recorded_when_the_answer_was_cut(http, capsys):
    code, record, out, err = cut_run(http, first_complete_second_cut(), capsys)
    assert code == 0 and head_written(record) == HEAD


def test_head_is_recorded_when_the_cut_answer_had_no_complete_finding(http, capsys):
    code, record, out, err = cut_run(http, two_finding_text()[:60], capsys)
    assert code == 0 and "review" not in record and head_written(record) == HEAD


def test_head_is_recorded_after_a_normal_answer_as_before(http, capsys):
    code, record, out, err = cut_run(http, two_finding_text(), capsys, stop_reason="end_turn")
    assert head_written(record) == HEAD


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_head_is_not_recorded_when_the_llm_api_fails(http, capsys, status):
    record = {}
    e2e_handler(http, record)
    inner = http.handler
    http.handler = lambda call: (FakeResponse(status, {"error": {"message": "x"}})
                                 if "anthropic" in call["url"] else inner(call))
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 1
    assert head_written(record) is None
    assert "review" not in record


def test_head_is_not_recorded_when_the_llm_request_fails_at_the_network_level(http, capsys):
    import requests
    record = {}
    e2e_handler(http, record)
    inner = http.handler

    def handler(call):
        if "anthropic" in call["url"]:
            raise requests.ConnectionError("down")
        return inner(call)

    http.handler = handler
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 1
    assert head_written(record) is None


def test_head_is_not_recorded_when_posting_the_review_fails(http, capsys):
    record = {}
    e2e_handler(http, record)
    inner = http.handler
    http.handler = lambda call: (FakeResponse(500, {"message": "boom"})
                                 if call["method"] == "POST" and call["url"].endswith("/pulls/12/reviews")
                                 else inner(call))
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 1
    assert head_written(record) is None                 # nothing was posted, so a rerun must analyse again


def test_non_truncation_json_errors_do_not_record_the_head(http, capsys):
    code, record, out, err = cut_run(http, "not json", capsys, stop_reason="end_turn")
    assert code == 1 and head_written(record) is None


def test_the_tokens_of_a_failed_run_are_still_counted_without_a_head(http, capsys):
    code, record, out, err = cut_run(http, "not json", capsys, stop_reason="end_turn")
    (_, _, body), = record["usage_writes"]
    assert '"calls":1' in body and '"input_tokens":3' in body and "head_sha" not in body


# ---- extra exclusions from config/llm.yml (diff_exclude_extra_globs) ------------------

def config_file(monkeypatch, tmp_path, text):
    path = tmp_path / "llm.yml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_PATH", path)


SQL_PATCH = "@@ -0,0 +1,2 @@\n+SQL_REVIEW_MARKER_1\n+SQL_REVIEW_MARKER_2"


def test_extra_excluded_files_are_not_in_the_review_prompt_or_the_validation(env, monkeypatch, tmp_path, capsys):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: ['db/*']\n")
    env.files = FILES + [file("db/V1.sql", SQL_PATCH)]
    env.llm_result = {"findings": [
        finding(),
        finding(path="db/V1.sql", line=1, evidence="SQL_REVIEW_MARKER_1")]}   # the model "saw" nothing of it
    run()
    assert "SQL_REVIEW_MARKER" not in env.llm_calls[0]["user"]
    assert [c["path"] for c in env.created[0]["comments"]] == ["src/A.java"]     # never commentable either
    err = capsys.readouterr().err
    assert "[ai_review] excluded 3 of 5 file(s) from LLM input (extra=1, image=1, lockfile=1)" in err
    assert "db/V1" not in err and "candidates=2 valid=1 posted=1 (dropped: invalid=1" in err


def test_without_the_key_the_same_file_is_reviewed(env):
    env.files = FILES + [file("db/V1.sql", SQL_PATCH)]
    env.llm_result = {"findings": [finding(path="db/V1.sql", line=1, evidence="SQL_REVIEW_MARKER_1")]}
    run()
    assert "SQL_REVIEW_MARKER_1" in env.llm_calls[0]["user"]
    assert [c["path"] for c in env.created[0]["comments"]] == ["db/V1.sql"]


def test_a_bad_extra_glob_setting_is_ignored_with_a_warning_in_ai_review(env, monkeypatch, tmp_path, capsys):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: [1, 2]\n")
    env.files = FILES + [file("db/V1.sql", SQL_PATCH)]
    env.llm_result = {"findings": []}
    run()
    assert "SQL_REVIEW_MARKER_1" in env.llm_calls[0]["user"]
    assert "diff_exclude_extra_globs must be a list" in capsys.readouterr().err


def test_a_pr_of_docs_and_extra_excluded_files_only_is_skipped(env, monkeypatch, tmp_path):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: ['db/*']\n")
    env.files = [file("README.md", "@@ -1 +1,2 @@\n a\n+b"), file("db/V1.sql", SQL_PATCH)]
    run()
    assert nothing_happened(env) and skipped() == ["docs_config_only"]


# ---- skip exemptions from config/llm.yml (skip_exempt_globs) --------------------------

YAML_PATCH = "@@ -1,2 +1,3 @@\n a\n+SERVER_PORT_9090_MARKER\n b"


def yaml_only(env):
    env.files = [file("src/main/resources/application.yaml", YAML_PATCH)]


def test_application_yaml_only_pr_is_skipped_by_default(env, capsys):
    yaml_only(env)
    run()
    assert nothing_happened(env) and skipped() == ["docs_config_only"]
    assert "application.yaml" not in capsys.readouterr().err


def test_application_yaml_only_pr_is_reviewed_when_exempted(env, monkeypatch, tmp_path):
    config_file(monkeypatch, tmp_path, "skip_exempt_globs: ['*application*.yaml']\n")
    yaml_only(env)
    env.llm_result = {"findings": []}
    run()
    assert len(env.llm_calls) == 1 and "SERVER_PORT_9090_MARKER" in env.llm_calls[0]["user"]
    assert skipped() == []


def test_a_bad_exemption_setting_warns_and_the_default_skip_applies_in_ai_review(env, monkeypatch, tmp_path, capsys):
    config_file(monkeypatch, tmp_path, "skip_exempt_globs: 5\n")
    yaml_only(env)
    run()
    assert nothing_happened(env)
    assert "skip_exempt_globs must be a list of non-empty strings; ignoring it" in capsys.readouterr().err


def test_an_exempt_file_is_not_excluded_from_the_prompt_just_because_of_its_name(env, monkeypatch, tmp_path):
    """skip_exempt only decides about skipping; it never adds a file to the exclusions."""
    config_file(monkeypatch, tmp_path, "skip_exempt_globs: ['*application*.yaml']\n")
    env.files = FILES + [file("src/main/resources/application.yaml", YAML_PATCH)]
    env.llm_result = {"findings": []}
    run()
    assert "SERVER_PORT_9090_MARKER" in env.llm_calls[0]["user"]


# ---- no diff left after the exclusions: no LLM call -----------------------------------

def p_file(name):
    return file(name, "@@ -1,2 +1,3 @@\n a\n+AI_MARKER\n b")


AI_NO_DIFF_CASES = [
    ("builtin-excluded-only", [p_file("yarn.lock"), p_file("logo.png")], ""),
    ("extra-excluded-only", [p_file("db/V1.sql"), p_file("legacy/a.py")],
     "diff_exclude_extra_globs: ['db/*', 'legacy/*']\n"),
    ("exempt-and-extra-excluded", [p_file("src/main/resources/application.yaml")],
     "skip_exempt_globs: ['*application*.yaml']\ndiff_exclude_extra_globs: ['*application*.yaml']\n"),
    ("mixed-builtin-and-extra", [p_file("yarn.lock"), p_file("db/V1.sql")],
     "diff_exclude_extra_globs: ['db/*']\n"),
]


@pytest.mark.parametrize("case", AI_NO_DIFF_CASES, ids=[c[0] for c in AI_NO_DIFF_CASES])
def test_no_llm_call_when_every_file_is_excluded(env, monkeypatch, tmp_path, case):
    _, files, config = case
    config_file(monkeypatch, tmp_path, config)
    env.files = files
    run()
    assert nothing_happened(env) and env.log == ["get_pr", "comments"][:1] + env.log[1:]
    assert skipped() == ["no_reviewable_diff"]


def test_files_that_remain_but_have_no_added_line_keep_their_own_reason(env):
    env.files = [file("src/D.java", "@@ -1,2 +1,1 @@\n-a\n b")]      # a deletion-only change
    run()
    assert nothing_happened(env) and skipped() == ["no_reviewable_lines"]


def test_the_no_diff_skip_logs_counts_only(env, monkeypatch, tmp_path, capsys):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: ['secretdir/*']\n")
    env.files = [p_file("secretdir/Hidden.java"), p_file("yarn.lock")]
    run()
    out, err = capsys.readouterr()
    assert "[ai_review] LLM call skipped: no_reviewable_diff" in err
    assert err.count("excluded 2 of 2 file(s) from LLM input (extra=1, lockfile=1)") == 1
    for text in (out, err):
        assert "secretdir" not in text and "Hidden" not in text and "yarn.lock" not in text


def test_nothing_is_written_when_no_diff_is_left(env, monkeypatch, tmp_path):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: ['db/*']\n")
    env.files = [p_file("db/V1.sql")]
    run()
    assert env.created == [] and env.llm_calls == [] and "llm" not in env.log


def test_the_no_diff_reason_reaches_the_usage_comment(http, capsys):
    record = {}
    e2e_handler(http, record)
    inner = http.handler
    http.handler = lambda call: (FakeResponse(200, [{
        "filename": "yarn.lock", "status": "modified", "additions": 1, "deletions": 0,
        "patch": "@@ -1 +1,2 @@\n a\n+b"}]) if call["url"].endswith("/pulls/12/files") else inner(call))
    assert ar.main(["--repo", REPO, "--pr", "12"]) == 0
    assert not any("anthropic" in c["url"] for c in http.calls)
    (_, _, body), = record["usage_writes"]
    assert '"no_reviewable_diff":1' in body and '"calls":0' in body and '"skipped":1' in body


def test_the_exclusion_count_is_logged_once_when_some_files_remain(env, monkeypatch, tmp_path, capsys):
    config_file(monkeypatch, tmp_path, "diff_exclude_extra_globs: ['db/*']\n")
    env.files = [p_file("db/V1.sql"), file("src/A.java", "@@ -1,2 +1,3 @@\n a\n+KEPT\n b")]
    run()
    err = capsys.readouterr().err
    assert err.count("excluded 1 of 2 file(s) from LLM input (extra=1)") == 1
