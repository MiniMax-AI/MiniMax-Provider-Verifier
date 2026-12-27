"""
Regression tests for finish_reason in ValidatorRunner._handle_stream_request.

A stream that ends without any chunk carrying finish_reason (the provider cut
the generation short, or never sends a finish chunk) was rebuilt with
`finish_reason or "stop"`, i.e. as a normal completion. That hid the protocol
failure from every report: an expected-no-tool-call sample counted as a match
(stop_finish_stop), tool-call deltas that did arrive were ignored, and the
ToolCalls-Trigger-Similarity script could never see `error_no_finish_reason`.
The non-stream path keeps a missing finish_reason as None; the stream path
must do the same.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openai.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    Choice,
    ChoiceDelta,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
)

from scripts.calculate_toolcall_similarity import get_finish_reason
from verify import ValidatorRunner


def make_chunk(finish_reason=None, **delta):
    return ChatCompletionChunk(
        id="chatcmpl-test",
        choices=[Choice(index=0, delta=ChoiceDelta(**delta), finish_reason=finish_reason)],
        created=1234567890,
        model="minimax-m2",
        object="chat.completion.chunk",
    )


class FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for c in self._chunks:
            yield c


def _runner():
    return ValidatorRunner(
        model="minimax-m2",
        base_url="http://example.invalid/v1",
        api_key="unused",
        stream=True,
        max_retries=1,
    )


def _process(chunks, raw):
    runner = _runner()

    async def fake_create(**kwargs):
        return FakeStream(chunks)

    runner.client.chat.completions.create = fake_create
    prepared = runner.prepare_request(raw)
    req = {"data_index": 1, "raw": raw, "prepared": prepared, "hash": "h"}
    result = asyncio.run(runner.process_request(req, 1))
    runner.results = [result]
    runner.compute_summary(query_count=1)
    return result, runner.summary


def test_truncated_text_stream_keeps_finish_reason_unset():
    raw = {"messages": [{"role": "user", "content": "Hi"}], "expected_tool_call": False}
    result, summary = _process([make_chunk(content="Hel"), make_chunk(content="lo")], raw)

    assert result["status"] == "success"
    assert result["response"]["choices"][0]["message"]["content"] == "Hello"
    assert result["response"]["choices"][0]["finish_reason"] is None
    assert result["finish_reason"] is None
    # Must not be counted as a correct "no tool call" decision.
    assert summary.get("stop_finish_stop", 0) == 0
    assert summary.get("tool_calls_match_rate", 0.0) == 0.0
    assert get_finish_reason(result) == "error_no_finish_reason"


def test_truncated_tool_call_stream_is_not_reported_as_stop():
    raw = {
        "messages": [{"role": "user", "content": "Weather in Paris?"}],
        "tools": [{"type": "function", "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        }}],
        "expected_tool_call": True,
    }
    chunks = [
        make_chunk(tool_calls=[ChoiceDeltaToolCall(
            index=0, id="call_1", type="function",
            function=ChoiceDeltaToolCallFunction(name="get_weather", arguments='{"city": "Pa'),
        )]),
    ]
    result, summary = _process(chunks, raw)

    assert result["finish_reason"] is None
    assert result["tool_calls_finish_reason"] is None
    assert summary.get("tool_calls_finish_stop", 0) == 0


def test_finish_reason_still_taken_from_stream():
    raw = {"messages": [{"role": "user", "content": "Hi"}], "expected_tool_call": False}
    result, summary = _process([make_chunk(content="Hello"), make_chunk(finish_reason="stop")], raw)

    assert result["finish_reason"] == "stop"
    assert summary["stop_finish_stop"] == 1
    assert summary["tool_calls_match_rate"] == 1.0
