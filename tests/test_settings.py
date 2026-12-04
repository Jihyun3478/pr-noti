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
