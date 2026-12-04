import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from tests.conftest import FakeResponse, assert_no_secrets
from tools import weekly_metrics as wm
from tools.common import github, llm
from tools.common.github import GitHubError

REPO = "me/sandbox"
ORIGIN = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)


def at(hours):
    return (ORIGIN + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number=1, created=0, merged=100, updated=None, author="dev", base="backend-dev"):
    return {"number": number, "user": {"login": author}, "created_at": at(created),
            "merged_at": at(merged) if merged is not None else None,
            "updated_at": at(updated if updated is not None else (merged or created)),
            "base": {"ref": base}}


def reviewed(login, hours, typ="User", state="commented"):
    return {"event": "reviewed", "user": {"login": login, "type": typ}, "submitted_at": at(hours),
            "state": state}


def requested(login, hours):
    return {"event": "review_requested", "created_at": at(hours),
            "requested_reviewer": {"login": login, "type": "User"}}


def committed(hours, parents=1):
    return {"event": "committed", "sha": "s{}".format(hours), "committer": {"date": at(hours)},
            "author": {"date": at(hours - 50)}, "parents": [{"sha": "p"}] * parents}


def ready(hours):
    return {"event": "ready_for_review", "created_at": at(hours)}


def analyze(events, **pr_kwargs):
    return wm.analyze_pr(pr(**pr_kwargs), events)


# ---- dates --------------------------------------------------------------

def test_dates_are_kst_since_inclusive_until_inclusive_to_end_of_day():
    since, until = wm.resolve_range("2026-08-05", "2026-11-23")
    assert since == datetime(2026, 8, 4, 15, 0, tzinfo=timezone.utc)      # 00:00 KST
    assert until == datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)    # 24:00 KST of the 23rd


def test_default_range_is_the_last_seven_days():
    now = datetime(2026, 9, 7, 0, 0, tzinfo=timezone.utc)
    since, until = wm.resolve_range(None, None, now)
    assert until == now and since == now - timedelta(days=7)


@pytest.mark.parametrize("since,until", [("2026-09-02", "2026-09-01"), ("2026-09-xx", None)])
def test_bad_ranges_are_rejected(since, until):
    with pytest.raises(ValueError):
        wm.resolve_range(since, until)


# ---- selecting PRs ------------------------------------------------------

class PullsHTTP:
    def __init__(self, http, pages):
        self.pages, self.requested = pages, []
        http.handler = self.handle

    def handle(self, call):
        assert call["method"] == "GET"
        self.requested.append(call)
        index = len(self.requested) - 1
        links = {"next": {"url": "https://api.github.com/repos/me/sandbox/pulls?page={}".format(index + 2)}} \
            if index + 1 < len(self.pages) else {}
        return FakeResponse(200, self.pages[index], links=links)


SINCE, UNTIL = ORIGIN, ORIGIN + timedelta(days=7)


def test_only_prs_merged_into_the_requested_base_are_selected(http):
    PullsHTTP(http, [[pr(1, base="backend-dev"), pr(2, base="frontend-dev"), pr(3, base="main")]])
    found = wm.fetch_merged_prs(REPO, "backend-dev", SINCE, UNTIL)
    assert [p["number"] for p in found] == [1]
    params = http.calls[0]["params"]
    assert params["base"] == "backend-dev" and params["state"] == "closed"


def test_closed_but_unmerged_prs_are_excluded(http):
    PullsHTTP(http, [[pr(1, merged=None, updated=50), pr(2, merged=60)]])
    assert [p["number"] for p in wm.fetch_merged_prs(REPO, "backend-dev", SINCE, UNTIL)] == [2]


def test_merge_time_window_is_since_inclusive_until_exclusive(http):
    start, end = 0, 7 * 24
    PullsHTTP(http, [[pr(1, merged=end), pr(2, merged=end - 1), pr(3, merged=start), pr(4, merged=start - 1, updated=start)]])
    assert [p["number"] for p in wm.fetch_merged_prs(REPO, "backend-dev", SINCE, UNTIL)] == [2, 3]


def test_paging_stops_at_the_first_pr_last_updated_before_the_period(http):
    pages = PullsHTTP(http, [[pr(1, merged=50)], [pr(2, merged=-500, updated=-400)], [pr(3, merged=40)]])
    assert [p["number"] for p in wm.fetch_merged_prs(REPO, "backend-dev", SINCE, UNTIL)] == [1]
    assert len(pages.requested) == 2          # page 3 was never requested


def test_paging_continues_through_pages_inside_the_period(http):
    PullsHTTP(http, [[pr(1, merged=50)], [pr(2, merged=40)]])
    assert [p["number"] for p in wm.fetch_merged_prs(REPO, "backend-dev", SINCE, UNTIL)] == [1, 2]


# ---- per-PR analysis ----------------------------------------------------

def test_first_review_hours_runs_from_pr_creation_to_the_first_human_review():
    a = analyze([reviewed("kim", 5), reviewed("lee", 9)], created=2)
    assert a["first_review_hours"] == pytest.approx(3.0)


def test_last_ready_for_review_moves_the_start():
    a = analyze([ready(10), reviewed("kim", 11)], created=0)
    assert a["first_review_hours"] == pytest.approx(1.0)


def test_review_submitted_while_still_draft_does_not_count():
    a = analyze([reviewed("kim", 3), ready(10), reviewed("lee", 12)], created=0)
    assert a["first_review_hours"] == pytest.approx(2.0)


@pytest.mark.parametrize("user", [
    {"login": "coderabbitai[bot]", "type": "Bot"},
    {"login": "coderabbitai", "type": "User"},
    {"login": "github-actions[bot]", "type": "Bot"},
    {"login": "some-app[bot]", "type": "User"},
    {"login": "robot", "type": "Bot"},
])
def test_bot_reviews_are_not_human_reviews(user):
    a = analyze([{"event": "reviewed", "user": user, "submitted_at": at(1)}])
    assert a["first_review_hours"] is None


def test_authors_own_review_replies_are_not_human_reviews():
    a = analyze([reviewed("Dev", 1), reviewed("kim", 4)], author="dev")
    assert a["first_review_hours"] == pytest.approx(4.0)


def test_pr_without_any_timeline_events_has_no_data_and_does_not_crash():
    a = analyze([])
    assert a == {"number": 1, "human_reviews": 0, "first_review_hours": None, "rounds": 0,
                 "round_hours": [], "request_hours": [], "request_unanswered": 0}


def test_events_with_missing_fields_are_ignored():
    events = [{"event": "reviewed"}, {"event": "reviewed", "user": None, "submitted_at": at(1)},
              {"event": "reviewed", "user": {"login": None}, "submitted_at": at(1)},
              {"event": "reviewed", "user": {"login": "kim"}, "submitted_at": None},
              {"event": "committed"}, {"event": "review_requested"}, {}]
    a = analyze(events)
    assert a["first_review_hours"] is None and a["human_reviews"] == 0 and a["rounds"] == 0


def test_review_during_draft_is_a_human_review_but_not_the_first_review():
    a = analyze([reviewed("kim", 3), ready(10)], created=0)
    assert a["human_reviews"] == 1 and a["first_review_hours"] is None


# ---- fix rounds (c) and after-fix re-review samples (d) -------------------

def test_a_commit_between_two_reviews_is_one_round_and_one_sample():
    a = analyze([reviewed("kim", 10), committed(12), reviewed("lee", 20)], merged=100)
    assert a["rounds"] == 0 + 1 and a["round_hours"] == [pytest.approx(8.0)]


def test_several_commits_in_one_interval_count_as_one_round_and_the_first_commit_starts_the_sample():
    a = analyze([reviewed("kim", 10), committed(12), committed(15), committed(18), reviewed("kim", 20)])
    assert a["rounds"] == 1 and a["round_hours"] == [pytest.approx(8.0)]


def test_last_review_interval_runs_to_the_merge_time_and_gives_no_sample():
    a = analyze([reviewed("kim", 10), committed(50)], merged=100)
    assert a["rounds"] == 1 and a["round_hours"] == []


def test_each_review_has_its_own_interval():
    events = [reviewed("kim", 10), committed(12), reviewed("lee", 20), committed(25), reviewed("kim", 30),
              committed(60)]
    a = analyze(events, merged=100)
    assert a["rounds"] == 3
    assert a["round_hours"] == [pytest.approx(8.0), pytest.approx(5.0)]     # the 3rd round has no next review


def test_an_interval_without_commits_is_not_a_round():
    a = analyze([reviewed("kim", 10), reviewed("lee", 20), committed(25)], merged=100)
    assert a["rounds"] == 1 and a["round_hours"] == []


def test_commits_before_the_first_review_do_not_count():
    a = analyze([committed(1), committed(5), reviewed("kim", 10)])
    assert a["rounds"] == 0


def test_merge_commits_count_like_any_other_commit():
    a = analyze([reviewed("kim", 10), committed(12, parents=2), reviewed("lee", 20)])
    assert a["rounds"] == 1


def test_interval_boundaries_exclude_the_review_time_and_include_the_next_review_time():
    # the commit at 10 is not "after" review 1; the commit at 20 is inside (10, 20] and is the
    # round's first commit, so the sample is 0h; review 2's own interval (20, 100] is empty
    a = analyze([reviewed("kim", 10), committed(10), reviewed("lee", 20), committed(20)], merged=100)
    assert a["rounds"] == 1 and a["round_hours"] == [pytest.approx(0.0)]
    b = analyze([reviewed("kim", 10), committed(100)], merged=100)           # exactly at merge time
    assert b["rounds"] == 1
    c = analyze([reviewed("kim", 10), committed(101)], merged=100)           # after the merge
    assert c["rounds"] == 0


def test_a_last_review_of_an_unmerged_pr_has_no_interval():
    a = analyze([reviewed("kim", 10), committed(12)], merged=None)
    assert a["rounds"] == 0


def test_bot_and_author_reviews_do_not_split_or_open_intervals():
    events = [reviewed("kim", 10), reviewed("coderabbitai[bot]", 11, typ="Bot"), reviewed("dev", 12),
              committed(15), reviewed("lee", 20)]
    a = analyze(events, author="dev")
    assert a["human_reviews"] == 2 and a["rounds"] == 1 and a["round_hours"] == [pytest.approx(5.0)]


def test_events_are_ordered_by_time_not_by_arrival():
    a = analyze([reviewed("lee", 20), committed(12), reviewed("kim", 10)])
    assert a["rounds"] == 1 and a["round_hours"] == [pytest.approx(8.0)]


def test_a_pr_with_no_review_has_no_rounds_even_with_commits():
    assert analyze([committed(1), committed(2)])["rounds"] == 0


# ---- auxiliary: request response time -------------------------------------

def test_re_request_to_someone_who_already_reviewed_is_timed_to_their_next_review():
    events = [requested("kim", 0), reviewed("kim", 2), requested("kim", 10), reviewed("kim", 11.5)]
    a = analyze(events)
    assert a["request_hours"] == [pytest.approx(1.5)] and a["request_unanswered"] == 0


def test_first_request_is_not_a_re_request():
    assert analyze([requested("kim", 0), reviewed("kim", 2)])["request_hours"] == []


def test_re_request_answered_by_somebody_else_is_unanswered():
    a = analyze([reviewed("kim", 1), requested("kim", 5), reviewed("lee", 6)])
    assert a["request_hours"] == [] and a["request_unanswered"] == 1


def test_team_requests_and_bot_or_author_requests_are_ignored():
    events = [reviewed("kim", 1), {"event": "review_requested", "created_at": at(5),
                                   "requested_team": {"name": "backend"}},
              requested("coderabbitai[bot]", 5), requested("dev", 5)]
    a = analyze(events)
    assert a["request_hours"] == [] and a["request_unanswered"] == 0


# ---- aggregation --------------------------------------------------------

def a(first=None, rounds=0, round_hours=(), human=None, req=(), unanswered=0):
    human = (1 if first is not None or rounds else 0) if human is None else human
    return {"number": 0, "human_reviews": human, "first_review_hours": first, "rounds": rounds,
            "round_hours": list(round_hours), "request_hours": list(req), "request_unanswered": unanswered}


def test_aggregate_computes_medians_counts_ratio_and_average_rounds_over_reviewed_prs():
    m = wm.aggregate([a(1, 2), a(3, 2), a(30, 1), a(24, 5), a(None), a(2, 0, [1, 3], req=[2, 4], unanswered=1)])
    assert m["pr_count"] == 6 and m["reviewed_count"] == 5 and m["unreviewed_count"] == 1
    assert m["first_review_median"] == 3 and m["first_review_n"] == 5
    assert m["over_24h_count"] == 1                       # exactly 24h is not over
    assert m["multi_fix_count"] == 3
    assert m["multi_fix_ratio"] == pytest.approx(3 / 5)
    assert m["avg_rounds"] == pytest.approx(10 / 5)       # (2 + 2 + 1 + 5 + 0) / 5
    assert m["re_review_median"] == 2 and m["re_review_n"] == 2
    assert m["request_median"] == 3 and m["request_n"] == 2 and m["request_unanswered"] == 1


def test_a_pr_reviewed_only_during_draft_counts_in_the_denominator_but_not_in_the_first_review_sample():
    m = wm.aggregate([a(None, 2, human=1), a(2, 0)])
    assert m["reviewed_count"] == 2 and m["first_review_n"] == 1 and m["multi_fix_count"] == 1


def test_median_of_an_even_sample_is_the_mean_of_the_middle_two():
    assert wm.aggregate([a(1), a(2), a(4), a(10)])["first_review_median"] == 3


def test_aggregate_of_nothing_has_no_values_instead_of_errors():
    m = wm.aggregate([])
    assert m["pr_count"] == 0 and m["first_review_median"] is None and m["avg_rounds"] is None
    assert m["multi_fix_ratio"] is None and m["re_review_median"] is None and m["request_median"] is None


def synthetic_baseline_population():
    """52 PRs built to have the expected baseline shape: 8 unreviewed, 44 reviewed, 6 over 24h,
    16 PRs with 2 rounds, avg 53/44 rounds, 42 re-review samples with median 0.95h."""
    prs = [a(None) for _ in range(8)]
    firsts = [1.0] * 22 + [2.0] * 16 + [30.0] * 6                    # median of 44 values = 1.5
    rounds = [2] * 16 + [1] * 21 + [0] * 7
    samples = [0.9] * 21 + [1.0] * 21
    for i in range(44):
        prs.append(a(firsts[i], rounds[i]))
    prs[8]["round_hours"] = samples                                  # all samples on one PR is enough
    return prs


def test_synthetic_population_with_the_baseline_shape_reproduces_every_row():
    metrics = wm.aggregate(synthetic_baseline_population())
    assert metrics["pr_count"] == 52 and metrics["reviewed_count"] == 44
    assert metrics["first_review_median"] == 1.5 and metrics["over_24h_count"] == 6
    assert (metrics["multi_fix_count"], round(metrics["multi_fix_ratio"] * 100)) == (16, 36)
    assert round(metrics["avg_rounds"], 1) == 1.2
    assert metrics["re_review_median"] == pytest.approx(0.95) and metrics["re_review_n"] == 42
    out = comparison(metrics)
    assert "모든 지표가 기준선과 일치" in out and "| X |" not in out


# ---- Slack message ------------------------------------------------------

CONFIG = {"baseline": {"pr_count": 52, "first_review_median_hours": 1.5, "over_24h_count": 6,
                       "multi_fix_count": 16, "multi_fix_percent": 36, "avg_rounds": 1.2,
                       "re_review_median_hours": 0.95},
          "definitions_verified": False}


def message(metrics, config=CONFIG):
    since, until = wm.resolve_range("2026-09-01", "2026-09-07")
    fallback, blocks = wm.build_message(metrics, config, "backend-dev", since, until)
    text = "\n".join(b["text"]["text"] if "text" in b else "\n".join(e["text"] for e in b["elements"])
                     for b in blocks)
    return fallback, blocks, text


def full_metrics(n=6):
    return wm.aggregate([a(1 + i, i % 3, [1.0], req=[2.0]) for i in range(n)])


def test_message_shows_values_next_to_the_baseline():
    _, _, text = message(full_metrics(6))
    assert "기준선 1.50시간" in text and "기준선 6개" in text
    assert "기준선 16개 (36%) · 평균 1.2라운드" in text and "기준선 0.95시간" in text
    assert "2026-09-01 ~ 2026-09-07" in text and "`backend-dev`" in text
    assert "평균 1.0라운드" in text                              # rounds per PR is part of metric c


def test_message_spells_out_every_definition_one_line_each():
    _, blocks, text = message(full_metrics(6))
    for definition in wm.DEFINITIONS:
        assert "• " + definition in text
    assert len(wm.DEFINITIONS) == 6
    assert "라운드" in wm.DEFINITIONS[3] and "머지 커밋 포함" in wm.DEFINITIONS[3]
    assert "첫 커밋" in wm.DEFINITIONS[4] and "기준선과 비교 안 함" in wm.DEFINITIONS[5]


def test_the_request_response_metric_is_shown_as_auxiliary_without_a_baseline():
    _, _, text = message(full_metrics(6))
    line = next(l for l in text.split("\n") if "재요청 응답 시간 (중앙값)" in l and l.startswith("• (보조)"))
    assert "기준선" not in line and "n=6" in line


def test_small_samples_are_marked_and_not_emphasised():
    _, _, text = message(full_metrics(3))
    assert text.count("표본 부족") == 5                       # all five metric lines have n < 5
    assert "*1.00시간*" not in text and "*2.00시간*" not in text
    assert "참고용" in text


def test_sufficient_samples_are_shown_normally():
    _, _, text = message(full_metrics(6))
    assert "표본 부족" not in text and "(n=6," in text


def test_each_metric_is_judged_on_its_own_sample_size():
    m = wm.aggregate([a(1 + i, 0, [1.0] if i < 2 else []) for i in range(6)])
    _, _, text = message(m)
    lines = {line.split(":")[0]: line for line in text.split("\n") if line.startswith("• ")}
    assert "표본 부족" in lines["• 수정 후 재리뷰까지 (중앙값)"]
    assert "표본 부족" not in lines["• 첫 사람 리뷰까지 (중앙값)"]


def test_week_without_merged_prs_says_there_is_no_data():
    _, _, text = message(wm.aggregate([]))
    assert text.count("데이터 없음") == 5 and "머지된 PR 0개" in text


def test_unverified_definitions_carry_a_todo_marker_until_confirmed():
    assert "TODO" in message(full_metrics(6))[2]
    assert "TODO" not in message(full_metrics(6), {**CONFIG, "definitions_verified": True})[2]


def test_section_stays_under_slack_limit_and_unanswered_requests_are_disclosed():
    m = {**full_metrics(6), "request_unanswered": 2}
    _, blocks, text = message(m)
    assert all(len(b["text"]["text"]) < 3000 for b in blocks if "text" in b)
    assert "응답 없는 재요청 2건" in text


# ---- baseline comparison ------------------------------------------------

def metrics_like(**over):
    base = {"pr_count": 52, "reviewed_count": 44, "unreviewed_count": 8, "first_review_median": 1.5,
            "first_review_n": 44, "over_24h_count": 6, "multi_fix_count": 16, "multi_fix_ratio": 16 / 44,
            "avg_rounds": 1.2, "re_review_median": 0.95, "re_review_n": 42, "request_median": 2.0,
            "request_n": 9, "request_unanswered": 1}
    return {**base, **over}


def comparison(metrics):
    since, until = wm.resolve_range("2026-07-30", "2026-12-04")
    return wm.render_comparison(metrics, wm.load_config(), "backend-dev", since, until)


def test_matching_values_are_reported_as_matching_without_candidates():
    out = comparison(metrics_like())
    assert "모든 지표가 기준선과 일치" in out and "후보" not in out
    assert out.count("| O |") == 9 and "| X |" not in out


def test_mismatch_shows_a_table_with_differences_and_candidates_only_for_failing_rows():
    out = comparison(metrics_like(first_review_median=2.4, over_24h_count=9, pr_count=50))
    assert "| 첫 리뷰 중앙값 | 1.50시간 | 2.40시간 | +0.90시간 | X |" in out
    assert "| 24시간 초과 PR 수 | 6 | 9 | +3 | X |" in out
    assert "| 머지된 PR 수 | 52 | 50 | -2 | X |" in out
    assert "재현되지 않았습니다. 정의를 값에 맞추지 않았고" in out
    assert "[첫 리뷰 중앙값]" in out and "시작 시점" in out
    assert "[24시간 초과 PR 수]" in out and "초과(>)인지 이상(>=)인지" in out
    assert "[머지된 PR 수]" in out and "기간 경계" in out
    assert "[수정 후 재리뷰 중앙값]" not in out and "샘플의 시작" not in out   # matching rows get no candidates
    assert "라운드 구간의 경계" not in out


def test_round_metrics_mismatch_lists_round_candidates_and_the_gap_as_it_is():
    out = comparison(metrics_like(multi_fix_count=13, multi_fix_ratio=13 / 44, avg_rounds=1.0,
                                  re_review_median=1.40, re_review_n=39))
    assert "| 2회 이상 수정 PR 수 | 16 | 13 | -3 | X |" in out
    assert "| 2회 이상 수정 비율(%) | 36 | 30 | -6%p | X |" in out
    assert "| PR당 평균 라운드 | 1.2 | 1.0 | -0.2 | X |" in out
    assert "| 수정 후 재리뷰 중앙값 | 0.95시간 | 1.40시간 | +0.45시간 | X |" in out
    assert "| 수정 후 재리뷰 표본 수 | 42 | 39 | -3 | X |" in out
    assert "라운드 구간의 경계" in out and "샘플의 시작" in out and "표본 수 차이" in out


def test_median_tolerance_is_five_hundredths_of_an_hour():
    assert "| X |" not in comparison(metrics_like(first_review_median=1.55, re_review_median=0.90))
    out = comparison(metrics_like(first_review_median=1.56))
    assert "| 첫 리뷰 중앙값 | 1.50시간 | 1.56시간 | +0.06시간 | X |" in out


def test_the_auxiliary_request_response_metric_is_shown_but_never_compared():
    out = comparison(metrics_like(request_median=9.0, request_n=1))
    assert "재요청 응답 시간 중앙값 9.00시간 (표본 1건)" in out and "| X |" not in out
    assert "재요청" not in out.split("참고(")[0]                  # not part of the table


def test_comparison_with_no_data_does_not_crash_and_marks_everything_as_mismatch():
    out = comparison(wm.aggregate([]))
    assert out.count("| X |") == 9 and "재현되지 않았습니다" in out


def test_candidates_cover_every_compared_row_group():
    assert set(wm.CANDIDATES) == {"pr_count", "reviewed", "first_review", "over_24h", "multi_fix", "re_review"}


# ---- config and workflow ------------------------------------------------

def test_baseline_config_holds_the_agreed_values():
    b = wm.load_config()["baseline"]
    assert (b["period_since"], b["period_until"], b["base"], b["pr_count"], b["reviewed_pr_count"]) == (
        "2026-07-30", "2026-12-04", "backend-dev", 52, 44)
    assert (b["first_review_median_hours"], b["over_24h_count"], b["multi_fix_count"],
            b["multi_fix_percent"], b["avg_rounds"], b["re_review_median_hours"],
            b["re_review_sample"]) == (1.5, 6, 16, 36, 1.2, 0.95, 42)
    # stays false until a real run matches (see the README); never flipped by code
    assert wm.load_config()["definitions_verified"] is False


def test_weekly_workflow_is_a_separate_minimal_file():
    root = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    wf = yaml.safe_load((root / "weekly-metrics.yml").read_text())
    triggers = wf.get("on") or wf.get(True)
    assert triggers["schedule"] == [{"cron": "0 0 * * 1"}]            # Monday 09:00 KST
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read", "pull-requests": "read"}
    steps = wf["jobs"]["report"]["steps"]
    run = next(s for s in steps if "tools.weekly_metrics" in s.get("run", ""))
    assert "LLM_API_KEY" not in run["env"]
    assert '--base "$TARGET_BASE_BRANCH"' in run["run"] and "TARGET_BASE_BRANCH" in run["env"]
    assert "weekly" not in (root / "pr-noti.yml").read_text()


# ---- CLI end to end (real clients, faked HTTP) --------------------------

def e2e(http, record, prs, timelines, comments=None):
    def handler(call):
        url, method = call["url"], call["method"]
        if "slack.com" in url:
            record["slack"] = call["json"]
            return FakeResponse(200, {"ok": True, "ts": "1.1"})
        assert method == "GET", "unexpected write {} {}".format(method, url)
        if url.endswith("/pulls"):
            record.setdefault("pulls_params", call["params"])
            return FakeResponse(200, prs)
        if "/issues/" in url and url.endswith("/comments"):
            number = int(url.rsplit("/", 2)[-2])
            record.setdefault("comment_reads", []).append(number)
            return FakeResponse(200, (comments or {}).get(number, []))
        for number, events in timelines.items():
            if url.endswith("/issues/{}/timeline".format(number)):
                return FakeResponse(200, events)
        raise AssertionError("unexpected call {} {}".format(method, url))

    http.handler = handler


def week_data():
    prs = [pr(i, created=i * 10, merged=i * 10 + 30, author="dev") for i in range(1, 7)]
    timelines = {p["number"]: [reviewed("kim", p["number"] * 10 + 1 + p["number"]),
                               committed(p["number"] * 10 + 20), committed(p["number"] * 10 + 21)]
                 for p in prs}
    return prs, timelines


@pytest.fixture
def week(monkeypatch):
    monkeypatch.setattr(wm, "resolve_range", lambda s, u, now=None: (SINCE, UNTIL))


def test_cli_dry_run_prints_slack_payload_and_only_reads(http, capsys, week):
    record = {}
    e2e(http, record, *week_data())
    assert wm.main(["--repo", REPO, "--dry-run"]) == 0
    assert "slack" not in record
    assert all(c["method"] == "GET" for c in http.calls) and not any("slack.com" in c["url"] for c in http.calls)
    assert record["pulls_params"]["base"] == "backend-dev"               # default base
    out, err = capsys.readouterr()
    assert "[dry-run] chat.postMessage" in out and "주간 PR 리뷰 지표" in out
    assert_no_secrets(out, err)


def test_cli_base_argument_is_passed_to_the_api(http, capsys, week):
    record = {}
    e2e(http, record, [], {})
    assert wm.main(["--repo", REPO, "--base", "main", "--dry-run"]) == 0
    assert record["pulls_params"]["base"] == "main"


def test_cli_posts_to_slack_without_dry_run(http, monkeypatch, week):
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C1")
    record = {}
    e2e(http, record, *week_data())
    assert wm.main(["--repo", REPO]) == 0
    assert record["slack"]["channel"] == "C1" and "주간 PR 리뷰 지표" in str(record["slack"])


def test_cli_requires_a_channel_unless_dry_run(http, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    assert wm.main(["--repo", REPO]) == 1
    assert "SLACK_CHANNEL_ID" in capsys.readouterr().err
    assert http.calls == []


def test_compare_baseline_defaults_to_the_baseline_period_and_never_touches_slack(http, capsys):
    record = {}
    e2e(http, record, [], {})
    assert wm.main(["--repo", REPO, "--compare-baseline"]) == 0
    assert "slack" not in record and all(c["method"] == "GET" for c in http.calls)
    out = capsys.readouterr().out
    assert "2026-07-30 ~ 2026-12-04" in out and "base backend-dev" in out and "| 지표 |" in out


def test_compare_baseline_uses_explicit_arguments_as_given(http, capsys):
    record = {}
    e2e(http, record, [], {})
    argv = ["--repo", REPO, "--compare-baseline", "--since", "2026-07-30", "--until", "2026-12-04",
            "--base", "backend-dev"]
    assert wm.main(argv) == 0
    assert "2026-07-30 ~ 2026-12-04" in capsys.readouterr().out


def test_cli_rejects_a_bad_date_and_reports_api_errors_without_traceback(http, capsys):
    assert wm.main(["--repo", REPO, "--dry-run", "--since", "yesterday"]) == 2
    http.handler = lambda call: FakeResponse(404, {"message": "Not Found"})
    assert wm.main(["--repo", REPO, "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "404" in err and "Traceback" not in err


def test_the_report_never_calls_the_llm(http, monkeypatch, week):
    def forbidden(*args, **kwargs):
        raise AssertionError("weekly metrics must not call the LLM")

    monkeypatch.setattr(llm, "call_json", forbidden)
    record = {}
    e2e(http, record, *week_data())
    assert wm.main(["--repo", REPO, "--dry-run"]) == 0
    assert not any("anthropic" in c["url"] for c in http.calls)


def test_timeline_endpoint_is_paginated(http):
    http.queue(FakeResponse(200, [{"event": "a"}], links={"next": {"url": "https://api.github.com/x?page=2"}}),
               FakeResponse(200, [{"event": "b"}]))
    assert github.list_timeline(REPO, 5) == [{"event": "a"}, {"event": "b"}]
    assert http.calls[0]["url"].endswith("/repos/me/sandbox/issues/5/timeline")


def test_iter_pages_rejects_non_list_responses(http):
    http.queue(FakeResponse(200, {"message": "oops"}))
    with pytest.raises(GitHubError):
        list(github.iter_pages("/repos/me/sandbox/pulls"))


# ---- AI usage in the report -------------------------------------------------

def usage_comment(tool, **data):
    full = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "skipped": 0, "skip_reasons": {}, **data}
    body = "📊 AI 사용량 기록\n<!-- gh-noti:usage:{} {} -->".format(tool, json.dumps(full))
    return {"id": 1, "body": body, "user": {"login": "github-actions[bot]"}}


def u(**data):
    return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "skipped": 0, "skip_reasons": {}, **data}


def test_aggregate_usage_averages_over_all_prs_including_those_without_llm_use():
    per_pr = [
        {"pr_summary": u(calls=1, input_tokens=1000, output_tokens=100),
         "ai_review": u(calls=1, input_tokens=3000, output_tokens=300, skipped=1,
                        skip_reasons={"same_head": 1})},
        {"pr_summary": u(skipped=2, skip_reasons={"draft": 1, "bot_author": 1})},
        {},   # the LLM never ran for this PR
        {},
    ]
    result = wm.aggregate_usage(per_pr)
    assert (result["calls"], result["skipped"]) == (2, 3)
    assert result["avg_input_tokens"] == 1000 and result["avg_output_tokens"] == 100  # 4000/4, 400/4
    assert result["skip_reasons"] == {"same_head": 1, "draft": 1, "bot_author": 1}


def test_aggregate_usage_with_no_prs_has_no_average():
    result = wm.aggregate_usage([])
    assert result["avg_input_tokens"] is None and result["calls"] == 0


def test_usage_lines_show_tokens_calls_skips_and_reasons():
    usage = wm.aggregate_usage([
        {"pr_summary": u(calls=2, input_tokens=2500, output_tokens=500, skipped=3,
                         skip_reasons={"same_head": 2, "draft": 1})}])
    lines = wm.usage_lines(usage)
    assert lines[0] == "• AI 토큰 (PR당 평균): 입력 2,500 · 출력 500"
    assert lines[1] == "• AI 호출 2회 · 건너뜀 3회"
    assert lines[2] == "• 건너뛴 사유: 같은 head 2, draft 1"


def test_usage_lines_when_nothing_was_recorded_or_there_are_no_prs():
    assert wm.usage_lines(wm.aggregate_usage([{}, {}])) == ["• AI 사용량: 기록 없음 (LLM 호출 0회)"]
    assert wm.usage_lines(wm.aggregate_usage([])) == ["• AI 사용량: 데이터 없음"]
    assert wm.usage_lines(None) == []


def test_unknown_skip_reason_is_shown_as_is():
    usage = wm.aggregate_usage([{"x": u(skipped=1, skip_reasons={"new_reason": 1})}])
    assert "new_reason 1" in wm.usage_lines(usage)[2]


def test_no_reviewable_diff_has_a_korean_label():
    usage = wm.aggregate_usage([{"x": u(skipped=2, skip_reasons={"no_reviewable_diff": 2})}])
    line = wm.usage_lines(usage)[2]
    assert "리뷰할 diff 없음 2" in line and "no_reviewable_diff" not in line


def test_message_contains_the_usage_lines(monkeypatch):
    metrics = {**full_metrics(), "usage": wm.aggregate_usage(
        [{"pr_summary": u(calls=1, input_tokens=900, output_tokens=90, skipped=1,
                          skip_reasons={"small_change": 1})}])}
    _, blocks = wm.build_message(metrics, CONFIG, "backend-dev", SINCE, UNTIL)
    text = json.dumps(blocks, ensure_ascii=False)
    assert "입력 900 · 출력 90" in text and "변경 폭 작음 1" in text


def test_message_without_usage_is_unchanged(monkeypatch):
    _, blocks = wm.build_message(full_metrics(), CONFIG, "backend-dev", SINCE, UNTIL)
    assert "AI" not in json.dumps(blocks, ensure_ascii=False).replace("AI 요약", "")


def test_cli_report_reads_usage_comments_of_every_merged_pr(http, capsys, week):
    prs, timelines = week_data()
    comments = {
        1: [usage_comment("pr_summary", calls=1, input_tokens=6000, output_tokens=600)],
        2: [usage_comment("ai_review", calls=1, input_tokens=12000, output_tokens=1200, skipped=1,
                          skip_reasons={"same_head": 1})],
        3: [{"id": 9, "user": {"login": "mallory"}, "body": usage_comment(
            "pr_summary", calls=500, input_tokens=10 ** 9)["body"]}],   # forged: ignored
    }
    record = {}
    e2e(http, record, prs, timelines, comments)
    assert wm.main(["--repo", REPO, "--dry-run"]) == 0
    assert sorted(record["comment_reads"]) == [1, 2, 3, 4, 5, 6]
    assert all(c["method"] == "GET" for c in http.calls)
    out, err = capsys.readouterr()
    assert "입력 3,000 · 출력 300" in out          # (6000 + 12000) / 6 PRs
    assert "AI 호출 2회 · 건너뜀 1회" in out and "같은 head 1" in out
    assert "500" not in out.split("AI 호출")[1].split("\n")[0]
    assert_no_secrets(out, err)


def test_compare_baseline_does_not_read_usage(http, capsys):
    record = {}
    e2e(http, record, *week_data())
    wm.main(["--repo", REPO, "--compare-baseline"])
    assert "comment_reads" not in record
