import pytest

from tools.common.diffparse import (
    docs_or_config_only, exclusion_reason, filter_for_llm, is_docs_or_config, is_reviewable,
    file_tier, parse_patch, prioritize, render_for_llm, truncate_for_llm,
)

MULTI_HUNK = """\
@@ -1,4 +1,5 @@
 line1
-old2
+new2
+new2b
 line3
 line4
@@ -10,3 +11,4 @@ def foo():
 ctx
+added
 ctx2
 ctx3"""


def test_multiple_hunks():
    result = parse_patch(MULTI_HUNK)
    assert result["added_lines"] == {2, 3, 12}
    assert result["hunks"] == [(1, 5), (11, 14)]


def test_delete_only_hunk_has_no_added_lines_but_is_recorded():
    patch = "@@ -5,3 +4,0 @@\n-a\n-b\n-c"
    result = parse_patch(patch)
    assert result["added_lines"] == set()
    assert result["hunks"] == [(5, 5)]  # where the deleted text used to sit


def test_delete_only_hunk_between_normal_hunks_keeps_numbering():
    patch = (
        "@@ -1,2 +1,2 @@\n a\n-b\n+B\n"
        "@@ -10,2 +9,0 @@\n-x\n-y\n"
        "@@ -20,1 +18,2 @@\n z\n+w"
    )
    result = parse_patch(patch)
    assert result["added_lines"] == {2, 19}
    assert result["hunks"] == [(1, 2), (10, 10), (18, 19)]


def test_new_file():
    result = parse_patch("@@ -0,0 +1,3 @@\n+a\n+b\n+c")
    assert result["added_lines"] == {1, 2, 3}
    assert result["hunks"] == [(1, 3)]


def test_header_without_counts_means_one_line():
    result = parse_patch("@@ -1 +1 @@\n-old\n+new")
    assert result["added_lines"] == {1}
    assert result["hunks"] == [(1, 1)]


def test_no_newline_marker_does_not_shift_lines():
    patch = "@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file"
    assert parse_patch(patch)["added_lines"] == {2}


def test_content_starting_with_dashes_is_still_a_deleted_line():
    patch = "@@ -1,3 +1,2 @@\n a\n--- deleted comment\n b"
    assert parse_patch(patch)["added_lines"] == set()
    patch = "@@ -1,2 +1,3 @@\n a\n+++ added text\n b"
    assert parse_patch(patch)["added_lines"] == {2}


@pytest.mark.parametrize("patch", [None, ""])
def test_empty_patch(patch):
    assert parse_patch(patch) == {"added_lines": set(), "hunks": []}


@pytest.mark.parametrize("path", [
    "package-lock.json", "web/yarn.lock", "pnpm-lock.yaml", "poetry.lock", "go.sum",
    "Cargo.lock", "Gemfile.lock", "static/app.min.js", "css/site.min.css",
    "img/logo.PNG", "a/b/photo.jpeg", "icons/x.svg", "api/user.pb.go", "x_pb2.py",
    "src/Foo.generated.ts", "node_modules/x/index.js", "web/dist/bundle.js",
    "src/generated/Api.java", "web/__snapshots__/App.test.js.snap", "a/b.snap",
    "libs/app.jar", "docs/spec.pdf", "fonts/x.woff2", "static/app.js.map", "data/cache.sqlite",
])
def test_not_reviewable(path):
    assert is_reviewable(path) is False


@pytest.mark.parametrize("path", [
    "src/main/java/App.java", "tools/common/github.py", "README.md", "Dockerfile",
    ".github/workflows/pr-noti.yml", "src/lockfile_utils.py", "docs/distribution.md",
    "src/snapshots/Snapshotter.java", "src/main/Map.java",
])
def test_reviewable(path):
    assert is_reviewable(path) is True


def _file(name, patch, **extra):
    return {"filename": name, "status": "modified", "additions": 1, "deletions": 0,
            "patch": patch, **extra}


def test_truncate_small_input_is_kept_whole():
    out = truncate_for_llm([_file("a.py", "@@ -1 +1 @@\n+x")], 10_000)
    assert "### a.py" in out
    assert "+x" in out
    assert "truncated" not in out


@pytest.mark.parametrize("max_chars", [50, 300, 1_000, 5_000])
def test_truncate_never_exceeds_limit(max_chars):
    files = [_file("f{}.py".format(i), "+" + "x" * 3_000) for i in range(6)]
    assert len(truncate_for_llm(files, max_chars)) <= max_chars


def test_one_huge_file_cannot_crowd_out_the_next():
    files = [_file("big.py", "+" + "x" * 50_000), _file("small.py", "+y")]
    out = truncate_for_llm(files, 4_000)
    assert "[truncated]" in out
    assert "### small.py" in out
    assert len(out) <= 4_000


def test_truncate_lists_omitted_files():
    files = [_file("f{}.py".format(i), "+" + "x" * 900) for i in range(10)]
    out = truncate_for_llm(files, 2_000)
    assert "more file(s) omitted" in out
    assert len(out) <= 2_000


def test_truncate_handles_missing_patch_and_zero_budget():
    out = truncate_for_llm([_file("bin.dat", None)], 1_000)
    assert "(no textual patch)" in out
    assert truncate_for_llm([_file("a.py", "+x")], 0) == ""


@pytest.mark.parametrize("path,reason", [
    ("yarn.lock", "lockfile"), ("a.min.js", "minified"), ("a.js.map", "minified"),
    ("logo.png", "image"), ("lib.jar", "binary"), ("x.pb.go", "generated"),
    ("dist/a.js", "generated"), ("__snapshots__/a.snap", "snapshot"), ("src/A.java", None),
])
def test_exclusion_reason_names_the_category(path, reason):
    assert exclusion_reason(path) == reason


def test_filter_for_llm_logs_counts_by_category_but_no_paths(capsys):
    files = [_file(name, "+x") for name in [
        "src/A.java", "yarn.lock", "package-lock.json", "a.min.js", "logo.png", "lib.jar",
        "__snapshots__/a.snap", "gen/Api.generated.ts"]]
    kept = filter_for_llm(files, "t")
    assert [f["filename"] for f in kept] == ["src/A.java"]
    err = capsys.readouterr().err
    assert "[t] excluded 7 of 8 file(s)" in err
    assert "lockfile=2" in err and "minified=1" in err and "image=1" in err
    assert "binary=1" in err and "snapshot=1" in err and "generated=1" in err
    assert "yarn.lock" not in err and "Api.generated" not in err  # counts only


def test_filter_for_llm_is_silent_when_nothing_is_excluded(capsys):
    assert len(filter_for_llm([_file("src/A.java", "+x")], "t")) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("path", [
    "README.md", "docs/guide/setup.txt", "src/main/resources/application.yml",
    "application.properties", "package.json", ".github/workflows/ci.yml", "LICENSE",
    "a/b/settings.TOML", ".gitignore", ".env.example",
])
def test_docs_and_config_files(path):
    assert is_docs_or_config(path) is True


@pytest.mark.parametrize("path", [
    "src/App.java", "mapper/OrderMapper.xml", "db/V3__add_column.sql", "Dockerfile",
    "scripts/deploy.sh", "src/main/resources/schema.sql", "tools/readme_parser.py",
])
def test_code_like_files_are_not_docs_or_config(path):
    assert is_docs_or_config(path) is False


def test_docs_or_config_only_rules():
    mk = lambda *names: [{"filename": n} for n in names]  # noqa: E731
    assert docs_or_config_only(mk("README.md", "app.yml")) is True
    assert docs_or_config_only(mk("README.md", "yarn.lock", "logo.png")) is True  # excluded files don't count
    assert docs_or_config_only(mk("README.md", "src/App.java")) is False
    assert docs_or_config_only(mk("yarn.lock")) is False  # no docs/config at all
    assert docs_or_config_only([]) is False


# ---- priority tiers, file list and omission notice --------------------------

TIERS = [
    {"name": "source", "paths": ["tools/*", "src/*"], "exclude": ["src/test/*"]},
    {"name": "config", "paths": ["config/*", ".github/*"], "exclude": []},
    {"name": "test", "paths": ["tests/*", "src/test/*"], "exclude": []},
    {"name": "docs_other", "paths": ["*"], "exclude": []},
]


def sized(name, added=1, deleted=0, patch_chars=50):
    body = "@@ -1 +1 @@\n+" + "x" * patch_chars
    return {"filename": name, "status": "modified", "additions": added, "deletions": deleted,
            "patch": body}


@pytest.mark.parametrize("path,tier", [
    ("tools/common/llm.py", 0), ("src/main/java/A.java", 0), ("src/test/java/ATest.java", 2),
    ("config/llm.yml", 1), (".github/workflows/x.yml", 1), ("tests/test_a.py", 2),
    ("README.md", 3), ("CLAUDE.md", 3), ("unknown/thing.bin", 3),
])
def test_file_tier_by_path_rules(path, tier):
    assert file_tier(path, TIERS) == tier


def test_file_tier_without_tiers_and_without_a_catch_all():
    assert file_tier("tools/a.py", []) == 0           # no tiers: everything shares one tier
    assert file_tier("x.md", TIERS[:2]) == 2          # no match: after the last tier


def test_prioritize_orders_by_tier_then_changed_lines_then_path():
    files = [sized("tests/t1.py", 500), sized("README.md", 900), sized("config/a.yml", 5),
             sized("tools/small.py", 2), sized("tools/big.py", 30, 10), sized("tools/a_tie.py", 2),
             sized("tools/b_tie.py", 1, 1)]
    assert [f["filename"] for f in prioritize(files, TIERS)] == [
        "tools/big.py", "tools/a_tie.py", "tools/b_tie.py", "tools/small.py",   # 40, then 2/2/2 by path
        "config/a.yml", "tests/t1.py", "README.md"]


def test_prioritize_is_deterministic_for_any_input_order():
    import random
    files = [sized("tools/a%d.py" % i, i % 3) for i in range(12)] + [sized("tests/t%d.py" % i, 1) for i in range(5)]
    expected = [f["filename"] for f in prioritize(files, TIERS)]
    for seed in range(5):
        shuffled = files[:]
        random.Random(seed).shuffle(shuffled)
        assert [f["filename"] for f in prioritize(shuffled, TIERS)] == expected


def test_prioritize_without_tiers_only_uses_size_then_path():
    files = [sized("b.py", 1), sized("a.py", 1), sized("c.py", 9)]
    assert [f["filename"] for f in prioritize(files, [])] == ["c.py", "a.py", "b.py"]


def test_render_lists_every_file_first_and_marks_status():
    files = [sized("tools/a.py", 3, 1), sized("tests/t.py", 2, 0)]
    text, stats = render_for_llm(files, 10_000, TIERS)
    assert stats == {"included": 2, "omitted": 0, "truncated": 0}
    head = text.split("### ", 1)[0]
    assert "Changed files (2 total" in head
    assert "- tools/a.py (+3 -1) [포함]" in head and "- tests/t.py (+2 -0) [포함]" in head
    assert text.index("### tools/a.py") < text.index("### tests/t.py")   # diffs follow list order
    assert "생략" not in text.split("### ", 1)[0].replace("[포함]", "")  # no omission wording


def test_render_with_an_ample_budget_omits_nothing():
    files = [sized("tools/f%d.py" % i, 1, 0, 100) for i in range(20)]
    text, stats = render_for_llm(files, 40_000, TIERS)
    assert stats["omitted"] == 0 and stats["included"] == 20
    assert "diff가 생략됨" not in text and "omitted" not in text.split("### ", 1)[0]


def test_render_marks_omitted_and_cut_files_and_adds_the_notice():
    files = [sized("tools/big.py", 500, 0, 5_000)] + [sized("tests/t%d.py" % i, 1, 0, 600) for i in range(6)]
    text, stats = render_for_llm(files, 4_000, TIERS)
    head = text.split("### ", 1)[0]
    assert stats["omitted"] >= 1 and stats["included"] >= 1
    assert "- tools/big.py (+500 -0) [일부 잘림]" in head
    assert head.count("[생략]") == stats["omitted"]
    assert "일부 파일의 diff가 생략됨. 생략된 파일은 근거 없이 판단하지 말 것." in head
    assert all("### tests/t%d.py" % i not in text for i in range(6) if "tests/t%d.py (+1 -0) [생략]" % i in head)


def test_render_lists_files_without_a_diff_even_when_the_budget_is_tiny():
    files = [sized("tools/a.py", 1, 0, 5_000), sized("tools/b.py", 1, 0, 5_000)]
    text, stats = render_for_llm(files, 300, TIERS)
    assert "tools/a.py" in text and "tools/b.py" in text
    assert stats["omitted"] >= 1


def test_file_list_has_its_own_limit_and_counts_the_rest():
    files = [sized("tools/f%03d.py" % i, 1, 0, 10) for i in range(250)]
    text, stats = render_for_llm(files, 40_000, TIERS, list_limit=200)
    head = text.split("### ", 1)[0]
    assert head.count("\n- tools/") == 200
    assert "- ... and 50 more file(s) not listed here" in head
    assert "Changed files (250 total" in head


def test_file_list_does_not_eat_the_diff_budget():
    files = [sized("tools/f%03d.py" % i, 1, 0, 10) for i in range(200)]
    with_list, _ = render_for_llm(files, 30_000, TIERS)
    diffs_only = truncate_for_llm(prioritize(files, TIERS), 30_000)
    assert with_list.endswith(diffs_only)           # same diffs; the list sits in front of them


def test_long_paths_are_clipped_in_the_list_only():
    long = "tools/" + "d" * 400 + ".py"
    text, _ = render_for_llm([sized(long)], 10_000, TIERS)
    head, body = text.split("### ", 1)
    assert "d" * 400 not in head and "..." in head
    assert "d" * 400 in body                        # the diff header keeps the real path


def test_filtered_out_files_are_mentioned_by_count_only():
    text, _ = render_for_llm([sized("tools/a.py")], 10_000, TIERS, filtered_out=3)
    assert "3 file(s) such as lockfiles or binaries were filtered out" in text


def test_render_logs_counts_but_no_paths(capsys):
    files = [sized("tools/secret_name.py", 5, 0, 5_000), sized("tools/mid_name.py", 4, 0, 5_000),
             sized("tests/other_name.py", 1, 0, 5_000)]
    render_for_llm(files, 1_500, TIERS, tag="ai_review")
    err = capsys.readouterr().err
    assert "[ai_review] diff budget: included 2 file(s), omitted 1" in err
    assert "secret_name" not in err and "other_name" not in err and "mid_name" not in err


def test_render_of_no_files_is_empty():
    assert render_for_llm([], 10_000, TIERS)[0] == ""


def test_truncate_for_llm_keeps_its_old_behaviour_and_order():
    files = [sized("z.py", 1), sized("a.py", 1)]
    out = truncate_for_llm(files, 10_000)
    assert out.index("### z.py") < out.index("### a.py")        # given order, no sorting


def test_render_applies_the_priority_order_to_the_list_and_the_diffs():
    files = [sized("README.md", 99), sized("tests/t.py", 50), sized("tools/a.py", 1)]  # worst first
    text, _ = render_for_llm(files, 10_000, TIERS)
    head = text.split("### ", 1)[0]
    assert head.index("tools/a.py") < head.index("tests/t.py") < head.index("README.md")
    assert text.index("### tools/a.py") < text.index("### tests/t.py") < text.index("### README.md")


# ---- extra exclusion globs (config/llm.yml: diff_exclude_extra_globs) -----------------

@pytest.mark.parametrize("path,globs,expected", [
    ("db/migrations/V1__init.sql", ["*/migrations/*"], "extra"),
    ("legacy/old.py", ["legacy/*"], "extra"),
    ("data/export.csv", ["*.csv", "*.sql"], "extra"),
    ("src/App.java", ["*.sql", "legacy/*"], None),           # no pattern matches
    ("Legacy/old.py", ["legacy/*"], None),                     # matching is case-sensitive
    ("yarn.lock", ["*.lock"], "lockfile"),                     # a built-in rule keeps its own name
    ("logo.png", ["*.png"], "image"),
])
def test_exclusion_reason_with_extra_globs(path, globs, expected):
    assert exclusion_reason(path, globs) == expected


def test_no_extra_globs_means_exactly_the_old_behaviour():
    for path in ["src/A.java", "db/migrations/V1.sql", "yarn.lock", "x.min.js", "README.md"]:
        assert exclusion_reason(path) == exclusion_reason(path, []) == exclusion_reason(path, ())
        assert is_reviewable(path) == is_reviewable(path, [])


def test_is_reviewable_honours_extra_globs():
    assert is_reviewable("db/migrations/V1.sql") is True
    assert is_reviewable("db/migrations/V1.sql", ["*/migrations/*"]) is False


def test_filter_for_llm_with_extra_globs_counts_them_with_the_built_in_exclusions(capsys):
    files = [_file(n, "+x") for n in ["src/A.java", "yarn.lock", "legacy/a.py", "legacy/b.py", "x.sql"]]
    kept = filter_for_llm(files, "t", ["legacy/*", "*.sql"])
    assert [f["filename"] for f in kept] == ["src/A.java"]
    err = capsys.readouterr().err
    assert "[t] excluded 4 of 5 file(s) from LLM input (extra=3, lockfile=1)" in err   # one total
    for leaked in ("legacy", "x.sql", "yarn.lock", "a.py"):
        assert leaked not in err


def test_filter_for_llm_without_extra_globs_is_unchanged(capsys):
    files = [_file(n, "+x") for n in ["src/A.java", "yarn.lock", "legacy/a.py"]]
    assert [f["filename"] for f in filter_for_llm(files, "t")] == ["src/A.java", "legacy/a.py"]
    assert "excluded 1 of 3 file(s) from LLM input (lockfile=1)" in capsys.readouterr().err


def test_docs_or_config_only_counts_extra_excluded_files_as_not_code():
    mk = lambda *names: [{"filename": n} for n in names]  # noqa: E731
    assert docs_or_config_only(mk("README.md", "data/big.csv")) is False             # csv is "code" today
    assert docs_or_config_only(mk("README.md", "data/big.csv"), exclude_extra=["*.csv"]) is True
    assert docs_or_config_only(mk("data/big.csv"), exclude_extra=["*.csv"]) is False   # nothing docs/config


# ---- skip exemptions (config/llm.yml: skip_exempt_globs) -------------------------------

@pytest.mark.parametrize("path,exempt,expected", [
    ("src/main/resources/application.yaml", [], True),                       # config by default
    ("src/main/resources/application.yaml", ["*application*.yaml"], False),
    ("application.yaml", ["*application*.yaml"], False),                     # root level too
    ("src/main/resources/application-prod.yml", ["*application*.yaml"], True),   # other extension
    ("config/llm.yml", ["*application*.yaml"], True),
    ("README.md", ["*application*.yaml"], True),                              # unrelated docs stay docs
    ("src/main/resources/application.yaml", ["src/main/resources/*"], False),
    ("src/main/resources/Application.yaml", ["*application*"], True),         # case-sensitive
])
def test_is_docs_or_config_with_exemptions(path, exempt, expected):
    assert is_docs_or_config(path, exempt) is expected


def test_no_exemptions_means_exactly_the_old_behaviour():
    for path in ["README.md", "app.yml", "docs/a.txt", "src/App.java", "db/V1.sql", "x.properties"]:
        assert is_docs_or_config(path) == is_docs_or_config(path, []) == is_docs_or_config(path, ())


def test_an_exempt_file_makes_a_config_only_pr_not_docs_only():
    mk = lambda *names: [{"filename": n} for n in names]  # noqa: E731
    only_yaml = mk("src/main/resources/application.yaml")
    assert docs_or_config_only(only_yaml) is True
    assert docs_or_config_only(only_yaml, skip_exempt=["*application*.yaml"]) is False
    assert docs_or_config_only(mk("README.md", "application.yaml"), skip_exempt=["*application*.yaml"]) is False
    assert docs_or_config_only(mk("README.md", "app.yml"), skip_exempt=["*application*.yaml"]) is True
