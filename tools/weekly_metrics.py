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
                      Only reviews submitted at or after the PR's start count.
  a. First review   = time from the start to the first human review; reported as the median over
                      PRs that got one. PRs without a human review are counted separately.
  b. Over 24h       = number of those PRs whose first review took MORE than 24 hours.
  c. 2+ fix commits = share of reviewed PRs with at least 2 non-merge commits (committer date)
                      after the first human review. Denominator: PRs that got a human review.
  d. Re-review time = for each review request addressed to a person who had already reviewed this
                      PR, the time until that same person's next review; the median over all such
                      requests. Requests that were never answered are counted separately.

TODO: these definitions are my reading of the measurement behind the baseline; whether they are
the same is NOT verified. `--compare-baseline` reproduces the baseline period and shows the gap;
config/metrics.yml `definitions_verified` stays false until the person who measured it confirms.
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
DEFAULT_WINDOW_DAYS = 7
OVER_HOURS = 24
MIN_FIX_COMMITS = 2
MIN_SAMPLE = 5              # below this a median/ratio is shown as "표본 부족"
MEDIAN_TOLERANCE_HOURS = 0.05
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "metrics.yml"

DEFINITIONS = [
    "시작 = PR 생성 또는 마지막 draft 해제 중 늦은 시점. 사람 리뷰 = 봇과 PR 작성자 본인을 뺀 제출된 리뷰",
    "첫 리뷰 시간 = 시작부터 첫 사람 리뷰까지의 중앙값 (리뷰 받은 PR 기준)",
    "24시간 초과 = 첫 리뷰까지 24시간을 넘긴 PR 수",
    "2회 이상 수정 = 첫 사람 리뷰 뒤 머지 커밋 제외 커밋이 2개 이상 이어진 PR 비율 (분모: 리뷰 받은 PR)",
    "재리뷰 시간 = 이미 리뷰한 사람에게 재요청한 시점부터 그 사람의 다음 리뷰까지의 중앙값",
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
    "multi_fix": [
        "분모: 리뷰 받은 PR vs 머지된 PR 전체 (기준선의 16개와 36%는 분모 52와 맞지 않음)",
        "'수정 커밋': 머지 커밋 포함 여부, 리뷰 이후 push 횟수로 셌는지 커밋 수로 셌는지",
        "기준 리뷰: 첫 사람 리뷰 vs 마지막 리뷰, 커밋 시각: author date vs committer date, rebase/force push 영향",
    ],
    "re_review": [
        "재요청의 정의: 이미 리뷰한 사람에게만 vs 모든 review_requested 이벤트",
        "중앙값 단위: 재요청 이벤트별 vs PR별, 응답이 없는 재요청의 처리",
        "재리뷰로 인정하는 리뷰: 같은 리뷰어의 다음 리뷰 vs 누구든 다음 리뷰, 팀 단위 요청 처리",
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
    """Facts of one PR. A PR with no usable events yields no review and no commits."""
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

    fix_commits = 0
    if first is not None:
        for e in events:
            if e.get("event") != "committed" or len(e.get("parents") or []) > 1:
                continue  # merge commits are not fixes
            when = commit_time(e)
            if when and when > first:
                fix_commits += 1

    re_review_hours, unanswered = [], 0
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
            re_review_hours.append(hours_between(asked, answers[0]))
        else:
            unanswered += 1

    return {
        "number": pr.get("number"),
        "first_review_hours": hours_between(start, first) if first and start else None,
        "fix_commits": fix_commits,
        "re_review_hours": re_review_hours,
        "re_review_unanswered": unanswered,
    }


def aggregate(analyses):
    reviewed = [a for a in analyses if a["first_review_hours"] is not None]
    firsts = [a["first_review_hours"] for a in reviewed]
    re_hours = [h for a in analyses for h in a["re_review_hours"]]
    multi = sum(1 for a in reviewed if a["fix_commits"] >= MIN_FIX_COMMITS)
    return {
        "pr_count": len(analyses),
        "reviewed_count": len(reviewed),
        "unreviewed_count": len(analyses) - len(reviewed),
        "first_review_median": statistics.median(firsts) if firsts else None,
        "over_24h_count": sum(1 for h in firsts if h > OVER_HOURS),
        "multi_fix_count": multi,
        "multi_fix_ratio": multi / len(reviewed) if reviewed else None,
        "multi_fix_ratio_of_all": multi / len(analyses) if analyses else None,
        "re_review_median": statistics.median(re_hours) if re_hours else None,
        "re_review_n": len(re_hours),
        "re_review_unanswered": sum(a["re_review_unanswered"] for a in analyses),
    }


def collect(repo, base, since_dt, until_dt):
    prs = fetch_merged_prs(repo, base, since_dt, until_dt)
    return aggregate([analyze_pr(pr, github.list_timeline(repo, pr["number"])) for pr in prs])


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

    lines = [
        metric_line("첫 사람 리뷰까지 (중앙값)", fmt_hours(metrics["first_review_median"]), reviewed,
                    fmt_hours(baseline["first_review_median_hours"])),
        metric_line("첫 리뷰 24시간 초과", "{}개".format(metrics["over_24h_count"]), reviewed,
                    "{}개".format(baseline["over_24h_count"])),
        metric_line("리뷰 후 2회 이상 수정", "{}개 ({}%)".format(metrics["multi_fix_count"], pct),
                    reviewed, "{}개 ({}%)".format(baseline["multi_fix_count"], baseline["multi_fix_percent"])),
        metric_line("재요청부터 재리뷰까지 (중앙값)", fmt_hours(metrics["re_review_median"]),
                    metrics["re_review_n"], fmt_hours(baseline["re_review_median_hours"])),
    ]
    header = "*주간 PR 리뷰 지표* · {}\nbase `{}` · 머지된 PR {}개 (사람 리뷰 받음 {}, 못 받음 {})".format(
        period, escape_mrkdwn(base), metrics["pr_count"], reviewed, metrics["unreviewed_count"])
    if metrics["re_review_unanswered"]:
        lines.append("• 응답 없는 재요청 {}건은 재리뷰 시간에서 제외".format(metrics["re_review_unanswered"]))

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
    return [
        count_row("pr_count", "머지된 PR 수", metrics["pr_count"], baseline["pr_count"]),
        hours_row("first_review", "첫 리뷰 중앙값", metrics["first_review_median"],
                  baseline["first_review_median_hours"]),
        count_row("over_24h", "24시간 초과 PR 수", metrics["over_24h_count"], baseline["over_24h_count"]),
        count_row("multi_fix", "2회 이상 수정 PR 수", metrics["multi_fix_count"], baseline["multi_fix_count"]),
        ("multi_fix", "2회 이상 수정 비율(%)", str(baseline["multi_fix_percent"]),
         "-" if pct is None else str(pct), "-" if pct is None else "{:+d}%p".format(pct - baseline["multi_fix_percent"]),
         pct == baseline["multi_fix_percent"]),
        hours_row("re_review", "재리뷰 중앙값", metrics["re_review_median"], baseline["re_review_median_hours"]),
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
        "참고(정의를 바꾸지 않은 보조 수치):",
        "- 사람 리뷰 받은 PR {}개, 못 받은 PR {}개, 응답 없는 재요청 {}건, 재리뷰 표본 {}건".format(
            metrics["reviewed_count"], metrics["unreviewed_count"],
            metrics["re_review_unanswered"], metrics["re_review_n"]),
    ]
    if metrics["pr_count"]:
        out.append("- 2회 이상 수정 PR을 전체 머지 PR 대비로 보면 {:.1f}%".format(
            metrics["multi_fix_ratio_of_all"] * 100))
    implied = baseline["multi_fix_count"] / (baseline["multi_fix_percent"] / 100)
    out.append("- 기준선 자체: {}개 / {}% 이면 분모는 약 {:.1f}개이며, 기준선의 PR 수 {}개와 다릅니다".format(
        baseline["multi_fix_count"], baseline["multi_fix_percent"], implied, baseline["pr_count"]))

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
        for key in failed:
            out.append("[{}]".format(dict((k, label) for k, label, *_ in rows)[key]))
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
    metrics = collect(repo, base, since_dt, until_dt)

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
