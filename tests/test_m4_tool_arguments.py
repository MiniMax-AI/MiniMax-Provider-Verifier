"""Offline regressions for M4 tool-call arguments at the 128-tool boundary."""
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def suite(monkeypatch, pytestconfig, tmp_path):
    """Import the provider suite without requiring endpoint credentials."""
    # The offline test runner does not load api_formatter/pytest.ini.
    for marker in ("text", "image", "video", "slow", "probabilistic"):
        pytestconfig.addinivalue_line("markers", marker)
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "m3_format_check"))
    monkeypatch.setenv("M3_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("M3_AUTH_TYPE", "none")
    import helpers

    monkeypatch.setattr(helpers, "RUN_LOG_PATH", tmp_path / "run.jsonl")
    from api_formatter import test_chat_completions

    return test_chat_completions


def response(arguments):
    """Return an HTTP 200 chat completion with one declared tool_000 call."""
    return {
        "id": "chatcmpl-test", "object": "chat.completion", "created": 1,
        "model": "MiniMax-M4",
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{
                    "id": "call_000", "type": "function",
                    "function": {"name": "tool_000", "arguments": arguments},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


@pytest.mark.parametrize("arguments,error", [
    ("{}", None),
    ('{"p":"value"}', None),
    ("", "function.arguments is not valid JSON"),
    ("   ", "function.arguments is not valid JSON"),
    ("[]", "function.arguments should parse to an object"),
    ("null", "function.arguments should parse to an object"),
    ("{bad", "function.arguments is not valid JSON"),
])
def test_13_26_128_tools_boundary_arguments(suite, monkeypatch, arguments, error):
    """Tool-call wire arguments must be a JSON object even without schema checks."""
    body = response(arguments)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))

    def replay(url, **kwargs):
        with httpx.Client(transport=transport) as client:
            return client.post(url, **kwargs)

    monkeypatch.setattr(httpx, "post", replay)
    case = suite.TestToolCallBasic().test_13_26_128_tools_boundary
    if error is None:
        case()
    else:
        with pytest.raises(AssertionError, match=error):
            case()
