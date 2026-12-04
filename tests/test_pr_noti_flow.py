"""How the pr-noti jobs behave together.

On `synchronize`, the `summary` and `commits` jobs start at the same time (jobs of one
workflow run are parallel). These tests pin why that is safe:

- `summary` writes state only when there is NO thread yet; `commits` writes state only when
  a thread already EXISTS. The two writes are mutually exclusive, so they cannot overwrite
  each other, and `summary` creates the thread exactly once.
- If `commits` reads the state before `summary` has written it, it skips: nothing is lost,
  because the summary already covers the head it saw and `last_sha` is set to that head.
- Different workflow runs of one PR never overlap (concurrency group, no cancel). GitHub
  keeps one pending run per group, so a queued `opened` run can be replaced by a later
  `synchronize` run; `summary` also running on `synchronize` makes that harmless.
"""

import re

import pytest

from tests.conftest import load_workflow
from tools import pr_commits, pr_summary
from tools.common import github, llm, slack

REPO = "me/sandbox"
CHANNEL = "C1"
H0, H1, H2 = "0" * 40, "1" * 40, "2" * 40

GOOD_LLM = {"what_changed": "변경", "why": "", "review_focus": []}


# ---- workflow structure -------------------------------------------------

def evaluate(condition, action, draft):
    """Evaluate a job `if:` made only of action comparisons, !draft, && and ||."""
    expr = " ".join(condition.split())
    expr = re.sub(r"github\.event\.action == '(\w+)'",
                  lambda m: str(action == m.group(1)), expr)
    expr = expr.replace("!github.event.pull_request.draft", "(not draft)")
    expr = expr.replace("||", " or ").replace("&&", " and ")
    assert re.fullmatch(r"(True|False|and|or|not|draft|\(|\)|\s)+", expr), expr  # nothing else
    return eval(expr, {"__builtins__": {}}, {"draft": draft})


def jobs_started(action, draft=False):
    jobs = load_workflow()["jobs"]
    return {name for name, job in jobs.items() if evaluate(job["if"], action, draft)}


@pytest.mark.parametrize("action,draft,expected", [
    ("opened", False, {"summary", "ai-review"}),
    ("opened", True, set()),
    ("ready_for_review", False, {"summary", "ai-review"}),
    ("synchronize", False, {"summary", "commits"}),  # both start together
    ("synchronize", True, set()),
    ("review_requested", False, {"followup"}),
    ("review_requested", True, {"followup"}),
])
def test_which_jobs_start_for_each_event(action, draft, expected):
    assert jobs_started(action, draft) == expected


def test_opened_then_immediate_push_is_covered_even_if_the_opened_run_is_replaced():
    """GitHub keeps one pending run per group: a queued `opened` run can be replaced by the
    `synchronize` run of the next push. That run must be able to create the thread itself."""
    wf = load_workflow()
    assert "synchronize" in wf["on"]["pull_request"]["types"]
    # runs of one PR queue up one after another and are never cancelled mid-run ...
    assert wf["concurrency"] == {
        "group": "pr-noti-${{ github.event.pull_request.number }}",
        "cancel-in-progress": False,
    }
    # ... and the surviving synchronize run starts `summary` (thread creation) and `commits`.
    assert {"summary", "commits"} <= jobs_started("synchronize")
    # tools.pr_summary is the idempotency guard: with a thread it exits before doing any work
    # (see test_extra_summary_run_is_a_noop_when_a_thread_exists below).


def test_summary_and_commits_jobs_are_independent_and_use_distinct_modules():
    jobs = load_workflow()["jobs"]
    assert "needs" not in jobs["summary"] and "needs" not in jobs["commits"]
    assert any("tools.pr_summary" in s.get("run", "") for s in jobs["summary"]["steps"])
    assert any("tools.pr_commits" in s.get("run", "") for s in jobs["commits"]["steps"])


# ---- in-memory simulation of both jobs ----------------------------------

class Flow:
    """Real pr_summary.run / pr_commits.run against one in-memory PR; only I/O is stubbed.

    `hooks` lets a test run the other job at an exact point inside a job, which models the
    two jobs interleaving.
    """

    def __init__(self, monkeypatch, chain, state=None):
        self.chain = chain              # commit SHAs, oldest first; the last one is the head
        self.head = chain[-1]
        self.state = dict(state or {})
        self.posts = []                 # {"job", "thread_ts"}
        self.writes = []                # {"job", "keys"}
        self.llm_calls = 0
        self.hooks = {}
        self.ran = []
        self.jobs = []
        monkeypatch.setattr(github, "get_pr", self._get_pr)
        monkeypatch.setattr(github, "get_state", self._get_state)
        monkeypatch.setattr(github, "set_state", self._set_state)
        monkeypatch.setattr(github, "list_pr_files", lambda r, p: [
            {"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"}])
        monkeypatch.setattr(github, "compare", self._compare)
        monkeypatch.setattr(github, "list_commits", lambda r, p: [self._commit(s) for s in self.chain])
        monkeypatch.setattr(llm, "call_json", self._call_json)
        monkeypatch.setattr(slack, "post_message", self._post_message)

    @property
    def job(self):
        return self.jobs[-1]

    def _fire(self, point):
        hook = self.hooks.pop((self.job, point), None)
        if hook:
            hook()

    @staticmethod
    def _commit(sha):
        return {"sha": sha, "commit": {"message": "c " + sha[:1], "author": {"name": "Kim"}}}

    def _get_pr(self, repo, pr):
        result = {
            "number": 12, "title": "t", "body": "b", "draft": False,
            "html_url": "https://github.com/me/sandbox/pull/12",
            "user": {"login": "kim"}, "head": {"sha": self.head},
        }
        self._fire("get_pr")  # after the head was read, before the job continues
        return result

    def _get_state(self, repo, pr):
        return dict(self.state)

    def _set_state(self, repo, pr, **kv):
        self.writes.append({"job": self.job, "keys": set(kv)})
        self.state.update(kv)
        return dict(self.state)

    def _compare(self, repo, base, head):
        commits = self.chain[self.chain.index(base) + 1: self.chain.index(head) + 1]
        return {"status": "ahead", "commits": [self._commit(s) for s in commits]}

    def _call_json(self, *args, **kwargs):
        self.llm_calls += 1
        return GOOD_LLM

    def _post_message(self, channel, text, blocks=None, thread_ts=None, dry_run=False):
        ts = "ts-{}".format(len(self.posts) + 1)
        self.posts.append({"job": self.job, "thread_ts": thread_ts, "ts": ts})
        self._fire("post_message")
        return ts

    def _run(self, name, fn):
        self.jobs.append(name)
        try:
            fn()
        finally:
            self.jobs.pop()
        self.ran.append(name)

    def run_summary(self):
        self._run("summary", lambda: pr_summary.run(REPO, 12, channel=CHANNEL))

    def run_commits(self):
        self._run("commits", lambda: pr_commits.run(REPO, 12))

    @property
    def top_level(self):
        return [p for p in self.posts if p["thread_ts"] is None]

    @property
    def replies(self):
        return [p for p in self.posts if p["thread_ts"] is not None]


def summary_then_commits(f):
    f.run_summary()
    f.run_commits()


def commits_then_summary(f):
    f.run_commits()
    f.run_summary()


def commits_reads_head_then_summary_finishes(f):
    f.hooks[("commits", "get_pr")] = f.run_summary  # summary runs between commits' reads
    f.run_commits()


def commits_runs_while_summary_is_posting(f):
    f.hooks[("summary", "post_message")] = f.run_commits  # commits starts before summary saves state
    f.run_summary()
    if "commits" not in f.ran:  # summary exited early (thread already existed): commits runs normally
        f.run_commits()


ORDERINGS = [summary_then_commits, commits_then_summary,
             commits_reads_head_then_summary_finishes, commits_runs_while_summary_is_posting]
ordering_param = pytest.mark.parametrize("ordering", ORDERINGS, ids=lambda fn: fn.__name__)


@ordering_param
def test_first_push_without_thread_creates_exactly_one_thread(monkeypatch, ordering):
    """The `opened` run was replaced: no state exists when the synchronize run starts."""
    f = Flow(monkeypatch, [H0, H1])
    ordering(f)

    assert len(f.top_level) == 1 and f.replies == []
    assert f.state["thread_ts"] == f.top_level[0]["ts"]
    assert f.state["last_sha"] == H1
    assert [w["job"] for w in f.writes] == ["summary"]  # commits never wrote
    assert f.llm_calls == 1


@ordering_param
def test_push_to_pr_with_thread_replies_once_and_summary_does_nothing(monkeypatch, ordering):
    f = Flow(monkeypatch, [H0, H1, H2],
             state={"channel": CHANNEL, "thread_ts": "ts-0", "last_sha": H0})
    ordering(f)

    assert f.top_level == [] and len(f.replies) == 1
    assert f.replies[0]["job"] == "commits" and f.replies[0]["thread_ts"] == "ts-0"
    assert f.state["thread_ts"] == "ts-0" and f.state["last_sha"] == H2
    assert [w["job"] for w in f.writes] == ["commits"]  # summary never wrote
    assert f.llm_calls == 0  # the extra summary run exited before any LLM call


def test_extra_summary_run_is_a_noop_when_a_thread_exists(monkeypatch):
    f = Flow(monkeypatch, [H0, H1], state={"channel": CHANNEL, "thread_ts": "ts-0", "last_sha": H0})
    f.run_summary()
    f.run_summary()
    assert f.posts == [] and f.writes == [] and f.llm_calls == 0


def test_opened_then_immediate_push_sequence_posts_one_summary_and_one_reply(monkeypatch):
    """Run 1 (opened) saw head H0. Run 2 (synchronize, queued behind it) sees H1."""
    f = Flow(monkeypatch, [H0])
    f.run_summary()                       # opened run: summary only
    f.chain.append(H1)
    f.head = H1
    summary_then_commits(f)               # synchronize run: summary (no-op) + commits

    assert len(f.top_level) == 1 and len(f.replies) == 1
    assert f.state["last_sha"] == H1
    assert f.llm_calls == 1


def test_push_landing_before_the_opened_run_reads_the_head_causes_no_duplicate(monkeypatch):
    """The summary already covers H1, so the queued synchronize run has nothing to announce."""
    f = Flow(monkeypatch, [H0, H1])
    f.run_summary()                       # opened run, but it read head H1
    summary_then_commits(f)               # synchronize run for that same push

    assert len(f.top_level) == 1 and f.replies == []
    assert f.state["last_sha"] == H1


def test_opened_run_replaced_then_two_quick_pushes_still_end_consistent(monkeypatch):
    """opened is replaced by push 1, which is replaced by push 2: only the last run executes."""
    f = Flow(monkeypatch, [H0, H1, H2])
    commits_runs_while_summary_is_posting(f)  # the one surviving synchronize run, head H2

    assert len(f.top_level) == 1 and f.replies == []
    assert f.state["last_sha"] == H2
    f.chain.append("3" * 40)
    f.head = f.chain[-1]
    summary_then_commits(f)               # a later push announces exactly the new commit
    assert len(f.replies) == 1 and f.state["last_sha"] == f.head


def test_push_between_the_jobs_reads_is_announced_by_its_own_run(monkeypatch):
    """A push lands after both jobs of run 1 read the head: run 2 announces it, once."""
    f = Flow(monkeypatch, [H0, H1])
    f.hooks[("commits", "get_pr")] = f.run_summary
    f.run_commits()
    assert f.state["last_sha"] == H1 and f.replies == []

    f.chain.append(H2)
    f.head = H2
    summary_then_commits(f)
    assert len(f.top_level) == 1 and len(f.replies) == 1
    assert f.state["last_sha"] == H2
