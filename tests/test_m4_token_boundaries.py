"""Offline regressions for M4 output limits and measured input size."""
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def suite(monkeypatch, pytestconfig):
    """Import the provider suite without requiring endpoint credentials."""
    # The offline test runner does not load api_formatter/pytest.ini.
    for marker in ("text", "image", "video", "slow", "probabilistic"):
        pytestconfig.addinivalue_line("markers", marker)
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "m3_format_check"))
    monkeypatch.setenv("M3_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("M3_AUTH_TYPE", "none")
    from api_formatter import test_chat_completions

    return test_chat_completions


def completion(prompt_tokens=12):
    """Return a minimal successful ChatCompletion envelope."""
    return {
        "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 1,
                  "total_tokens": prompt_tokens + 1},
    }


@pytest.mark.parametrize("mt", [256000, 262144])
def test_output_boundary_requires_completion(suite, monkeypatch, mt):
    """Reject HTTP 200 errors even if a trace ID and completion fields are present."""
    error = {"error": {"message": "unsupported"}}
    for body in (
        error,
        {**completion(), **error},
        {**completion(), "base_resp": {"status_code": 1001}},
        {"choices": [{}], "usage": {}},
    ):
        result = {"status": 200, "trace_id": "trace-a", "body": body}
        monkeypatch.setattr(suite, "oai_chat", Mock(return_value=result))
        with pytest.raises(AssertionError):
            suite.TestMaxTokens().test_06_09_max_tokens_at_256k(mt)
    result = {"status": 200, "trace_id": "trace-b", "body": completion()}
    monkeypatch.setattr(suite, "oai_chat", Mock(return_value=result))
    suite.TestMaxTokens().test_06_09_max_tokens_at_256k(mt)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("target", [512000, 524288])
def test_long_input_checks_reported_usage(suite, monkeypatch, stream, target):
    """Check the measured lower bound and the remaining output budget."""
    for count in (409600, target - 1, 999985, target + 32):
        body = completion(count)
        chunks = [{"choices": [{"delta": {}, "finish_reason": "length"}]},
                  {"choices": [], "usage": body["usage"]}]
        result = {"status": 200, "stream": stream, "chunks": chunks} if stream else {
            "status": 200, "stream": False, "body": body,
        }
        chat = Mock(return_value=result)
        monkeypatch.setattr(suite, "oai_chat", chat)
        case = suite.TestParamStress().test_17_03_long_input_512k
        if count == target + 32:
            case(stream, target)
        else:
            with pytest.raises(AssertionError, match="prompt_tokens"):
                case(stream, target)
        assert chat.call_args.kwargs["stream"] is stream
        assert chat.call_args.args[0]["max_tokens"] == 16
