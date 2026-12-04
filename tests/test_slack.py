import json

import pytest
import requests

from tests.conftest import SLACK_SECRET, FakeResponse, assert_no_secrets
from tools.common import slack
from tools.common.slack import SlackError


def ok(ts="1700000000.000100"):
    return FakeResponse(200, {"ok": True, "ts": ts})


def test_escape_mrkdwn_neutralizes_slack_markup():
    assert slack.escape_mrkdwn("<!channel> & <@U1> <http://x|y>") == \
        "&lt;!channel&gt; &amp; &lt;@U1&gt; &lt;http://x|y&gt;"


def test_returns_ts_and_sends_payload(http):
    http.queue(ok("111.222"))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
    ts = slack.post_message("C123", "hello", blocks=blocks, thread_ts="100.1")
    assert ts == "111.222"

    call = http.calls[0]
    assert call["url"] == "https://slack.com/api/chat.postMessage"
    assert call["headers"]["Authorization"] == "Bearer " + SLACK_SECRET
    assert call["json"] == {
        "channel": "C123", "text": "hello", "blocks": blocks, "thread_ts": "100.1",
    }


def test_optional_fields_are_omitted(http):
    http.queue(ok())
    slack.post_message("C123", "hello")
    assert http.calls[0]["json"] == {"channel": "C123", "text": "hello"}


def test_retries_after_429_using_retry_after(http, sleeps):
    http.queue(FakeResponse(429, {}, headers={"Retry-After": "3"}), ok("9.9"))
    assert slack.post_message("C1", "x") == "9.9"
    assert len(http.calls) == 2
    assert sleeps == [3.0]


def test_gives_up_when_429_persists(http, sleeps):
    http.queue(*[FakeResponse(429, {}, headers={"Retry-After": "1"}) for _ in range(4)])
    with pytest.raises(SlackError) as exc_info:
        slack.post_message("C1", "x")
    assert exc_info.value.error == "ratelimited"
    assert len(http.calls) == 4  # first try + 3 retries
    assert sleeps == [1.0, 1.0, 1.0]


def test_ok_false_raises_with_error_code(http):
    http.queue(FakeResponse(200, {"ok": False, "error": "channel_not_found"}))
    with pytest.raises(SlackError, match="channel_not_found") as exc_info:
        slack.post_message("CX", "x")
    assert exc_info.value.error == "channel_not_found"
    assert len(http.calls) == 1


def test_http_error_and_bad_json_raise(http):
    http.queue(FakeResponse(500, {}))
    with pytest.raises(SlackError, match="HTTP 500"):
        slack.post_message("C1", "x")
    http.queue(FakeResponse(200, invalid_json=True, text="<html>"))
    with pytest.raises(SlackError, match="non-JSON"):
        slack.post_message("C1", "x")


def test_missing_token_raises(http, monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    with pytest.raises(SlackError, match="SLACK_BOT_TOKEN"):
        slack.post_message("C1", "x")
    assert http.calls == []


def test_dry_run_prints_payload_and_sends_nothing(http, capsys, monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN")  # dry-run must not need a token
    ts = slack.post_message("C1", "안녕하세요", thread_ts="5.5", dry_run=True)
    assert ts == "dry-run"
    assert http.calls == []
    out = capsys.readouterr().out
    payload = json.loads(out.split("\n", 1)[1])
    assert payload == {"channel": "C1", "text": "안녕하세요", "thread_ts": "5.5"}


def test_token_never_appears_in_output_or_errors(http, capsys, caplog):
    http.queue(FakeResponse(429, {}, headers={"Retry-After": "1"}), ok())
    slack.post_message("C1", "hello")
    http.queue(FakeResponse(200, {"ok": False, "error": "invalid_auth"}))
    with pytest.raises(SlackError) as bad_auth:
        slack.post_message("C1", "hello")
    http.queue(requests.ConnectionError("down"))
    with pytest.raises(SlackError) as network:
        slack.post_message("C1", "hello")
    slack.post_message("C1", "hello", dry_run=True)

    out, err = capsys.readouterr()
    assert_no_secrets(out, err, caplog.text, str(bad_auth.value), repr(bad_auth.value),
                      str(network.value))


# ---- chat.update ----------------------------------------------------------

def test_update_message_sends_channel_ts_text_and_blocks(http):
    http.queue(FakeResponse(200, {"ok": True, "channel": "C123", "ts": "111.222", "text": "t"}))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
    assert slack.update_message("C123", "111.222", "t", blocks=blocks) == "111.222"
    call = http.calls[0]
    assert call["url"] == "https://slack.com/api/chat.update"
    assert call["headers"]["Authorization"] == "Bearer " + SLACK_SECRET
    assert call["json"] == {"channel": "C123", "ts": "111.222", "text": "t", "blocks": blocks}


def test_update_message_without_blocks_sends_empty_list(http):
    http.queue(ok("1.1"))
    slack.update_message("C123", "1.1", "t")
    assert http.calls[0]["json"]["blocks"] == []  # omitting it would keep the old blocks


def test_update_message_errors_carry_the_code_and_no_secret(http):
    http.queue(FakeResponse(200, {"ok": False, "error": "message_not_found"}))
    with pytest.raises(SlackError, match="message_not_found") as exc_info:
        slack.update_message("C1", "1.1", "t")
    assert exc_info.value.error == "message_not_found"
    assert_no_secrets(str(exc_info.value))


def test_update_message_dry_run_sends_nothing(http, capsys):
    assert slack.update_message("C1", "1.1", "t", dry_run=True) == "dry-run"
    out = capsys.readouterr().out
    assert "[dry-run] chat.update" in out and http.calls == []
    assert_no_secrets(out)
