"""Offline checks for the strict SSE tool argument contract."""
from pathlib import Path

import pytest


@pytest.fixture
def check_stream(monkeypatch):
    """Load the shared contract checker without provider credentials."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "m3_format_check"))
    monkeypatch.setenv("M3_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("M3_AUTH_TYPE", "none")
    from helpers import assert_sse_stream_strict

    return assert_sse_stream_strict


def choice(index, *arguments, final=False):
    """Emit one fragment per tool, with identity fields on the first chunk."""
    calls = []
    for k, value in enumerate(arguments):
        call = {"index": k, "function": {"arguments": value}}
        if not final:
            call.update(id=f"call-{index}-{k}", type="function")
            call["function"]["name"] = "echo"
        calls.append(call)
    return {"index": index, "delta": {"tool_calls": calls}, "finish_reason": "tool_calls" if final else None}


def stream(*frames):
    """Wrap choice lists in a successful SSE response."""
    chunks = [{"object": "chat.completion.chunk", "created": 1, "choices": choices} for choices in frames]
    return {"status": 200, "stream": True, "chunks": chunks}


def test_reordered_choices_do_not_mix_tool_arguments(check_stream):
    """Both choices use tool index zero, and one also has a second call."""
    check_stream(stream(
        [choice(0, '{"text":"', '{'), choice(1, '{')],
        [choice(1, '"text":"ok"}', final=True), choice(0, 'yes"}', '}', final=True)],
    ))


@pytest.mark.parametrize("invalid", ["[]", ""])
def test_invalid_arguments_in_another_choice_fail_the_contract(check_stream, invalid):
    """A valid first choice must not hide a malformed second one."""
    with pytest.raises(AssertionError, match="SSE contract violations") as error:
        check_stream(stream(
            [choice(0, "{"), choice(1, invalid)],
            [choice(0, "}", final=True), choice(1, "", final=True)],
        ))
    assert "tool call (1, 0)" in str(error.value)


def test_non_string_fragment_does_not_abort_reporting(check_stream):
    """Report both the wrong field type and a separate invalid JSON value."""
    with pytest.raises(AssertionError, match="SSE contract violations") as error:
        check_stream(stream(
            [choice(0, {"text": "wrong type"}, "[")],
            [choice(0, "{}", "]", final=True)],
        ))
    assert "function.arguments should be a string" in str(error.value)
    assert "tool call (0, 1)" in str(error.value)


def test_text_choice_after_a_tool_choice_keeps_its_content(check_stream):
    """The first position in the chunk need not contain choice zero."""
    check_stream(stream(
        [choice(1, "{"), {"index": 0, "delta": {"content": "ok"}}],
        [choice(1, "}", final=True), {"index": 0, "delta": {}, "finish_reason": "stop"}],
    ))


def test_stop_requires_text_in_each_choice(check_stream):
    """Every stopped choice must supply its own nonblank text."""
    with pytest.raises(AssertionError, match="choice 1: finish_reason=stop"):
        check_stream(stream([
            {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"},
            {"index": 1, "delta": {"content": " "}, "finish_reason": "stop"},
        ]))
