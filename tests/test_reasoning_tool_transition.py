"""Offline regressions for the reasoning-to-tool-call stream check."""
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def suite(monkeypatch):
    """Import the provider suite without requiring endpoint credentials."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "m3_format_check"))
    monkeypatch.setenv("M3_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("M3_AUTH_TYPE", "none")
    import m3_1_flash_stream_test

    return m3_1_flash_stream_test


def response(*deltas):
    """Build a completed stream with one choice per chunk."""
    chunks = [{"choices": [{"index": 0, "delta": delta}]} for delta in deltas]
    chunks[-1]["choices"][0]["finish_reason"] = "tool_calls" if "tool_calls" in deltas[-1] else "stop"
    return {"status": 200, "stream": True, "trace_id": "trace-a", "chunks": chunks}


REASONING = {"reasoning_content": "thinking"}
TOOL = {"tool_calls": [{"index": 0, "function": {"name": "echo"}}]}


@pytest.mark.parametrize("runs,counts", [
    ([response({"content": "hello"})] * 10, "reasoning=0, tool_calls=0"),
    ([response(REASONING), response(TOOL)] * 5, "reasoning=5, tool_calls=5"),
    ([response(TOOL, REASONING)] * 10, "reasoning=10, tool_calls=10"),
])
def test_no_transition_skips(suite, monkeypatch, runs, counts):
    """Text alone, different runs and reversed order cannot establish a transition."""
    chat = Mock(side_effect=runs)
    monkeypatch.setattr(suite, "oai_chat", chat)
    with pytest.raises(pytest.skip.Exception, match=counts):
        suite.TestSSEStream().test_02_26_reasoning_content_and_tool_calls_not_coexist_in_chunk()
    assert chat.call_count == 10


def test_different_choices_do_not_form_a_transition(suite, monkeypatch):
    """Reasoning in one choice cannot qualify a tool call in another."""
    run = response(REASONING, TOOL)
    run["chunks"][1]["choices"][0]["index"] = 1
    monkeypatch.setattr(suite, "oai_chat", Mock(return_value=run))
    with pytest.raises(pytest.skip.Exception, match="transitions=0"):
        suite.TestSSEStream().test_02_26_reasoning_content_and_tool_calls_not_coexist_in_chunk()


def test_valid_transition_does_not_hide_later_violation(suite, monkeypatch):
    """Even an empty reasoning field on a tool delta must fail immediately."""
    chat = Mock(side_effect=[response(REASONING, TOOL), response(dict(TOOL, reasoning_content=""))])
    monkeypatch.setattr(suite, "oai_chat", chat)
    with pytest.raises(AssertionError, match="02_26 run 2.*trace-a"):
        suite.TestSSEStream().test_02_26_reasoning_content_and_tool_calls_not_coexist_in_chunk()
    assert chat.call_count == 2


def test_one_transition_is_enough(suite, monkeypatch):
    """A single observed transition covers the boundary."""
    runs = [response(REASONING, TOOL)] + [response({"content": "hello"})] * 9
    monkeypatch.setattr(suite, "oai_chat", Mock(side_effect=runs))
    suite.TestSSEStream().test_02_26_reasoning_content_and_tool_calls_not_coexist_in_chunk()
