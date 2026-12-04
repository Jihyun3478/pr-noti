import pytest

from tools.common.diffparse import (
    docs_or_config_only, exclusion_reason, filter_for_llm, is_docs_or_config, is_reviewable,
    parse_patch, truncate_for_llm,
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
