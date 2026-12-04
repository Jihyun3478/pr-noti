"""A 26-file PR shaped like Jihyun3478/pr-noti PR #1 (same paths, +/- counts and patch sizes).

Alphabetical order, as the GitHub files API returns it: tests/ comes before tools/, which is
what used to push every tools/ file out of the diff budget.
"""

PR1_FILES = [
    ('CLAUDE.md', 'modified', 1, 1, 460),
    ('README.md', 'modified', 18, 0, 1501),
    ('config/llm.yml', 'added', 7, 0, 421),
    ('test.txt', 'added', 1, 0, 19),
    ('tests/conftest.py', 'modified', 10, 0, 400),
    ('tests/test_ai_review.py', 'modified', 122, 2, 7542),
    ('tests/test_diffparse.py', 'modified', 60, 2, 3973),
    ('tests/test_llm.py', 'modified', 126, 35, 9517),
    ('tests/test_notify_push.py', 'modified', 1, 1, 369),
    ('tests/test_pr_noti_flow.py', 'modified', 35, 13, 6209),
    ('tests/test_pr_summary.py', 'modified', 340, 6, 18820),
    ('tests/test_review_followup.py', 'modified', 20, 8, 4265),
    ('tests/test_settings.py', 'added', 37, 0, 1333),
    ('tests/test_slack.py', 'modified', 33, 0, 1808),
    ('tests/test_usage.py', 'added', 159, 0, 6659),
    ('tests/test_weekly_metrics.py', 'modified', 101, 1, 5652),
    ('tools/ai_review.py', 'modified', 38, 12, 4650),
    ('tools/common/diffparse.py', 'modified', 87, 11, 4718),
    ('tools/common/github.py', 'modified', 92, 1, 4582),
    ('tools/common/llm.py', 'modified', 57, 19, 5752),
    ('tools/common/settings.py', 'added', 27, 0, 1187),
    ('tools/common/slack.py', 'modified', 26, 13, 3046),
    ('tools/common/usage.py', 'added', 75, 0, 2702),
    ('tools/pr_summary.py', 'modified', 119, 16, 9572),
    ('tools/review_followup.py', 'modified', 10, 5, 2573),
    ('tools/weekly_metrics.py', 'modified', 59, 3, 4196),
]


def pr1_files():
    files = []
    for name, status, additions, deletions, patch_chars in PR1_FILES:
        lines = max(1, patch_chars // 40)
        patch = "@@ -1,1 +1,{} @@\n context\n".format(lines + 1) + "\n".join(
            "+" + "x" * 38 for _ in range(lines))
        files.append({"filename": name, "status": status, "additions": additions,
                      "deletions": deletions, "patch": patch})
    return files
