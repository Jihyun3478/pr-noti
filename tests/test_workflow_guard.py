"""Every job of every workflow runs only for the branch in the repository variable
TARGET_BASE_BRANCH, and not at all while that variable is empty or unset."""

import itertools
import re

import pytest

from tests.conftest import WORKFLOW_DIR, evaluate_condition, load_workflow, workflow_files

TARGET = "backend-dev"
ACTIONS = ["opened", "ready_for_review", "synchronize", "review_requested", "closed", ""]
BASES = ["backend-dev", "frontend-dev", "main", ""]
REFS = ["refs/heads/backend-dev", "refs/heads/frontend-dev", "refs/heads/main", "refs/tags/backend-dev",
        "refs/heads/", ""]
FILES = [f.name for f in workflow_files()]


def all_jobs():
    return [(name, job_id, job) for name in FILES
            for job_id, job in load_workflow(name)["jobs"].items()]


def starts(job, target, **context):
    return evaluate_condition(job["if"], target=target, **context)


def contexts():
    for action, draft, base, ref in itertools.product(ACTIONS, (False, True), BASES, REFS):
        yield {"action": action, "draft": draft, "base": base, "ref": ref}


def test_the_expected_workflow_files_are_covered():
    assert set(FILES) == {"pr-noti.yml", "notify-push.yml", "weekly-metrics.yml"}


@pytest.mark.parametrize("name,job_id,job", all_jobs(), ids=lambda v: v if isinstance(v, str) else "")
def test_every_job_has_an_if_that_checks_the_variable_is_not_empty(name, job_id, job):
    assert "if" in job, "{}:{} has no job-level if".format(name, job_id)
    assert "vars.TARGET_BASE_BRANCH != ''" in " ".join(job["if"].split())


@pytest.mark.parametrize("target", ["", None])
@pytest.mark.parametrize("name,job_id,job", all_jobs(), ids=lambda v: v if isinstance(v, str) else "")
def test_nothing_starts_while_the_variable_is_empty_or_unset(name, job_id, job, target):
    for context in contexts():
        # an unset variable reads as an empty string in expressions
        assert not starts(job, target or "", **context), (name, job_id, context)


def test_pr_noti_jobs_need_the_prs_base_branch_to_equal_the_variable():
    wf = load_workflow("pr-noti.yml")
    assert set(wf["jobs"]) == {"summary", "commits", "followup", "ai-review", "protected"}
    for job_id, job in wf["jobs"].items():
        assert "github.event.pull_request.base.ref == vars.TARGET_BASE_BRANCH" in " ".join(job["if"].split())
        for context in contexts():
            if context["base"] != TARGET:
                assert not starts(job, TARGET, **context), (job_id, context)
    for job_id, job in wf["jobs"].items():                    # and it still starts for the target
        assert any(starts(job, TARGET, **{**c, "base": TARGET}) for c in contexts()), job_id


@pytest.mark.parametrize("target,base,expected", [
    ("main", "main", {"summary", "ai-review", "protected"}),  # sandbox
    ("backend-dev", "backend-dev", {"summary", "ai-review", "protected"}),  # team repo
    ("backend-dev", "frontend-dev", set()),
    ("backend-dev", "main", set()),
])
def test_opened_pr_starts_jobs_only_for_the_configured_base(target, base, expected):
    jobs = load_workflow("pr-noti.yml")["jobs"]
    started = {j for j, job in jobs.items()
               if evaluate_condition(job["if"], action="opened", draft=False, base=base, target=target)}
    assert started == expected


def test_notify_push_runs_only_for_a_push_to_the_exact_target_branch():
    job = load_workflow("notify-push.yml")["jobs"]["notify"]
    assert starts(job, TARGET, ref="refs/heads/backend-dev")
    for ref in ("refs/heads/frontend-dev", "refs/heads/main", "refs/heads/backend-dev-2",
                "refs/heads/feature/backend-dev", "refs/tags/backend-dev", "backend-dev", ""):
        assert not starts(job, TARGET, ref=ref), ref
    assert starts(job, "main", ref="refs/heads/main")          # sandbox


def test_notify_push_has_no_hard_coded_branch_in_its_trigger():
    wf = load_workflow("notify-push.yml")
    assert wf["on"] == {"push": {"branches": ["**"]}}


def test_weekly_metrics_reports_the_variable_branch_instead_of_a_hard_coded_one():
    wf = load_workflow("weekly-metrics.yml")
    step = next(s for s in wf["jobs"]["report"]["steps"] if "tools.weekly_metrics" in s.get("run", ""))
    assert step["env"]["TARGET_BASE_BRANCH"] == "${{ vars.TARGET_BASE_BRANCH }}"
    assert '--base "$TARGET_BASE_BRANCH"' in step["run"]


@pytest.mark.parametrize("name", FILES)
def test_no_workflow_hard_codes_a_branch_name(name):
    code = "\n".join(line.split("#", 1)[0] for line in (WORKFLOW_DIR / name).read_text().splitlines())
    assert not re.search(r"\b(main|master|backend-dev|frontend-dev)\b", code)


def test_the_condition_evaluator_rejects_unknown_syntax():
    with pytest.raises(AssertionError):
        evaluate_condition("github.actor == 'x'", target="a")
