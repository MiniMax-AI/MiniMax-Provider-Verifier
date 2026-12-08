"""
Regression tests for the tool-argument checks in m3_format_check/helpers.py.

JSON booleans are not numbers, but Python's bool is a subclass of int. The
in-house schema validator mapped "integer" / "number" to isinstance(v, int)
/ isinstance(v, (int, float)) and the loose value matcher compared numbers
with abs(actual - expected), so tool arguments such as {"int_param": true}
passed type checks, enum checks ([1, 2, 3] contains True) and expected-value
checks (True == 1). Cases like 13_04 param_type_coverage could therefore not
catch a provider that emits booleans for numeric parameters.
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "m3_format_check"))
# helpers reads its endpoint from the environment at import time.
os.environ.setdefault("M3_BASE_URL", "http://example.invalid")
os.environ.setdefault("M3_AUTH_TYPE", "none")

import helpers  # noqa: E402
from helpers import (  # noqa: E402
    PARAM_TYPES_TOOL_OAI,
    _validate_schema,
    _value_loosely_equal,
    assert_tool_called,
)


def _result(arguments):
    return {
        "stream": False,
        "status": 200,
        "body": {"choices": [{"message": {"tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "complex_tool", "arguments": arguments},
        }]}}]},
    }


@pytest.mark.parametrize("schema", [{"type": "integer"}, {"type": "number"}, {"type": ["integer", "string"]}])
@pytest.mark.parametrize("value", [True, False])
def test_bool_rejected_for_numeric_types(schema, value):
    with pytest.raises(AssertionError, match="type mismatch"):
        _validate_schema(value, schema, "args.x", "t")


@pytest.mark.parametrize("schema, value", [
    ({"type": "integer"}, 3),
    ({"type": "integer"}, 3.0),  # JSON Schema: an integer is any number with a zero fractional part
    ({"type": "number"}, 2.5),
    ({"type": "number"}, 7),
    ({"type": "boolean"}, True),
    ({"type": ["boolean", "integer"]}, False),
    ({"type": ["boolean", "integer"]}, 4),
    ({"type": "null"}, None),
    ({}, True),
])
def test_valid_values_still_accepted(schema, value):
    _validate_schema(value, schema, "args.x", "t")


@pytest.mark.parametrize("value", [2.5, "3"])
def test_non_integers_rejected_for_integer(value):
    with pytest.raises(AssertionError, match="type mismatch"):
        _validate_schema(value, {"type": "integer"}, "args.x", "t")


def test_enum_does_not_match_bool_against_number():
    with pytest.raises(AssertionError, match="not in enum"):
        _validate_schema(True, {"enum": [1, 2, 3]}, "args.level", "t")
    with pytest.raises(AssertionError, match="not in enum"):
        _validate_schema(0, {"enum": [False, "off"]}, "args.flag", "t")
    _validate_schema(1, {"enum": [1, 2, 3]}, "args.level", "t")
    _validate_schema(1.0, {"enum": [1, 2, 3]}, "args.level", "t")
    _validate_schema(False, {"enum": [False, "off"]}, "args.flag", "t")


def test_loose_equal_keeps_bool_and_number_apart():
    assert _value_loosely_equal(True, 1) is False
    assert _value_loosely_equal(1, True) is False
    assert _value_loosely_equal(False, 0) is False
    assert _value_loosely_equal(1.0, 1) is True
    assert _value_loosely_equal(True, True) is True


def test_param_type_coverage_rejects_bool_for_numeric_params():
    """13_04: booleans for int_param / float_param must fail the schema check."""
    schema = PARAM_TYPES_TOOL_OAI["function"]["parameters"]
    with pytest.raises(AssertionError, match="int_param type mismatch"):
        assert_tool_called(
            _result('{"str_param": "hello", "int_param": true, "float_param": 1.5}'),
            expected_name="complex_tool", expected_args_subset={"str_param": "hello"},
            schema=schema, msg="param_type_coverage",
        )
    with pytest.raises(AssertionError, match="float_param type mismatch"):
        assert_tool_called(
            _result('{"str_param": "hello", "int_param": 3, "float_param": false}'),
            expected_name="complex_tool", schema=schema, msg="param_type_coverage",
        )
    assert_tool_called(
        _result('{"str_param": "hello", "int_param": 3, "float_param": 1.5, "bool_param": true}'),
        expected_name="complex_tool", expected_args_subset={"str_param": "hello"},
        schema=schema, msg="param_type_coverage",
    )


def test_expected_numeric_arg_rejects_bool():
    with pytest.raises(AssertionError, match="value mismatch"):
        assert_tool_called(
            _result('{"str_param": "hello", "int_param": true}'),
            expected_name="complex_tool", expected_args_subset={"int_param": 1}, msg="t",
        )


def test_fallback_validator_uses_same_rules(monkeypatch):
    """validate_json_schema falls back to _validate_schema when jsonschema is missing."""
    monkeypatch.setattr(helpers, "_jsonschema", None)
    with pytest.raises(AssertionError, match="type mismatch"):
        helpers.validate_json_schema({"n": True}, {"type": "object", "properties": {"n": {"type": "integer"}}})
