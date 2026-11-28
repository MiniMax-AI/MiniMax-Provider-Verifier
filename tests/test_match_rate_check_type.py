"""
Regression test: a labelled sample that also sets check_type must still be
scored for ToolCalls-Match-Rate.

sample.jsonl's last case (data_index 102) carries check_type=["scenario_check"]
and expected_tool_call=false. A sample with check_type ran only the validators
it named, so ToolCallsValidator never classified it: it was counted in
expected_tool_call_total_count (the denominator) but could never land in
stop_finish_stop. A deployment that answered every labelled case correctly
scored 99/100 instead of 100/100.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verify import ValidatorRunner


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]

SAMPLES = [
    # Expected tool call, no check_type: scored by the default validator.
    {
        "messages": [{"role": "user", "content": "Weather in Paris?"}],
        "tools": TOOLS,
        "expected_tool_call": True,
    },
    # Expected stop, with check_type (like sample.jsonl's scenario case).
    {
        "messages": [{"role": "user", "content": "List the parameters of get_weather."}],
        "tools": TOOLS,
        "check_type": ["scenario_check"],
        "expected_tool_call": False,
    },
]


def _response(finish_reason, content=None, tool_calls=None):
    return {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
            }
        ]
    }


def test_labelled_sample_with_check_type_counts_toward_match_rate(tmp_path):
    sample_file = tmp_path / "sample.jsonl"
    sample_file.write_text(
        "".join(json.dumps(s) + "\n" for s in SAMPLES), encoding="utf-8"
    )

    runner = ValidatorRunner(
        model="test-model",
        base_url="http://example.invalid/v1",
        api_key="unused",
        output_file=str(tmp_path / "results.jsonl"),
        summary_file=str(tmp_path / "summary.json"),
    )

    async def fake_send_request(prepared):
        runner.all_request_count += 1
        if "Paris" in prepared["messages"][0]["content"]:
            call = {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": json.dumps({"city": "Paris"})},
            }
            return "success", _response("tool_calls", tool_calls=[call])
        return "success", _response("stop", content="city")

    runner.send_request = fake_send_request
    asyncio.run(runner.validate_file(str(sample_file)))

    summary = runner.summary
    assert summary["expected_tool_call_total_count"] == 2
    assert summary["tool_calls_finish_tool_calls"] == 1
    assert summary["stop_finish_stop"] == 1
    assert summary["tool_calls_match_rate"] == 1.0
    # The scenario check itself still runs.
    assert summary["scenario_check_checked_count"] == 1
