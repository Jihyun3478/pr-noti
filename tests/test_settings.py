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
