"""
Regression tests for ToolCallsValidator.validate_tool_call on tools that take
no arguments.

In the OpenAI tools format `function.parameters` is optional; omitting it (or
sending `{}`) declares a function with an empty parameter list. The validator
looked the schema up with `t["function"]["parameters"]` (KeyError when the key
is omitted) and then rejected falsy schemas with "No schema for tool", so a
correct `{}` call to a no-argument tool was scored as a schema validation error.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from validator import ToolCallsValidator


def _call(name, arguments):
    return {"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}


NO_PARAMS_TOOLS = [
    pytest.param({"type": "function", "function": {"name": "get_time"}}, id="parameters-omitted"),
    pytest.param({"type": "function", "function": {"name": "get_time", "parameters": {}}}, id="parameters-empty"),
    pytest.param({"type": "function", "function": {"name": "get_time", "parameters": None}}, id="parameters-null"),
]


@pytest.mark.parametrize("tool", NO_PARAMS_TOOLS)
def test_empty_object_call_to_no_argument_tool_is_valid(tool):
    assert ToolCallsValidator().validate_tool_call(_call("get_time", "{}"), [tool]) is True


@pytest.mark.parametrize("tool", NO_PARAMS_TOOLS)
def test_no_argument_tool_still_rejects_non_object_arguments(tool):
    v = ToolCallsValidator()
    assert v.validate_tool_call(_call("get_time", "[]"), [tool]) is False
    assert v.validate_tool_call(_call("get_time", '"now"'), [tool]) is False
    assert v.validate_tool_call(_call("get_time", "{"), [tool]) is False


def test_unknown_tool_is_still_invalid():
    tools = [{"type": "function", "function": {"name": "get_time"}}]
    assert ToolCallsValidator().validate_tool_call(_call("get_weather", "{}"), tools) is False


def test_no_argument_tool_scored_as_successful_in_summary():
    v = ToolCallsValidator()
    request = {"tools": [{"type": "function", "function": {"name": "get_time", "description": "Current time"}}]}
    response = {"choices": [{
        "finish_reason": "tool_calls",
        "message": {"role": "assistant", "tool_calls": [_call("get_time", "{}")]},
    }]}
    result = v.validate(request, response, "success")
    assert result["tool_calls_valid"] is True
    result["expected_tool_call"] = True
    summary = v.compute_summary([result])
    assert summary["tool_calls_successful_count"] == 1
    assert summary["tool_calls_schema_validation_error_count"] == 0


def test_tools_with_parameters_unchanged():
    tools = [
        {"type": "function", "function": {"name": "get_time"}},
        {"type": "function", "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        }},
    ]
    v = ToolCallsValidator()
    assert v.validate_tool_call(_call("get_weather", '{"city": "Paris"}'), tools) is True
    assert v.validate_tool_call(_call("get_weather", "{}"), tools) is False
