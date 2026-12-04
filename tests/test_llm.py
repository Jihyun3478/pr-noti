import json

import pytest
import requests

from tests.conftest import LLM_SECRET, FakeResponse, assert_no_secrets
from tools.common import llm
from tools.common.llm import LLMError


def reply(text, input_tokens=11, output_tokens=22, stop_reason="end_turn"):
    return FakeResponse(200, {
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    })


def test_returns_parsed_dict_and_logs_tokens(http, capsys):
    http.queue(reply('{"summary": "ok", "n": 1}', 120, 34))
    result = llm.call_json("sys", "user", ["summary"], max_tokens=256)
    assert result == {"summary": "ok", "n": 1}

    err = capsys.readouterr().err
    assert err.count("\n") == 1  # exactly one line per call
    assert "input_tokens=120" in err and "output_tokens=34" in err and "max_tokens=256" in err
    assert llm.usage_records() == [
        {"model": "test-model", "input_tokens": 120, "output_tokens": 34, "max_tokens": 256}]

    call = http.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"]["x-api-key"] == LLM_SECRET
    assert call["json"] == {
        "model": "test-model",  # from LLM_MODEL, not hardcoded
        "max_tokens": 256,
        "system": "sys",
        "messages": [{"role": "user", "content": "user"}],
    }


def test_strips_markdown_code_fence(http):
    http.queue(reply('```json\n{"a": 1}\n```'))
    assert llm.call_json("s", "u", ["a"], max_tokens=100) == {"a": 1}


def test_invalid_json_is_not_retried(http):
    """A second call would pay for the tokens again; the output is simply discarded."""
    http.queue(reply("Sure! Here you go"), reply('{"a": 1}'))
    with pytest.raises(LLMError, match="not valid JSON"):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    assert len(http.calls) == 1


def test_missing_required_key_is_not_retried(http):
    http.queue(reply('{"b": 1}'), reply('{"a": 1, "b": 1}'))
    with pytest.raises(LLMError, match="missing keys: a"):
        llm.call_json("s", "u", ["a", "b"], max_tokens=100)
    assert len(http.calls) == 1


def test_non_object_json_is_rejected(http):
    http.queue(reply("[1, 2]"))
    with pytest.raises(LLMError, match="not an object"):
        llm.call_json("s", "u", [], max_tokens=100)
    assert len(http.calls) == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503, 529])
def test_transient_http_error_is_retried_once(http, status):
    http.queue(FakeResponse(status, {"error": {"message": "busy"}}), reply('{"a": 1}'))
    assert llm.call_json("s", "u", ["a"], max_tokens=100) == {"a": 1}
    assert len(http.calls) == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_transient_error_twice_gives_up_after_one_retry(http, status):
    http.queue(*[FakeResponse(status, {"error": {"message": "busy"}}) for _ in range(5)])
    with pytest.raises(LLMError, match="after 2 attempts"):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    assert len(http.calls) == 2  # never a third try


@pytest.mark.parametrize("status,body", [
    (400, {"error": {"type": "invalid_request_error",
                     "message": "Your credit balance is too low to access the Anthropic API."}}),
    (401, {"error": {"message": "invalid x-api-key"}}),
    (403, {"error": {"message": "forbidden"}}),
    (404, {"error": {"message": "model not found"}}),
])
def test_client_errors_are_not_retried(http, status, body):
    http.queue(FakeResponse(status, body), reply('{"a": 1}'))
    with pytest.raises(LLMError, match="HTTP {}".format(status)):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    assert len(http.calls) == 1


def test_timeouts_and_connection_errors_are_not_retried(http):
    """A timed-out request may already have been processed and billed."""
    http.queue(requests.ReadTimeout("slow"), reply('{"a": 1}'))
    with pytest.raises(LLMError, match="ReadTimeout"):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    assert len(http.calls) == 1


def test_auth_error_is_not_retried(http):
    http.queue(FakeResponse(401, {"error": {"message": "invalid x-api-key"}}))
    with pytest.raises(LLMError, match="HTTP 401"):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    assert len(http.calls) == 1


@pytest.mark.parametrize("bad", [None, 0, -5, "100", True, 1.5])
def test_max_tokens_is_required_and_validated(http, bad):
    with pytest.raises(LLMError, match="max_tokens"):
        llm.call_json("s", "u", ["a"], max_tokens=bad)
    assert http.calls == []


def test_max_tokens_has_no_default():
    with pytest.raises(TypeError):
        llm.call_json("s", "u", ["a"])


def test_usage_is_recorded_per_call_even_when_the_output_is_discarded(http):
    http.queue(reply("not json", 500, 7))
    with pytest.raises(LLMError):
        llm.call_json("s", "u", ["a"], max_tokens=64)
    http.queue(reply('{"a": 1}', 600, 9))
    llm.call_json("s", "u", ["a"], max_tokens=128)
    assert [(r["input_tokens"], r["output_tokens"], r["max_tokens"]) for r in llm.usage_records()] == [
        (500, 7, 64), (600, 9, 128)]  # the discarded response was billed too


def test_usage_tolerates_missing_or_odd_fields(http):
    http.queue(FakeResponse(200, {"content": [{"type": "text", "text": '{"a": 1}'}]}))
    http.queue(FakeResponse(200, {"content": [{"type": "text", "text": '{"a": 1}'}],
                                  "usage": {"input_tokens": "many", "output_tokens": None}}))
    llm.call_json("s", "u", ["a"], max_tokens=10)
    llm.call_json("s", "u", ["a"], max_tokens=10)
    assert [(r["input_tokens"], r["output_tokens"]) for r in llm.usage_records()] == [(0, 0), (0, 0)]


def test_reset_usage_clears_the_records(http):
    http.queue(reply('{"a": 1}'))
    llm.call_json("s", "u", ["a"], max_tokens=10)
    llm.reset_usage()
    assert llm.usage_records() == []


def test_missing_config_raises(http, monkeypatch):
    monkeypatch.delenv("LLM_MODEL")
    with pytest.raises(LLMError, match="LLM_MODEL"):
        llm.call_json("s", "u", [], max_tokens=100)
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.delenv("LLM_API_KEY")
    with pytest.raises(LLMError, match="LLM_API_KEY"):
        llm.call_json("s", "u", [], max_tokens=100)
    assert http.calls == []


def test_api_key_never_appears_in_output_or_errors(http, capsys, caplog):
    http.queue(reply("garbage"))
    with pytest.raises(LLMError) as parse_failure:
        llm.call_json("s", "u", ["a"], max_tokens=100)
    http.queue(FakeResponse(401, {"error": {"message": "invalid x-api-key"}}))
    with pytest.raises(LLMError) as auth_failure:
        llm.call_json("s", "u", ["a"], max_tokens=100)
    http.queue(requests.ConnectionError("down"))
    with pytest.raises(LLMError) as network_failure:
        llm.call_json("s", "u", ["a"], max_tokens=100)
    http.queue(reply(json.dumps({"a": 1})))
    llm.call_json("s", "u", ["a"], max_tokens=100)

    out, err = capsys.readouterr()
    assert_no_secrets(out, err, caplog.text, str(parse_failure.value), repr(parse_failure.value),
                      str(auth_failure.value), str(network_failure.value))


# ---- every call site is capped ---------------------------------------------

def test_every_call_json_call_site_passes_a_literal_cap():
    """No LLM call may rely on a default: each call in tools/ names its max_tokens."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "tools"
    sites = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "call_json"):
                keywords = {k.arg: k.value for k in node.keywords}
                assert "max_tokens" in keywords, "{}:{} has no max_tokens".format(path.name, node.lineno)
                value = keywords["max_tokens"]
                assert isinstance(value, ast.Name) and value.id.isupper(), \
                    "{}:{} max_tokens must be a named constant".format(path.name, node.lineno)
                sites.append(path.name)
    assert set(sites) == {"pr_summary.py", "ai_review.py", "review_followup.py"}


def test_output_caps_are_small_and_named():
    from tools import ai_review, pr_summary, review_followup
    for cap in (pr_summary.LLM_MAX_TOKENS, ai_review.LLM_MAX_TOKENS, review_followup.LLM_MAX_TOKENS):
        assert 0 < cap <= 4000
    from tools.common import settings
    assert settings.ai_review_limits()["max_findings"] == 3     # from config/llm.yml


# ---- stop_reason / truncation -------------------------------------------------------

def test_the_stop_reason_is_logged_for_every_call(http, capsys):
    http.queue(reply('{"a": 1}', stop_reason="end_turn"))
    llm.call_json("s", "u", ["a"], max_tokens=100)
    assert "stop_reason=end_turn" in capsys.readouterr().err


def test_a_missing_or_odd_stop_reason_is_logged_as_unknown(http, capsys):
    http.queue(FakeResponse(200, {"content": [{"type": "text", "text": '{"a": 1}'}]}))
    http.queue(FakeResponse(200, {"content": [{"type": "text", "text": '{"a": 1}'}],
                                  "stop_reason": "x; rm -rf /"}))
    llm.call_json("s", "u", ["a"], max_tokens=100)
    llm.call_json("s", "u", ["a"], max_tokens=100)
    assert capsys.readouterr().err.count("stop_reason=unknown") == 2


def test_a_normal_answer_is_not_marked_truncated(http):
    http.queue(reply('{"a": 1}'))
    result = llm.call_json("s", "u", ["a"], max_tokens=100)
    assert result == {"a": 1} and result.truncated is False and isinstance(result, dict)


def test_complete_json_that_stopped_at_max_tokens_is_returned_and_marked(http, capsys):
    http.queue(reply('{"a": 1}', output_tokens=100, stop_reason="max_tokens"))
    result = llm.call_json("s", "u", ["a"], max_tokens=100)
    assert result == {"a": 1} and result.truncated is True
    assert "stop_reason=max_tokens" in capsys.readouterr().err


def test_cut_off_json_raises_llm_truncated_with_the_partial_text(http):
    http.queue(reply('{"findings": [{"path": "a", "li', stop_reason="max_tokens"))
    with pytest.raises(llm.LLMTruncated) as exc_info:
        llm.call_json("s", "u", ["findings"], max_tokens=100)
    assert exc_info.value.text == '{"findings": [{"path": "a", "li'
    assert isinstance(exc_info.value, LLMError)           # old handlers still catch it
    assert '"path"' not in str(exc_info.value)              # the text is not in the message
    assert len(http.calls) == 1                             # never re-asked


def test_complete_json_missing_a_key_at_max_tokens_is_truncated_not_a_format_error(http):
    http.queue(reply('{"b": 1}', stop_reason="max_tokens"))
    with pytest.raises(llm.LLMTruncated):
        llm.call_json("s", "u", ["a"], max_tokens=100)


def test_the_same_garbage_without_max_tokens_stays_a_plain_error(http):
    http.queue(reply('{"findings": [{"path": "a", "li', stop_reason="end_turn"))
    with pytest.raises(LLMError, match="not valid JSON") as exc_info:
        llm.call_json("s", "u", ["findings"], max_tokens=100)
    assert not isinstance(exc_info.value, llm.LLMTruncated)


def test_truncated_usage_is_still_recorded(http):
    http.queue(reply("{cut", 9000, 2500, stop_reason="max_tokens"))
    with pytest.raises(llm.LLMTruncated):
        llm.call_json("s", "u", ["a"], max_tokens=2500)
    assert [(r["input_tokens"], r["output_tokens"]) for r in llm.usage_records()] == [(9000, 2500)]


def test_truncated_partial_text_never_reaches_stdout_or_stderr(http, capsys):
    http.queue(reply("PARTIAL_SECRET_BODY {cut", stop_reason="max_tokens"))
    with pytest.raises(llm.LLMTruncated):
        llm.call_json("s", "u", ["a"], max_tokens=100)
    out, err = capsys.readouterr()
    assert "PARTIAL_SECRET_BODY" not in out + err
    assert_no_secrets(out, err)
