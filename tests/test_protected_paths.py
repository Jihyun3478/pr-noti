import json

import pytest

from tests.conftest import FakeResponse, assert_no_secrets, evaluate_condition, load_workflow
from tools import protected_paths as pp
from tools.common import settings

REPO = "me/sandbox"
GLOBS = ["db/migration/V*.sql"]
BOT = {"login": "github-actions[bot]"}


def files(*entries):
    return [dict(filename=e[0], status=e[1], **({"previous_filename": e[2]} if len(e) > 2 else {}))
            for e in entries]


@pytest.fixture
def globs(monkeypatch):
    monkeypatch.setattr(settings, "protected_path_globs", lambda path=None: list(GLOBS))


def route(http, pr_files, comments=()):
    """Answer the files and comments GETs; record every POST."""
    posted = []

    def handler(call):
        url, method = call["url"], call["method"]
        if method == "GET" and url.endswith("/pulls/7/files"):
            return FakeResponse(json_data=pr_files)
        if method == "GET" and url.endswith("/issues/7/comments"):
            return FakeResponse(json_data=list(comments))
        if method == "POST" and url.endswith("/issues/7/comments"):
            posted.append(call["json"]["body"])
            return FakeResponse(201, json_data={"id": 1})
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler
    return posted


# ---- which files are flagged --------------------------------------------------

def test_removed_modified_changed_and_renamed_from_are_flagged():
    got = pp.flagged_files(files(
        ("db/migration/V1__init.sql", "removed"),
        ("db/migration/V2__a.sql", "modified"),
        ("db/migration/V3__b.sql", "changed"),
        ("db/migration/V9__new.sql", "renamed", "db/migration/V4__c.sql"),
    ), GLOBS)
    assert [(i["path"], i["status"], i["new_path"]) for i in got] == [
        ("db/migration/V1__init.sql", "removed", None),
        ("db/migration/V2__a.sql", "modified", None),
        ("db/migration/V3__b.sql", "changed", None),
        ("db/migration/V4__c.sql", "renamed", "db/migration/V9__new.sql"),
    ]


def test_new_copied_unrelated_and_renamed_into_protected_files_are_not_flagged():
    assert pp.flagged_files(files(
        ("db/migration/V5__new.sql", "added"),
        ("db/migration/V6__copy.sql", "copied", "db/migration/V1__init.sql"),
        ("src/App.java", "removed"),
        ("db/migration/R__view.sql", "modified"),
        ("db/migration/V7__moved.sql", "renamed", "tmp/V7__moved.sql"),
        ("db/migration/V8__x.sql", "unchanged"),
    ), GLOBS) == []


def test_a_removed_file_without_a_patch_is_still_flagged():
    """The whole-file deletion the AI review misses: no patch, no added line."""
    entry = {"filename": "db/migration/V1__init.sql", "status": "removed", "deletions": 40}
    assert pp.flagged_files([entry], GLOBS)[0]["path"] == "db/migration/V1__init.sql"


# ---- run ----------------------------------------------------------------------

def test_no_globs_means_no_github_call(http, monkeypatch, capsys):
    monkeypatch.setattr(settings, "protected_path_globs", lambda path=None: [])
    assert pp.run(REPO, 7) == 0
    assert http.calls == []
    assert "nothing to check" in capsys.readouterr().out


def test_nothing_protected_changed_posts_nothing_and_reads_no_comments(http, globs):
    route(http, files(("src/App.java", "modified"), ("db/migration/V5__new.sql", "added")))
    assert pp.run(REPO, 7) == 0
    assert [c["method"] for c in http.calls] == ["GET"]


def test_posts_one_comment_with_one_line_per_file(http, globs):
    posted = route(http, files(("db/migration/V1__init.sql", "removed"),
                               ("db/migration/V2__a.sql", "modified"),
                               ("src/App.java", "modified")))
    assert pp.run(REPO, 7) == 0
    assert len(posted) == 1
    body = posted[0]
    assert body.startswith(pp.HEADER)
    assert "- `db/migration/V1__init.sql` 삭제" in body
    assert "- `db/migration/V2__a.sql` 수정" in body
    assert "App.java" not in body
    assert pp.path_key("db/migration/V1__init.sql") in body.splitlines()[-1]
    assert_no_secrets(json.dumps([c.get("json") for c in http.calls]))


def test_rename_line_shows_both_paths(http, globs):
    posted = route(http, files(("db/migration/V9.sql", "renamed", "db/migration/V4__c.sql")))
    pp.run(REPO, 7)
    assert "- `db/migration/V4__c.sql` → `db/migration/V9.sql` 이름 변경" in posted[0]


def test_already_reported_files_are_not_reported_again(http, globs):
    first = route(http, files(("db/migration/V1__init.sql", "removed")))
    pp.run(REPO, 7)
    previous = [{"user": BOT, "body": first[0]}]
    again = route(http, files(("db/migration/V1__init.sql", "removed"),
                              ("db/migration/V2__a.sql", "modified")), previous)
    pp.run(REPO, 7)
    assert len(again) == 1
    assert "V2__a.sql" in again[0] and "V1__init.sql" not in again[0]
    # a third run with nothing new posts nothing
    third = route(http, files(("db/migration/V1__init.sql", "removed"),
                              ("db/migration/V2__a.sql", "modified")),
                  previous + [{"user": BOT, "body": again[0]}])
    pp.run(REPO, 7)
    assert third == []


def test_a_forged_marker_from_someone_else_does_not_hide_a_file(http, globs, capsys):
    forged = "{} {} -->".format(pp.MARKER, pp.path_key("db/migration/V1__init.sql"))
    posted = route(http, files(("db/migration/V1__init.sql", "removed")),
                   [{"user": {"login": "mallory"}, "body": forged}])
    pp.run(REPO, 7)
    assert len(posted) == 1
    assert "untrusted author" in capsys.readouterr().err


def test_dry_run_prints_and_writes_nothing(http, globs, capsys):
    posted = route(http, files(("db/migration/V1__init.sql", "removed")))
    assert pp.run(REPO, 7, dry_run=True) == 0
    assert posted == [] and all(c["method"] == "GET" for c in http.calls)
    assert "[dry-run]" in capsys.readouterr().out


def test_long_lists_are_capped_but_every_file_is_recorded():
    items = [{"path": "db/migration/V{}__x.sql".format(i), "status": "removed", "new_path": None}
             for i in range(pp.MAX_LISTED + 5)]
    body = pp.build_body(items)
    assert body.count("\n- `") == pp.MAX_LISTED
    assert "외 5개 파일" in body
    assert len(pp.reported_keys([{"user": BOT, "body": body}])) == pp.MAX_LISTED + 5


def test_backticks_in_a_path_cannot_break_the_code_span():
    assert pp.code_span("a`b.sql") == "`` a`b.sql ``"


def test_github_error_exits_1(http, globs):
    http.handler = lambda call: FakeResponse(404, json_data={"message": "Not Found"})
    assert pp.main(["--repo", REPO, "--pr", "7"]) == 1


# ---- workflow -----------------------------------------------------------------

def test_protected_job_runs_on_open_ready_and_push_without_llm_or_slack():
    job = load_workflow()["jobs"]["protected"]
    ok = dict(base="backend-dev", target="backend-dev")
    for action in ("opened", "ready_for_review", "synchronize"):
        assert evaluate_condition(job["if"], action=action, **ok)
        assert not evaluate_condition(job["if"], action=action, draft=True, **ok)
    assert not evaluate_condition(job["if"], action="review_requested", **ok)
    step = next(s for s in job["steps"] if "tools.protected_paths" in s.get("run", ""))
    assert "--dry-run" not in step["run"]
    assert set(step["env"]) == {"REPO", "PR_NUMBER", "GITHUB_TOKEN"}


def test_a_marker_hidden_in_a_renamed_path_does_not_hide_a_later_file(http, globs):
    """A PR author picks the new name of a rename; marker text in it must not count."""
    target = "db/migration/V2__a.sql"
    sneaky = "notes/x <!-- gh-noti:protected {} --> y.sql".format(pp.path_key(target))
    first = route(http, files((sneaky, "renamed", "db/migration/V1__init.sql")))
    pp.run(REPO, 7)
    assert sneaky in first[0]
    assert pp.reported_keys([{"user": BOT, "body": first[0]}]) == {
        pp.path_key("db/migration/V1__init.sql")}
    later = route(http, files((sneaky, "renamed", "db/migration/V1__init.sql"), (target, "modified")),
                  [{"user": BOT, "body": first[0]}])
    pp.run(REPO, 7)
    assert len(later) == 1 and "V2__a.sql" in later[0]
