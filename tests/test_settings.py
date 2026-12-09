import pytest

from tools.common import settings


def write(tmp_path, text):
    path = tmp_path / "llm.yml"
    path.write_text(text, encoding="utf-8")
    return path


def test_shipped_config_is_valid():
    assert settings.resummary_change_percent() == 30.0


@pytest.mark.parametrize("text,expected", [
    ("resummary_change_percent: 50\n", 50.0),
    ("resummary_change_percent: 12.5\n", 12.5),
    ("resummary_change_percent: 0\n", 0.0),
])
def test_reads_the_value(tmp_path, text, expected):
    assert settings.resummary_change_percent(write(tmp_path, text)) == expected


@pytest.mark.parametrize("text", [
    "", "other: 1\n", "resummary_change_percent: -1\n", "resummary_change_percent: lots\n",
    "resummary_change_percent: true\n", "- a list\n", ": : bad yaml [",
])
def test_bad_values_fall_back_to_the_default_with_a_warning(tmp_path, capsys, text):
    assert settings.resummary_change_percent(write(tmp_path, text)) == settings.DEFAULT_RESUMMARY_PERCENT
    err = capsys.readouterr().err
    assert (text.strip() == "" or "other" in text) or "using the default" in err


def test_missing_file_falls_back(tmp_path, capsys):
    assert settings.resummary_change_percent(tmp_path / "nope.yml") == 30.0
    assert "using the default" in capsys.readouterr().err


# ---- diff priority tiers ----------------------------------------------------

def test_shipped_tiers_are_ordered_source_config_test_docs():
    tiers = settings.diff_priority_tiers()
    assert [t["name"] for t in tiers] == ["source", "config", "test", "docs_other"]
    assert "tools/*" in tiers[0]["paths"] and "tests/*" in tiers[0]["exclude"]
    assert "config/*" in tiers[1]["paths"] and ".github/*" in tiers[1]["paths"]


def test_tiers_are_read_from_the_given_file(tmp_path):
    path = write(tmp_path, "diff_priority_tiers:\n  - name: a\n    paths: ['x/*']\n"
                           "  - name: b\n    paths: ['y/*']\n    exclude: ['y/z/*']\n")
    assert settings.diff_priority_tiers(path) == [
        {"name": "a", "paths": ["x/*"], "exclude": []},
        {"name": "b", "paths": ["y/*"], "exclude": ["y/z/*"]}]


@pytest.mark.parametrize("text", [
    "other: 1\n", "diff_priority_tiers:\n", "diff_priority_tiers: []\n",
])
def test_absent_or_empty_tiers_mean_off_without_a_warning(tmp_path, capsys, text):
    assert settings.diff_priority_tiers(write(tmp_path, text)) == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("text", [
    "diff_priority_tiers: nope\n",
    "diff_priority_tiers:\n  - just a string\n",
    "diff_priority_tiers:\n  - name: a\n",                                   # no paths
    "diff_priority_tiers:\n  - name: a\n    paths: 'x/*'\n",                 # paths not a list
    "diff_priority_tiers:\n  - name: a\n    paths: ['x/*']\n    exclude: [1]\n",
    "diff_priority_tiers:\n  - name: 3\n    paths: ['x/*']\n",
    ": : bad yaml [",
])
def test_invalid_tiers_turn_the_feature_off_with_a_warning(tmp_path, capsys, text):
    assert settings.diff_priority_tiers(write(tmp_path, text)) == []
    assert "tiers are off" in capsys.readouterr().err


def test_missing_file_turns_tiers_off(tmp_path, capsys):
    assert settings.diff_priority_tiers(tmp_path / "nope.yml") == []
    assert "tiers are off" in capsys.readouterr().err


# ---- ai_review limits ---------------------------------------------------------

def test_shipped_ai_review_limits():
    assert settings.ai_review_limits() == {
        "max_findings": 3, "title_chars": 60, "reason_chars": 200, "evidence_chars": 120}


def test_ai_review_limits_are_read_from_the_file(tmp_path):
    path = write(tmp_path, "ai_review:\n  max_findings: 2\n  title_chars: 40\n"
                           "  reason_chars: 150\n  evidence_chars: 90\n")
    assert settings.ai_review_limits(path) == {
        "max_findings": 2, "title_chars": 40, "reason_chars": 150, "evidence_chars": 90}


def test_missing_keys_use_the_defaults_without_a_warning(tmp_path, capsys):
    got = settings.ai_review_limits(write(tmp_path, "ai_review:\n  max_findings: 1\n"))
    assert got["max_findings"] == 1 and got["reason_chars"] == 200
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("value", ["0", "-3", "'many'", "true", "1.5", "[1]"])
def test_bad_limit_values_fall_back_with_a_warning(tmp_path, capsys, value):
    got = settings.ai_review_limits(write(tmp_path, "ai_review:\n  title_chars: {}\n".format(value)))
    assert got["title_chars"] == 60
    assert "ai_review.title_chars must be a positive integer" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["", "ai_review: 3\n", ": : bad ["])
def test_missing_or_broken_section_gives_the_defaults(tmp_path, text):
    assert settings.ai_review_limits(write(tmp_path, text)) == settings.DEFAULT_AI_REVIEW_LIMITS


def test_missing_file_gives_the_defaults(tmp_path):
    assert settings.ai_review_limits(tmp_path / "nope.yml") == settings.DEFAULT_AI_REVIEW_LIMITS


# ---- optional path filters ----------------------------------------------------------

def test_shipped_config_has_both_keys_empty():
    assert settings.diff_filter_globs() == {"exclude_extra": [], "skip_exempt": []}


def test_both_lists_are_read(tmp_path):
    path = write(tmp_path, "diff_exclude_extra_globs: ['*.sql', 'legacy/*']\n"
                           "skip_exempt_globs: ['*application*.yaml']\n")
    assert settings.diff_filter_globs(path) == {
        "exclude_extra": ["*.sql", "legacy/*"], "skip_exempt": ["*application*.yaml"]}


@pytest.mark.parametrize("text", ["", "other: 1\n", "diff_exclude_extra_globs:\n",
                                  "diff_exclude_extra_globs: []\nskip_exempt_globs: []\n"])
def test_absent_null_or_empty_keys_are_empty_lists_without_a_warning(tmp_path, capsys, text):
    assert settings.diff_filter_globs(write(tmp_path, text)) == {"exclude_extra": [], "skip_exempt": []}
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("value", ["'*.sql'", "3", "true", "{a: 1}", "[1, 2]", "['ok', '']", "['ok', null]"])
def test_a_bad_value_is_ignored_with_a_warning_for_that_key_only(tmp_path, capsys, value):
    path = write(tmp_path, "diff_exclude_extra_globs: {}\nskip_exempt_globs: ['keep/*']\n".format(value))
    got = settings.diff_filter_globs(path)
    assert got == {"exclude_extra": [], "skip_exempt": ["keep/*"]}
    assert "diff_exclude_extra_globs must be a list of non-empty strings; ignoring it" in capsys.readouterr().err


def test_a_bad_skip_key_leaves_the_exclude_key_working(tmp_path, capsys):
    path = write(tmp_path, "diff_exclude_extra_globs: ['a/*']\nskip_exempt_globs: nope\n")
    assert settings.diff_filter_globs(path) == {"exclude_extra": ["a/*"], "skip_exempt": []}
    assert "skip_exempt_globs must be a list" in capsys.readouterr().err


@pytest.mark.parametrize("text", [": : bad yaml [", "- just\n- a list\n", "3\n"])
def test_broken_or_non_mapping_files_give_empty_lists(tmp_path, text):
    assert settings.diff_filter_globs(write(tmp_path, text)) == {"exclude_extra": [], "skip_exempt": []}


def test_missing_file_gives_empty_lists_with_a_warning(tmp_path, capsys):
    assert settings.diff_filter_globs(tmp_path / "nope.yml") == {"exclude_extra": [], "skip_exempt": []}
    assert "extra path filters are off" in capsys.readouterr().err


# ---- protected paths ----------------------------------------------------------------

def test_shipped_config_has_no_protected_paths():
    assert settings.protected_path_globs() == []


def test_protected_paths_are_read(tmp_path):
    path = write(tmp_path, "protected_path_globs: ['db/migration/V*.sql']\n")
    assert settings.protected_path_globs(path) == ["db/migration/V*.sql"]


@pytest.mark.parametrize("text", ["", "other: 1\n", "protected_path_globs:\n", "protected_path_globs: []\n"])
def test_absent_or_empty_protected_paths_are_off_without_a_warning(tmp_path, capsys, text):
    assert settings.protected_path_globs(write(tmp_path, text)) == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("value", ["'*.sql'", "3", "true", "{a: 1}", "[1]", "['ok', '']"])
def test_bad_protected_paths_are_ignored_with_a_warning(tmp_path, capsys, value):
    assert settings.protected_path_globs(write(tmp_path, "protected_path_globs: {}\n".format(value))) == []
    assert "protected_path_globs must be a list of non-empty strings" in capsys.readouterr().err


def test_missing_file_turns_the_protected_path_check_off(tmp_path, capsys):
    assert settings.protected_path_globs(tmp_path / "nope.yml") == []
    assert "protected path check is off" in capsys.readouterr().err
