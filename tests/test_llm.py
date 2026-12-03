import json

import pytest
import requests

from tests.conftest import LLM_SECRET, FakeResponse, assert_no_secrets
from tools.common import llm
from tools.common.llm import LLMError


def reply(text, input_tokens=11, output_tokens=22):
    return FakeResponse(200, {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    })


def test_returns_parsed_dict_and_logs_tokens(http, capsys):
    http.queue(reply('{"summary": "ok", "n": 1}', 120, 34))
    result = llm.call_json("sys", "user", ["summary"], max_tokens=256)
    assert result == {"summary": "ok", "n": 1}

    err = capsys.readouterr().err
    assert err.count("\n") == 1  # exactly one line per call
    assert "input_tokens=120" in err and "output_tokens=34" in err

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
    assert llm.call_json("s", "u", ["a"]) == {"a": 1}


def test_invalid_json_is_retried_once(http, capsys):
    http.queue(reply("Sure! Here you go"), reply('{"a": 1}'))
    assert llm.call_json("s", "u", ["a"]) == {"a": 1}
    assert len(http.calls) == 2
    assert capsys.readouterr().err.count("[llm]") == 2  # tokens logged per call


def test_invalid_json_twice_raises(http):
    http.queue(reply("nope"), reply("still nope"))
    with pytest.raises(LLMError, match="not valid JSON"):
        llm.call_json("s", "u", ["a"])
    assert len(http.calls) == 2


def test_missing_required_key_is_retried_then_raises(http):
    http.queue(reply('{"b": 1}'), reply('{"b": 2}'))
    with pytest.raises(LLMError, match="missing keys: a"):
        llm.call_json("s", "u", ["a", "b"])
    assert len(http.calls) == 2


def test_missing_key_then_valid_succeeds(http):
    http.queue(reply('{"b": 1}'), reply('{"a": 1, "b": 1}'))
    assert llm.call_json("s", "u", ["a", "b"]) == {"a": 1, "b": 1}


def test_non_object_json_is_rejected(http):
    http.queue(reply("[1, 2]"), reply('"text"'))
    with pytest.raises(LLMError, match="not an object"):
        llm.call_json("s", "u", [])


def test_transient_http_error_is_retried(http):
    http.queue(FakeResponse(529, {"error": {"message": "overloaded"}}), reply('{"a": 1}'))
    assert llm.call_json("s", "u", ["a"]) == {"a": 1}
    assert len(http.calls) == 2


def test_auth_error_is_not_retried(http):
    http.queue(FakeResponse(401, {"error": {"message": "invalid x-api-key"}}))
    with pytest.raises(LLMError, match="HTTP 401"):
        llm.call_json("s", "u", ["a"])
    assert len(http.calls) == 1


def test_missing_config_raises(http, monkeypatch):
    monkeypatch.delenv("LLM_MODEL")
    with pytest.raises(LLMError, match="LLM_MODEL"):
        llm.call_json("s", "u", [])
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.delenv("LLM_API_KEY")
    with pytest.raises(LLMError, match="LLM_API_KEY"):
        llm.call_json("s", "u", [])
    assert http.calls == []


def test_api_key_never_appears_in_output_or_errors(http, capsys, caplog):
    http.queue(reply("garbage"), reply("garbage"))
    with pytest.raises(LLMError) as parse_failure:
        llm.call_json("s", "u", ["a"])
    http.queue(FakeResponse(401, {"error": {"message": "invalid x-api-key"}}))
    with pytest.raises(LLMError) as auth_failure:
        llm.call_json("s", "u", ["a"])
    http.queue(requests.ConnectionError("down"), requests.ConnectionError("down"))
    with pytest.raises(LLMError) as network_failure:
        llm.call_json("s", "u", ["a"])
    http.queue(reply(json.dumps({"a": 1})))
    llm.call_json("s", "u", ["a"])

    out, err = capsys.readouterr()
    assert_no_secrets(out, err, caplog.text, str(parse_failure.value), repr(parse_failure.value),
                      str(auth_failure.value), str(network_failure.value))
