"""Weekly PR review metrics, posted to Slack. No LLM: every number is computed by code.

Usage:
  python -m tools.weekly_metrics --repo OWNER/NAME [--base backend-dev] [--since D] [--until D] [--dry-run]
  python -m tools.weekly_metrics --repo OWNER/NAME --compare-baseline   # validation, no Slack

Scope: PRs MERGED in the period whose base branch is --base (default backend-dev).
Dates are YYYY-MM-DD in KST; --since is inclusive from 00:00, --until is inclusive to 24:00.
Default period: the last 7 days.

Metric definitions (the same one-liners are printed in the Slack message):
  Start of a PR     = the later of "PR opened" and "last ready_for_review" (draft released).
  Human review      = a submitted review (any state) by someone who is neither a bot (type Bot,
                      "[bot]" suffix, CodeRabbit, github-actions, ...) nor the PR's own author.
  a. First review   = time from the start to the first human review submitted at or after the
                      start; the median over PRs that have one.
  b. Over 24h       = number of those PRs whose first review took MORE than 24 hours.
  c. Fix rounds     = put the PR's human reviews in time order; for each review i, if at least one
                      commit (merge commits included, committer date) falls in (review i time,
                      next human review time], that is one fix round; the last review's interval
                      ends at the merge time. Reported: PRs with 2+ rounds and their share, and the
                      average rounds per PR. Denominator: PRs with at least one human review.
  d. Re-review time = per fix round, (first commit after review i -> next human review time) is one
                      sample (a round after the last review has no sample); the median of all
                      samples, with the sample count.
  Auxiliary (not compared with the baseline): "request response time" = for each review request
                      addressed to someone who had already reviewed the PR, the time until that
                      person's next review; the median and the sample count.

c and d are the definitions the baseline was derived with (given by the baseline's author).
`--compare-baseline` reproduces the baseline period and shows the gap; config/metrics.yml
`definitions_verified` may only become true after a real run matches the expected values.
"""

import argparse
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from tools.common import github, slack
from tools.common.github import GitHubError
from tools.common.slack import SlackError, escape_mrkdwn
from tools.review_followup import KNOWN_BOT_LOGINS

KST = timezone(timedelta(hours=9))
DEFAULT_BASE = "backend-dev"

# Skip reason codes written by the tools (tools.common.usage), as shown in the report.
SKIP_REASON_LABELS = {
    "draft": "draft", "same_head": "같은 head", "small_change": "변경 폭 작음",
    "bot_author": "봇 PR", "docs_config_only": "문서/설정만", "skip_label": "skip-ai 라벨",
    "non_member": "외부 작성자", "already_reviewed": "이미 리뷰됨",
    "no_reviewable_lines": "리뷰 대상 줄 없음",
    "no_reviewable_diff": "리뷰할 diff 없음", "nothing_to_summarize": "요약할 내용 없음",
    "no_earlier_review": "이전 리뷰 없음", "no_threads": "리뷰 스레드 없음",
}
DEFAULT_WINDOW_DAYS = 7
OVER_HOURS = 24
MIN_ROUNDS = 2
MIN_SAMPLE = 5              # below this a median/ratio is shown as "표본 부족"
MEDIAN_TOLERANCE_HOURS = 0.05
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "metrics.yml"

DEFINITIONS = [
    "시작 = PR 생성 또는 마지막 draft 해제 중 늦은 시점. 사람 리뷰 = 봇과 PR 작성자 본인을 뺀 제출된 리뷰",
    "첫 리뷰 시간 = 시작 이후 첫 사람 리뷰까지의 중앙값",
    "24시간 초과 = 첫 리뷰까지 24시간을 넘긴 PR 수",
    "2회 이상 수정 = 사람 리뷰 i 시각 초과 ~ 다음 사람 리뷰 시각 이하(마지막 리뷰는 머지 시각까지)에 커밋"
    "(머지 커밋 포함, committer date)이 1개 이상이면 수정 라운드 1회. 라운드 2회 이상인 PR 비율과 PR당 평균 라운드 "
    "(분모: 사람 리뷰를 받은 PR)",
    "수정 후 재리뷰 = 라운드마다 (리뷰 이후 첫 커밋 시각 → 다음 사람 리뷰 시각)을 한 샘플로 한 중앙값",
    "(보조, 기준선과 비교 안 함) 재요청 응답 시간 = 이미 리뷰한 사람에게 재요청한 시점부터 그 사람의 다음 리뷰까지의 중앙값",
]

# Possible reasons a metric differs from the baseline. Printed only for rows that differ;
# they are hypotheses to check, never applied automatically.
CANDIDATES = {
    "pr_count": [
        "기간 경계: KST/UTC 기준, --until 당일 포함 여부",
        "대상 선택: base 브랜치 필터, '머지됨'만 센 것인지 닫힌 PR 전체인지, 봇/릴리스 PR 제외 여부",
        "기간 중 base 브랜치 이름이 바뀐 PR",
    ],
    "first_review": [
        "시작 시점: PR 생성 vs 마지막 draft 해제 vs 첫 커밋 시각",
        "'리뷰'의 범위: 제출된 리뷰 전부 vs 승인 리뷰만 vs 인라인 코멘트 포함",
        "PR 작성자 본인의 리뷰(스레드 답글)와 CodeRabbit 외 다른 봇의 제외 여부",
        "draft 중에 달린 리뷰의 처리, 리뷰 없이 머지된 PR의 처리",
        "근무시간/주말을 뺀 경과 시간으로 쟀는지",
    ],
    "over_24h": [
        "'24시간 초과'가 초과(>)인지 이상(>=)인지",
        "리뷰 없이 머지된 PR을 초과로 셌는지",
        "첫 리뷰 시간의 정의 차이(위 항목과 동일)",
    ],
    "reviewed": [
        "사람 리뷰 판정: 봇 범위, PR 작성자 본인 리뷰 제외 여부, DISMISSED/PENDING 리뷰 처리",
        "draft 중에만 리뷰를 받은 PR의 처리",
        "대상 PR 선택이 52개와 같은지 (머지 PR 수 행 참고)",
    ],
    "multi_fix": [
        "라운드 구간의 경계: (리뷰 시각, 다음 리뷰 시각]의 열림/닫힘, 리뷰와 같은 시각의 커밋 처리",
        "마지막 리뷰 구간의 끝: 머지 시각 vs 마지막 커밋 vs 기간 종료",
        "커밋 시각: committer date vs author date, rebase/force push로 바뀐 날짜",
        "사람 리뷰 판정(리뷰어 목록)의 차이",
    ],
    "re_review": [
        "샘플의 시작: 리뷰 이후 첫 커밋 vs 구간의 마지막 커밋",
        "표본 수 차이: 마지막 리뷰 뒤 라운드와 구간에 커밋이 없는 리뷰의 처리",
        "중앙값 대상: 라운드별 샘플 vs PR별 값, 시간 단위 반올림",
    ],
}


# ---- time helpers -------------------------------------------------------

def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_day(value):
    """YYYY-MM-DD -> midnight KST."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=KST)
    except ValueError:
        raise ValueError("expected a date like 2026-08-05, got {!r}".format(value)) from None


def resolve_range(since, until, now=None):
    """Return (since_dt, until_dt): since inclusive, until exclusive."""
    now = now or datetime.now(timezone.utc)
    until_dt = parse_day(until) + timedelta(days=1) if until else now
    since_dt = parse_day(since) if since else until_dt - timedelta(days=DEFAULT_WINDOW_DAYS)
    if since_dt >= until_dt:
        raise ValueError("--since must be before --until")
    return since_dt, until_dt


def hours_between(start, end):
    return (end - start).total_seconds() / 3600


# ---- collection ---------------------------------------------------------

def fetch_merged_prs(repo, base, since_dt, until_dt):
    """PRs merged in [since_dt, until_dt) into `base`. Reads only (GET)."""
    found = []
    # Sorted by last update, newest first. A PR merged at or after `since` was updated at or
    # after `since` too, so the first older entry means nothing relevant follows.
    for page in github.iter_pages("/repos/{}/pulls".format(repo), {
            "state": "closed", "base": base, "sort": "updated", "direction": "desc"}):
        for pr in page:
            updated = parse_ts(pr.get("updated_at"))
            if updated is not None and updated < since_dt:
                return found
            merged = parse_ts(pr.get("merged_at"))
            if merged is None or not (since_dt <= merged < until_dt):
                continue
            if (pr.get("base") or {}).get("ref") != base:
                continue
            found.append(pr)
    return found


# ---- per-PR analysis ----------------------------------------------------

def is_bot(user):
    user = user or {}
    login = (user.get("login") or "").casefold()
    return (user.get("type") == "Bot" or login.endswith("[bot]")
            or login.replace("[bot]", "") in KNOWN_BOT_LOGINS)


def commit_time(event):
    for key in ("committer", "author"):
        when = parse_ts((event.get(key) or {}).get("date"))
        if when:
            return when
    return None


def analyze_pr(pr, events):
    """Facts of one PR. A PR with no usable events has no review, no round and no sample."""
    author = ((pr.get("user") or {}).get("login") or "").casefold()
    start = parse_ts(pr.get("created_at"))
    for event in events:
        if event.get("event") == "ready_for_review":
            released = parse_ts(event.get("created_at"))
            if released and (start is None or released > start):
                start = released

    def human(user):
        login = ((user or {}).get("login") or "").casefold()
        return bool(login) and not is_bot(user) and login != author

    reviews = sorted(
        ((parse_ts(e.get("submitted_at")), e["user"]["login"].casefold())
         for e in events if e.get("event") == "reviewed" and human(e.get("user"))
         and parse_ts(e.get("submitted_at"))),
        key=lambda item: item[0])
    counted = [r for r in reviews if start is None or r[0] >= start]
    first = counted[0][0] if counted else None

    # Fix rounds: every commit counts (merge commits included), by committer date.
    review_times = [t for t, _ in reviews]
    commits = sorted(t for t in (commit_time(e) for e in events if e.get("event") == "committed") if t)
    merged = parse_ts(pr.get("merged_at"))
    rounds, round_hours = 0, []
    for i, reviewed_at in enumerate(review_times):
        last = i + 1 == len(review_times)
        until = merged if last else review_times[i + 1]
        if until is None:
            continue
        in_round = [c for c in commits if reviewed_at < c <= until]
        if not in_round:
            continue
        rounds += 1
        if not last:  # the next human review closes the round; after the last review nothing does
            round_hours.append(hours_between(in_round[0], until))

    request_hours, unanswered = [], 0
    for e in events:
        reviewer = e.get("requested_reviewer")
        if e.get("event") != "review_requested" or not human(reviewer):
            continue
        asked = parse_ts(e.get("created_at"))
        who = reviewer["login"].casefold()
        if asked is None or not any(w == who and t < asked for t, w in reviews):
            continue  # a first request, not a re-request
        answers = [t for t, w in reviews if w == who and t > asked]
        if answers:
            request_hours.append(hours_between(asked, answers[0]))
        else:
            unanswered += 1

    return {
        "number": pr.get("number"),
        "human_reviews": len(reviews),
        "first_review_hours": hours_between(start, first) if first and start else None,
        "rounds": rounds,
        "round_hours": round_hours,
        "request_hours": request_hours,
        "request_unanswered": unanswered,
    }


def median_or_none(values):
    return statistics.median(values) if values else None


def aggregate(analyses):
    reviewed = [a for a in analyses if a["human_reviews"] > 0]
    firsts = [a["first_review_hours"] for a in analyses if a["first_review_hours"] is not None]
    round_hours = [h for a in analyses for h in a["round_hours"]]
    request_hours = [h for a in analyses for h in a["request_hours"]]
    multi = sum(1 for a in reviewed if a["rounds"] >= MIN_ROUNDS)
    return {
        "pr_count": len(analyses),
        "reviewed_count": len(reviewed),
        "unreviewed_count": len(analyses) - len(reviewed),
        "first_review_median": median_or_none(firsts),
        "first_review_n": len(firsts),
        "over_24h_count": sum(1 for h in firsts if h > OVER_HOURS),
        "multi_fix_count": multi,
        "multi_fix_ratio": multi / len(reviewed) if reviewed else None,
        "avg_rounds": sum(a["rounds"] for a in reviewed) / len(reviewed) if reviewed else None,
        "re_review_median": median_or_none(round_hours),
        "re_review_n": len(round_hours),
        "request_median": median_or_none(request_hours),
        "request_n": len(request_hours),
        "request_unanswered": sum(a["request_unanswered"] for a in analyses),
    }


def aggregate_usage(per_pr):
    """Sum per-PR usage ({tool: usage dict} for each merged PR) into report numbers.

    Averages are over *all* merged PRs, so PRs where the LLM never ran count as zero.
    """
    totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "skipped": 0}
    reasons = {}
    for tools in per_pr:
        for data in tools.values():
            for key in totals:
                totals[key] += data.get(key, 0)
            for reason, n in data.get("skip_reasons", {}).items():
                reasons[reason] = reasons.get(reason, 0) + n
    count = len(per_pr)
    return {
        **totals,
        "pr_count": count,
        "avg_input_tokens": totals["input_tokens"] / count if count else None,
        "avg_output_tokens": totals["output_tokens"] / count if count else None,
        "skip_reasons": reasons,
    }


def collect(repo, base, since_dt, until_dt, with_usage=True):
    prs = fetch_merged_prs(repo, base, since_dt, until_dt)
    metrics = aggregate([analyze_pr(pr, github.list_timeline(repo, pr["number"])) for pr in prs])
    if with_usage:
        metrics["usage"] = aggregate_usage([github.get_usage(repo, pr["number"]) for pr in prs])
    return metrics


# ---- Slack message ------------------------------------------------------

def load_config(path=None):
    with open(path or CONFIG_PATH, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def insufficient(n):
    return n < MIN_SAMPLE


def fmt_hours(value):
    return "-" if value is None else "{:.2f}시간".format(value)


def metric_line(label, value_text, n, baseline_text):
    if n == 0:
        return "• {}: 데이터 없음 (기준선 {})".format(label, baseline_text)
    if insufficient(n):
        return "• {}: 표본 부족 (n={}), 참고용 {} (기준선 {})".format(label, n, value_text, baseline_text)
    return "• {}: *{}* (n={}, 기준선 {})".format(label, value_text, n, baseline_text)


def build_message(metrics, config, base, since_dt, until_dt):
    """Return (fallback_text, blocks). All user-facing strings are Korean."""
    baseline = config["baseline"]
    shown_until = (until_dt - timedelta(seconds=1)).astimezone(KST)
    period = "{} ~ {}".format(since_dt.astimezone(KST).strftime("%Y-%m-%d"), shown_until.strftime("%Y-%m-%d"))
    reviewed = metrics["reviewed_count"]
    pct = None if metrics["multi_fix_ratio"] is None else round(metrics["multi_fix_ratio"] * 100)
    avg = None if metrics["avg_rounds"] is None else "{:.1f}".format(metrics["avg_rounds"])

    lines = [
        metric_line("첫 사람 리뷰까지 (중앙값)", fmt_hours(metrics["first_review_median"]),
                    metrics["first_review_n"], fmt_hours(baseline["first_review_median_hours"])),
        metric_line("첫 리뷰 24시간 초과", "{}개".format(metrics["over_24h_count"]),
                    metrics["first_review_n"], "{}개".format(baseline["over_24h_count"])),
        metric_line("리뷰 후 2회 이상 수정",
                    "{}개 ({}%) · 평균 {}라운드".format(metrics["multi_fix_count"], pct, avg),
                    reviewed, "{}개 ({}%) · 평균 {}라운드".format(
                        baseline["multi_fix_count"], baseline["multi_fix_percent"], baseline["avg_rounds"])),
        metric_line("수정 후 재리뷰까지 (중앙값)", fmt_hours(metrics["re_review_median"]),
                    metrics["re_review_n"], fmt_hours(baseline["re_review_median_hours"])),
        aux_line("재요청 응답 시간 (중앙값)", fmt_hours(metrics["request_median"]), metrics["request_n"]),
    ]
    header = "*주간 PR 리뷰 지표* · {}\nbase `{}` · 머지된 PR {}개 (사람 리뷰 받음 {}, 못 받음 {})".format(
        period, escape_mrkdwn(base), metrics["pr_count"], reviewed, metrics["unreviewed_count"])
    if metrics["request_unanswered"]:
        lines.append("• 응답 없는 재요청 {}건은 재요청 응답 시간에서 제외".format(metrics["request_unanswered"]))
    lines.extend(usage_lines(metrics.get("usage")))

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
        {"type": "context", "elements": [
            {"type": "mrkdwn", "text": "\n".join("• " + d for d in DEFINITIONS)}]},
    ]
    if not config.get("definitions_verified"):
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
            ":warning: TODO: 위 정의가 기준선을 만든 정의와 같은지 아직 확인되지 않았습니다. 기준선 비교는 참고용입니다."}]})
    fallback = "주간 PR 리뷰 지표 ({}, base {}): 머지 PR {}개".format(period, base, metrics["pr_count"])
    return fallback, blocks


def usage_lines(usage):
    """Report lines for LLM cost, or [] when the metrics carry no usage."""
    if not usage:
        return []
    if not usage["pr_count"]:
        return ["• AI 사용량: 데이터 없음"]
    if usage["calls"] == 0 and usage["skipped"] == 0:
        return ["• AI 사용량: 기록 없음 (LLM 호출 0회)"]
    lines = [
        "• AI 토큰 (PR당 평균): 입력 {:,.0f} · 출력 {:,.0f}".format(
            usage["avg_input_tokens"], usage["avg_output_tokens"]),
        "• AI 호출 {}회 · 건너뜀 {}회".format(usage["calls"], usage["skipped"]),
    ]
    if usage["skip_reasons"]:
        top = sorted(usage["skip_reasons"].items(), key=lambda item: (-item[1], item[0]))
        lines.append("• 건너뛴 사유: " + ", ".join(
            "{} {}".format(SKIP_REASON_LABELS.get(reason, reason), n) for reason, n in top))
    return lines


def aux_line(label, value_text, n):
    """A line for an auxiliary metric: no baseline to compare with."""
    if n == 0:
        return "• (보조) {}: 데이터 없음".format(label)
    if insufficient(n):
        return "• (보조) {}: 표본 부족 (n={}), 참고용 {}".format(label, n, value_text)
    return "• (보조) {}: {} (n={})".format(label, value_text, n)


# ---- baseline validation ------------------------------------------------

def compare_rows(metrics, baseline):
    """(key, label, baseline text, measured text, difference text, matches) per metric."""
    def hours_row(key, label, measured, expected):
        if measured is None:
            return key, label, fmt_hours(expected), "-", "-", False
        diff = measured - expected
        return key, label, fmt_hours(expected), fmt_hours(measured), "{:+.2f}시간".format(diff), \
            round(abs(diff), 6) <= MEDIAN_TOLERANCE_HOURS  # rounded: 1.55 - 1.5 is 0.05000000000000004

    def count_row(key, label, measured, expected):
        return key, label, str(expected), str(measured), "{:+d}".format(measured - expected), \
            measured == expected

    pct = None if metrics["multi_fix_ratio"] is None else round(metrics["multi_fix_ratio"] * 100)
    avg = metrics["avg_rounds"]
    return [
        count_row("pr_count", "머지된 PR 수", metrics["pr_count"], baseline["pr_count"]),
        count_row("reviewed", "사람 리뷰 받은 PR 수", metrics["reviewed_count"], baseline["reviewed_pr_count"]),
        hours_row("first_review", "첫 리뷰 중앙값", metrics["first_review_median"],
                  baseline["first_review_median_hours"]),
        count_row("over_24h", "24시간 초과 PR 수", metrics["over_24h_count"], baseline["over_24h_count"]),
        count_row("multi_fix", "2회 이상 수정 PR 수", metrics["multi_fix_count"], baseline["multi_fix_count"]),
        ("multi_fix", "2회 이상 수정 비율(%)", str(baseline["multi_fix_percent"]),
         "-" if pct is None else str(pct), "-" if pct is None else "{:+d}%p".format(pct - baseline["multi_fix_percent"]),
         pct == baseline["multi_fix_percent"]),
        ("multi_fix", "PR당 평균 라운드", "{:.1f}".format(baseline["avg_rounds"]),
         "-" if avg is None else "{:.1f}".format(avg), "-" if avg is None else "{:+.1f}".format(
             round(avg, 1) - baseline["avg_rounds"]),
         avg is not None and round(avg, 1) == baseline["avg_rounds"]),
        hours_row("re_review", "수정 후 재리뷰 중앙값", metrics["re_review_median"],
                  baseline["re_review_median_hours"]),
        count_row("re_review", "수정 후 재리뷰 표본 수", metrics["re_review_n"], baseline["re_review_sample"]),
    ]


def render_comparison(metrics, config, base, since_dt, until_dt):
    baseline = config["baseline"]
    rows = compare_rows(metrics, baseline)
    out = [
        "기준선 재현 검증 · {} ~ {} · base {}".format(
            since_dt.astimezone(KST).strftime("%Y-%m-%d"),
            (until_dt - timedelta(seconds=1)).astimezone(KST).strftime("%Y-%m-%d"), base),
        "",
        "| 지표 | 기준선 | 재현값 | 차이 | 일치 |",
        "|---|---|---|---|---|",
    ]
    out += ["| {} | {} | {} | {} | {} |".format(label, expected, measured, diff, "O" if ok else "X")
            for _, label, expected, measured, diff, ok in rows]

    out += [
        "",
        "참고(기준선과 비교하지 않는 보조 수치):",
        "- 사람 리뷰 받은 PR {}개 중 PR 시작 이후 리뷰가 있는 PR(첫 리뷰 표본) {}개, 못 받은 PR {}개".format(
            metrics["reviewed_count"], metrics["first_review_n"], metrics["unreviewed_count"]),
        "- 재요청 응답 시간 중앙값 {} (표본 {}건), 응답 없는 재요청 {}건".format(
            fmt_hours(metrics["request_median"]), metrics["request_n"], metrics["request_unanswered"]),
    ]

    failed = []
    for key, _, _, _, _, ok in rows:
        if not ok and key not in failed:
            failed.append(key)
    out.append("")
    if not failed:
        out.append("모든 지표가 기준선과 일치합니다 (중앙값은 ±{}시간 허용). "
                   "다만 같은 PR을 같은 방식으로 셌다는 증명은 아닙니다.".format(MEDIAN_TOLERANCE_HOURS))
    else:
        out.append("재현되지 않았습니다. 정의를 값에 맞추지 않았고, 아래는 확인해 볼 정의 차이 후보입니다:")
        labels = {}
        for key, label, *_ in rows:
            labels.setdefault(key, label)
        for key in failed:
            out.append("[{}]".format(labels[key]))
            out += ["  - " + c for c in CANDIDATES[key]]
    return "\n".join(out)


# ---- CLI ----------------------------------------------------------------

def run(repo, base, since=None, until=None, dry_run=False, compare_baseline=False, channel=None,
        now=None):
    config = load_config()
    if compare_baseline:
        since = since or config["baseline"]["period_since"]
        until = until or config["baseline"]["period_until"]
    since_dt, until_dt = resolve_range(since, until, now)
    metrics = collect(repo, base, since_dt, until_dt, with_usage=not compare_baseline)

    if compare_baseline:
        print(render_comparison(metrics, config, base, since_dt, until_dt))
        return 0
    text, blocks = build_message(metrics, config, base, since_dt, until_dt)
    slack.post_message(channel, text, blocks=blocks, dry_run=dry_run)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Post the weekly PR review metrics to Slack.")
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument("--base", default=DEFAULT_BASE,
                        help="only PRs merged into this branch (default: %(default)s)")
    parser.add_argument("--since", help="YYYY-MM-DD (KST, inclusive); default: 7 days before --until")
    parser.add_argument("--until", help="YYYY-MM-DD (KST, inclusive); default: now")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the Slack payload; do not post")
    parser.add_argument("--compare-baseline", action="store_true",
                        help="reproduce the baseline period and print how far the result is from it "
                             "(no Slack; defaults --since/--until to the baseline period)")
    args = parser.parse_args(argv)

    channel = os.environ.get("SLACK_CHANNEL_ID")
    if not channel and not (args.dry_run or args.compare_baseline):
        print("error: SLACK_CHANNEL_ID is not set", file=sys.stderr)
        return 1
    try:
        return run(args.repo, args.base, args.since, args.until, dry_run=args.dry_run,
                   compare_baseline=args.compare_baseline, channel=channel or "<SLACK_CHANNEL_ID>")
    except ValueError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    except (GitHubError, SlackError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
