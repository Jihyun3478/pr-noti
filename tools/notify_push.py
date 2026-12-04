"""Notify Slack about a push to the default branch (merges included). No LLM, no state.

Usage: python -m tools.notify_push --repo OWNER/NAME --ref refs/heads/main \
           --before SHA --after SHA --pusher NAME [--dry-run]

Which branches trigger this is decided by the workflow's `branches:` filter, so pushes to PR
branches never get here (they are announced by tools.pr_commits). Each run describes exactly its
own before..after range, so a skipped or concurrent run cannot cause missing or duplicate lines.
"""

import argparse
import os
import sys

from tools.common import github, slack
from tools.common.github import GitHubError
from tools.common.slack import SlackError, escape_mrkdwn
from tools.pr_commits import FOLDED_SHOWN, MAX_COMMITS_BEFORE_FOLDING, format_commit

ZERO_SHA = "0" * 40
NEW_BRANCH_SHOWN = 10
MAX_COMPARE_FILES = 300   # GitHub lists at most this many files in a comparison


def branch_name(ref):
    """'refs/heads/main' -> 'main'; None for anything that is not a branch (e.g. a tag)."""
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    if ref.startswith("refs/"):
        return None
    return ref


def recent_commits(repo, after):
    """Latest commits of the branch, oldest first (the order used everywhere else)."""
    return list(reversed(github.list_recent_commits(repo, after, NEW_BRANCH_SHOWN)))


def fetch_push(repo, before, after):
    """Return (commits, file_count or None, note or None). `note` explains an unusual case."""
    if before == ZERO_SHA:
        return recent_commits(repo, after), None, "새 브랜치입니다. 최근 커밋 최대 {}개만 표시합니다.".format(
            NEW_BRANCH_SHOWN)
    try:
        comparison = github.compare(repo, before, after)
    except GitHubError as exc:
        if exc.status_code in (404, 422):  # `before` no longer exists: history was rewritten
            return recent_commits(repo, after), None, \
                "히스토리가 다시 쓰였습니다. 최근 커밋 최대 {}개만 표시합니다.".format(NEW_BRANCH_SHOWN)
        raise
    status, commits = comparison.get("status"), comparison.get("commits", [])
    files = len(comparison.get("files", []))
    if status == "behind" or not commits:
        return recent_commits(repo, after), None, \
            "히스토리가 다시 쓰였습니다. 최근 커밋 최대 {}개만 표시합니다.".format(NEW_BRANCH_SHOWN)
    note = "히스토리가 다시 쓰였습니다 (force push)." if status == "diverged" else None
    return commits, files, note


def build_message(repo, branch, pusher, before, after, commits, file_count, note):
    """Return (fallback_text, blocks). All user-facing strings are Korean."""
    total = len(commits)
    shown = commits if total <= MAX_COMMITS_BEFORE_FOLDING else commits[:FOLDED_SHOWN]
    lines = [format_commit(c) for c in shown]
    if len(shown) < total:
        lines.append("… 외 {}개".format(total - len(shown)))

    header = "*{}* 브랜치에 push · 푸셔 {}\n커밋 {}개".format(
        escape_mrkdwn(branch), escape_mrkdwn(pusher), total)
    if note:
        header += "\n:warning: " + note
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": header + "\n" + "\n".join(lines)}}]

    if before == ZERO_SHA or file_count is None:
        link = "<https://github.com/{}/tree/{}|브랜치 보기>".format(repo, after[:12])
        footer = "비교 대상이 없어 변경 파일 수는 표시하지 않습니다 · " + link
    else:
        count = "{}개 이상".format(MAX_COMPARE_FILES) if file_count >= MAX_COMPARE_FILES \
            else "{}개".format(file_count)
        footer = "변경 파일 {} · <https://github.com/{}/compare/{}...{}|비교 보기>".format(
            count, repo, before, after)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    fallback = "{} 브랜치에 push: 커밋 {}개 ({})".format(
        escape_mrkdwn(branch), total, escape_mrkdwn(pusher))
    return fallback, blocks


def run(repo, ref, before, after, pusher, dry_run=False, channel=None):
    branch = branch_name(ref)
    if branch is None:
        print("[notify_push] {} is not a branch; nothing to do".format(ref))
        return 0
    if after == ZERO_SHA:
        print("[notify_push] branch {} was deleted; nothing to do".format(branch))
        return 0
    if before == after:
        print("[notify_push] before and after are the same commit; nothing to do")
        return 0

    commits, file_count, note = fetch_push(repo, before, after)
    if not commits:
        print("[notify_push] no commits found for {}; nothing to do".format(branch))
        return 0
    text, blocks = build_message(repo, branch, pusher, before, after, commits, file_count, note)
    slack.post_message(channel, text, blocks=blocks, dry_run=dry_run)
    if not dry_run:
        print("[notify_push] notified {} commit(s) pushed to {}".format(len(commits), branch))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Notify Slack about a push to the default branch.")
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument("--ref", required=True, help="e.g. refs/heads/main")
    parser.add_argument("--before", required=True, help="SHA before the push (0000... for a new branch)")
    parser.add_argument("--after", required=True, help="SHA after the push")
    parser.add_argument("--pusher", default="unknown", help="who pushed")
    parser.add_argument("--dry-run", action="store_true", help="print the Slack payload; do not post")
    args = parser.parse_args(argv)

    channel = os.environ.get("SLACK_CHANNEL_ID")
    if not channel:
        if not args.dry_run:
            print("error: SLACK_CHANNEL_ID is not set", file=sys.stderr)
            return 1
        channel = "<SLACK_CHANNEL_ID>"
    try:
        return run(args.repo, args.ref, args.before, args.after, args.pusher,
                   dry_run=args.dry_run, channel=channel)
    except (GitHubError, SlackError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
