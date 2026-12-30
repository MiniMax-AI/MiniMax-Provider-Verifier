"""
Regression tests for ToolCallsValidator on finish_reason="tool_calls" responses
that carry no tool calls.

`response.model_dump()` always keeps the `tool_calls` key and sets it to None
when the provider sent none, and the stream path does the same when no
tool-call delta arrived. ToolCallsValidator.validate() read the field with
`.get("tool_calls", [])`, got None, and raised on `len(None)`. process_request
swallows validator errors, so the sample lost every tool_calls_* field and was
dropped from the confusion matrix and from ToolCalls-Schema-Accuracy instead of
being scored as a tool-call finish with an invalid (empty) call list.
"""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    Choice,
    ChoiceDelta,
)

from validator import ToolCallsValidator
from verify import ValidatorRunner


TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}]

RAW_REQUEST = {
    "messages": [{"role": "user", "content": "What's the weather in Paris?"}],
    "tools": TOOLS,
    "expected_tool_call": True,
}


def _runner(stream=False):
    return ValidatorRunner(
        model="minimax-m2",
        base_url="http://example.invalid/v1",
        api_key="unused",
        stream=stream,
        max_retries=1,
    )


def _run(runner, fake_create):
    runner.client.chat.completions.create = fake_create
    prepared = runner.prepare_request(RAW_REQUEST)
    req = {"data_index": 1, "raw": RAW_REQUEST, "prepared": prepared, "hash": "h"}
    result = asyncio.run(runner.process_request(req, 1))
    runner.results = [result]
    runner.compute_summary()
    return result, runner.summary


def _assert_scored_as_invalid_tool_call(result, summary):
    assert result["tool_calls_finish_reason"] == "tool_calls"
    assert result["tool_calls_valid"] is False
    assert result["tool_calls_count"] == 0
    assert summary["tool_calls_finish_tool_calls"] == 1
    assert summary["tool_calls_schema_validation_error_count"] == 1
    assert summary["tool_calls_successful_count"] == 0


def test_non_stream_tool_calls_finish_without_tool_calls():
    completion = ChatCompletion.model_validate({
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1234567890,
        "model": "minimax-m2",
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": "Let me check the weather."},
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })

    async def fake_create(**kwargs):
        return completion

    result, summary = _run(_runner(), fake_create)
    assert result["response"]["choices"][0]["message"]["tool_calls"] is None
    _assert_scored_as_invalid_tool_call(result, summary)


def test_stream_tool_calls_finish_without_tool_call_deltas():
    chunks = [
        ChatCompletionChunk(
            id="chatcmpl-test",
            choices=[Choice(index=0, delta=ChoiceDelta(content="Let me check."), finish_reason=None)],
            created=1234567890, model="minimax-m2", object="chat.completion.chunk",
        ),
        ChatCompletionChunk(
            id="chatcmpl-test",
            choices=[Choice(index=0, delta=ChoiceDelta(), finish_reason="tool_calls")],
            created=1234567890, model="minimax-m2", object="chat.completion.chunk",
        ),
    ]

    class FakeStream:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for c in chunks:
                yield c

    async def fake_create(**kwargs):
        return FakeStream()

    result, summary = _run(_runner(stream=True), fake_create)
    _assert_scored_as_invalid_tool_call(result, summary)


def test_validator_handles_null_message():
    response = {"choices": [{"finish_reason": "tool_calls", "message": None}]}
    out = ToolCallsValidator().validate({"tools": TOOLS}, response, "success")
    assert out == {
        "tool_calls_finish_reason": "tool_calls",
        "tool_calls_valid": False,
        "tool_calls_count": 0,
    }


def test_runner_scores_null_message_on_first_run_and_cache_hit(tmp_path):
    sample = tmp_path / "sample.jsonl"
    sample.write_text(json.dumps(RAW_REQUEST) + "\n", encoding="utf-8")
    response = {"choices": [{"finish_reason": "tool_calls", "message": None}]}
    runner = _runner()
    runner.output_file = str(tmp_path / "results.jsonl")
    runner.summary_file = str(tmp_path / "summary.json")
    runner.incremental = True
    runner.send_request = AsyncMock(return_value=("success", response))

    for _ in range(2):
        asyncio.run(runner.validate_file(str(sample)))
        assert len(runner.results) == 1
        result = runner.results[0]
        assert result["finish_reason"] == "tool_calls"
        assert result["response"]["choices"][0]["message"] is None
        _assert_scored_as_invalid_tool_call(result, runner.summary)

    runner.send_request.assert_awaited_once()
