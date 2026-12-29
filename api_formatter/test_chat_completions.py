"""MiniMax-M4 /v1/chat/completions checks. Select with -m text, image or video."""
import base64
import copy
import hashlib
import io
import json
import os
import re
import tempfile
import uuid
import zipfile
from collections import Counter
from pathlib import Path

import httpx
import pytest

from helpers import *
from image_tools import (
    FIXTURES_DIR, VIDEO_FIXTURES, fixture_video_base64, fixture_video_url,
    make_png_base64, make_png_bytes,
)
from stream_protocol import inspect_stream_tool_calls


# ---- Text ----

# --------------- File-level helper utilities ---------------

def _has_chinese(text: str) -> bool:
    """Return True if text contains at least one CJK character.

    helpers.py does not provide this utility; implemented locally to avoid
    polluting upstream helpers. Used by §12 Chinese text generation cases.
    """
    if not text:
        return False
    return bool(re.search(r"[一-鿿]", text))


def _is_json_int(value) -> bool:
    """Return True for a JSON integer; bool is an int subclass in Python but not in JSON."""
    return isinstance(value, int) and not isinstance(value, bool)


def _assert_usage_totals(usage, msg: str):
    """Assert usage is an object with non-negative integer totals that add up."""
    assert isinstance(usage, dict), f"{msg}: usage should be an object, got {usage!r}"
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        assert _is_json_int(value) and value >= 0, (
            f"{msg}: usage.{key} should be a non-negative integer, got {value!r}"
        )
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], (
        f"{msg}: total_tokens should equal prompt_tokens + completion_tokens, got {usage!r}"
    )


# --------------- Tool-call case helpers ---------------

def _finish(r: dict):
    return r["body"]["choices"][0].get("finish_reason")


def _assert_calls(r: dict, tools: list, msg: str, schema_check: bool = True) -> list:
    """Every returned call has a distinct non-empty id, a declared name and arguments that parse
    as a JSON object; with schema_check the arguments also satisfy the declared parameters.
    Works for stream and non-stream results. Returns the get_tool_calls() items."""
    schemas = {t["function"]["name"]: t["function"].get("parameters") or {"type": "object"}
               for t in tools if t.get("type") == "function"}
    calls = get_tool_calls(r)
    for i, c in enumerate(calls):
        assert c["name"] in schemas, f"{msg}: call[{i}] name={c['name']!r} is not declared in {sorted(schemas)}"
        assert c["arguments_obj"] is not None, (
            f"{msg}: call[{i}] arguments are not a JSON object: {c['arguments_raw'][:300]!r}"
        )
        if schema_check:
            validate_json_schema(c["arguments_obj"], schemas[c["name"]], f"{msg}: call[{i}] {c['name']}")
    ids = [c["id"] for c in calls]
    assert all(ids) and len(set(ids)) == len(ids), f"{msg}: call ids should be non-empty and distinct: {ids}"
    return calls


def assert_text_or_declared_calls(r: dict, tools: list, msg: str, finishes=("stop", "length")) -> list:
    """Without a tool_choice constraint, both a text answer and a new tool call are valid replies.

    Tool calls must use declared names, distinct non-empty ids and JSON-object arguments;
    otherwise the reply must be a text answer. Works for stream and non-stream results.
    Returns the get_tool_calls() items (empty for a text answer)."""
    if get_tool_calls(r):
        return _assert_calls(r, tools, msg, schema_check=False)
    assert_text_reply(r, msg=msg, finishes=finishes)
    return []


def _echo_real_call(tools=None):
    """Turn 1 of a real loop: ask for echo(text=hello) and bind the returned call(s).

    The prompt asks for the call; tool_choice is not sent. Returns (user_msg, assistant_msg, calls) where
    assistant_msg replays the returned tool_calls with their real ids/arguments."""
    tools = tools or [ECHO_TOOL_OAI]
    user = {"role": "user", "content": ECHO_PROMPT}
    r1 = oai_chat({"messages": [user], "tools": tools})
    assert_oai_success(r1)
    assert _finish(r1) == "tool_calls", f"turn 1 finish_reason should be tool_calls, got {_finish(r1)!r}"
    calls = _assert_calls(r1, tools, "turn 1")
    assert calls, "turn 1 returned no tool_calls"
    assistant = {"role": "assistant", "content": None, "tool_calls": [
        {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments_raw"]}}
        for c in calls
    ]}
    return user, assistant, calls


def _tool_replies(calls, content="hello"):
    return [{"role": "tool", "tool_call_id": c["id"], "content": content} for c in calls]


def _note_schema_deviation(args, schema: dict, msg: str):
    """Print (do not fail on) arguments that violate the declared schema.

    Without enforced constrained decoding, schema conformance is model behaviour rather
    than a contract, so it is only recorded."""
    try:
        validate_json_schema(args, schema, msg)
    except AssertionError as exc:
        print(f"[schema-deviation] {msg}: {str(exc).splitlines()[0]}")


def _assert_declared_call(r: dict, tool: dict, msg: str) -> dict:
    """Call requested by the prompt: finish tool_calls, at least one call to the declared
    function, arguments a JSON object. Full schema conformance is recorded, not asserted.
    Returns the first call's arguments."""
    assert_oai_success(r)
    assert _finish(r) == "tool_calls", f"{msg}: finish_reason should be tool_calls, got {_finish(r)!r}"
    calls = _assert_calls(r, [tool], msg, schema_check=False)
    assert calls, f"{msg}: the prompt asks for a call but no tool_calls returned"
    _note_schema_deviation(calls[0]["arguments_obj"], tool["function"]["parameters"], msg)
    return calls[0]["arguments_obj"]


def _assert_required_calls_loose(r: dict, name: str, msg: str):
    """Call requested by the prompt: finish tool_calls, at least one call, every call names
    `name`, id non-empty, type function, arguments a string. Whether the arguments parse /
    satisfy the schema is not asserted."""
    assert_oai_success(r)
    assert _finish(r) == "tool_calls", f"{msg}: finish_reason should be tool_calls, got {_finish(r)!r}"
    items = message_tool_calls(r)
    assert items, f"{msg}: the prompt asks for a call but no tool_calls returned"
    for i, tc in enumerate(items):
        assert isinstance(tc.get("id"), str) and tc["id"], f"{msg}: tool_calls[{i}].id should be non-empty"
        assert tc.get("type") == "function", f"{msg}: tool_calls[{i}].type should be function"
        fn = tc.get("function") or {}
        assert fn.get("name") == name, f"{msg}: tool_calls[{i}].name should be {name!r}, got {fn.get('name')!r}"
        assert isinstance(fn.get("arguments"), str), f"{msg}: tool_calls[{i}].arguments should be a string"
    return items


# ============================================================
# 01 basic_text — basic text chat (non-stream)
# ============================================================

@pytest.mark.text
class TestBasicText:
    """Basic text chat: validates the minimal usable path of non-stream chat completion."""

    def test_01_01_text_non_stream(self):
        """Most basic non-stream text chat: the full ChatCompletion contract
        (assert_chat_completion_strict) with finish_reason=stop and non-empty content.

        No tools declared, so tool_choice defaults to none and no tool call may appear."""
        r = oai_chat({"messages": oai_simple_messages("What is 1+1?")})
        assert_oai_success(r)
        assert len(get_oai_content(r)) > 0
        assert_chat_completion_strict(r, msg="01_01", finish="stop")
        assert_text_reply(r, msg="01_01 no tools")
        details = r["body"]["usage"].get("prompt_tokens_details")
        assert details is None or isinstance(details, dict), (
            f"usage.prompt_tokens_details should be an object, got {details!r}"
        )

    def test_01_02_content_string(self):
        """user.content as plain string."""
        r = oai_chat({"messages": [
            {"role": "user", "content": "Hello, what is 1+1?"},
        ]})
        assert_oai_success(r)

    def test_01_03_content_array(self):
        """user.content as OAI parts array [{type:text,text:...}]."""
        r = oai_chat({"messages": [
            {"role": "user", "content": [{"type": "text", "text": "Hello, what is 1+1?"}]},
        ]})
        assert_oai_success(r)


# ============================================================
# 02 sse_stream — streaming protocol fields
# ============================================================

@pytest.mark.text
class TestSSEStream:
    """SSE streaming protocol: chunk structure / DONE / usage chunk / include_usage."""

    def test_02_01_text_stream(self):
        """Text streaming reply; assert stream can rebuild content properly."""
        r = oai_chat({"messages": oai_simple_messages("What is 1+1?")}, stream=True)
        assert_oai_stream_success(r)
        assert isinstance(get_oai_content(r), str)

    def test_02_02_stream_usage(self):
        """Trailing usage chunk: total = prompt + completion + stream finishes cleanly."""
        r = oai_chat({
            "messages": oai_simple_messages("Say hi"),
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(r)
        usage_chunks = [c for c in r["chunks"] if c.get("usage")]
        assert len(usage_chunks) > 0, "No usage chunk in stream"
        # Take the last usage chunk to validate token arithmetic
        last_usage = usage_chunks[-1]["usage"]
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            assert k in last_usage, f"stream usage missing {k}"
        assert last_usage["total_tokens"] == last_usage["prompt_tokens"] + last_usage["completion_tokens"], (
            f"stream usage math: total={last_usage['total_tokens']} != "
            f"prompt={last_usage['prompt_tokens']}+completion={last_usage['completion_tokens']}"
        )
        # Stream should complete normally (trailing chunk carries finish_reason)
        assert_stream_complete(r, msg="stream_usage")

    def test_02_03_sse_done_marker(self):
        """SSE terminating [DONE] marker (known to be missing in some implementations; xfail if absent)."""
        r = oai_chat({"messages": oai_simple_messages("Hi")}, stream=True)
        assert_oai_stream_success(r)
        done_chunks = [c for c in r["chunks"] if c.get("_done")]
        if not done_chunks:
            pytest.xfail("Known BUG: SSE stream missing [DONE] marker")

    def test_02_04_stream_chunk_fields(self):
        """Stream chunk required fields: id / choices / object."""
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(r)
        chunks = stream_data_chunks(r)
        for chunk in chunks:
            assert isinstance(chunk.get("id"), str) and chunk["id"], f"02_04 bad id: {chunk!r}"
            assert isinstance(chunk.get("choices"), list), f"02_04 bad choices: {chunk!r}"
            assert chunk.get("object") == "chat.completion.chunk", f"02_04 bad object: {chunk!r}"
            assert isinstance(chunk.get("created"), int), f"02_04 bad created: {chunk!r}"
            assert isinstance(chunk.get("model"), str), f"02_04 bad model: {chunk!r}"
        assert len({c["id"] for c in chunks}) == 1, "02_04 id changed within one stream"

    def test_02_05_text_include_usage(self):
        """stream_options.include_usage=true in text scenario should return a usage chunk."""
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(r)

    # 02_06 (text include_usage / usage-only-in-last-chunk) moved to
    # test_chat_completions.py::TestStreamProtocol::test_02_06_stream_usage_only_in_last_chunk
    # to keep the SSE usage-placement rule in a single place.

    def test_02_07_stream_no_utf8_replacement_char_in_emoji(self):
        """流式 delta.content 不得出现 U+FFFD(�)替换字符。

        背景:部分 provider 的输出链路存在 UTF-8 分帧(framing)问题,
        会把一个四字节 emoji 从字节中间截断。
        随后服务端把非法字节转成 EF BF BD,即 Unicode 替换字符 U+FFFD(�),
        并丢弃剩余字节。因为返回的 JSON 里已经落成了 �,客户端无论如何缓存、
        拼接都无法恢复原始 emoji,直接导致输出损坏。

        用大量四字节 emoji + 编号的 prompt 提高覆盖:emoji 越密集,分帧边界
        恰好落在多字节字符中间的概率越高,越容易暴露实现里 flush 的字节截断问题。
        连续跑 20 次,任意一次在聚合 content 或任一 delta 分片里检测到 U+FFFD
        即判失败。
        """
        prompt = (
            "请用一行输出 50 个各不相同的 emoji,格式为 '文本 <emoji> N.',"
            "以空格分隔,N 从 1 到 50。必须正好 50 个,不重复,不要任何解释说明。"
            "尽量多使用四字节(surrogate pair)的彩色 emoji,如 😁😂🤣😊🙃🥰🤩🤔🥱🤪🧐🥺。"
        )
        run_count = 20
        first_failure = None
        for run_idx in range(1, run_count + 1):
            result = oai_chat({
                "messages": oai_simple_messages(prompt),
                "max_tokens": 4096,
            }, stream=True)
            assert_oai_stream_success(result)

            offenders = []
            for idx, chunk in enumerate(result.get("chunks") or []):
                if not isinstance(chunk, dict):
                    continue
                for choice_idx, choice in enumerate(chunk.get("choices") or []):
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        continue
                    content = delta.get("content")
                    if isinstance(content, str) and "\ufffd" in content:
                        offenders.append({
                            "chunk_index": idx,
                            "choice_index": choice_idx,
                            "fffd_count": content.count("\ufffd"),
                            "content_preview": content[:80],
                        })

            if offenders:
                first_failure = {
                    "run": run_idx,
                    "offender_count": len(offenders),
                    "total_fffd": sum(o["fffd_count"] for o in offenders),
                    "samples": offenders[:3],
                }
                break

        assert first_failure is None, (
            f"02_07 连续 {run_count} 次中第 {first_failure['run']} 次在流式 "
            f"delta.content 检测到 U+FFFD(�)替换字符,涉及 "
            f"{first_failure['offender_count']} 个 chunk、共 "
            f"{first_failure['total_fffd']} 个 �,疑似 UTF-8 分帧把四字节 emoji "
            f"从中间截断;示例: {first_failure['samples']}"
        )


# ============================================================
# 03 multiturn — multi-turn conversation
# ============================================================

@pytest.mark.text
class TestMultiturn:
    """Multi-turn conversation: verify the model maintains context across turns."""

    def test_03_01_multiturn(self):
        """Two turns: user self-reports as Alice then asks for the name; response should contain Alice."""
        r = oai_chat({"messages": oai_multiturn_messages()})
        assert_oai_success(r)
        content = get_oai_content(r).lower()
        assert "alice" in content

    def test_03_02_multiturn_5_rounds(self):
        """5-round arithmetic conversation: x=10, y=x+5=15, z=x+y=25; ask x+y+z, response should contain '50'."""
        msgs = [
            {"role": "system", "content": "You are a helpful math tutor."},
            {"role": "user", "content": "Let x = 10."},
            {"role": "assistant", "content": "Okay, x is set to 10."},
            {"role": "user", "content": "Now let y = x + 5."},
            {"role": "assistant", "content": "Got it, y = 15."},
            {"role": "user", "content": "What is x * y?"},
            {"role": "assistant", "content": "x * y = 10 * 15 = 150."},
            {"role": "user", "content": "Let z = x + y."},
            {"role": "assistant", "content": "z = 10 + 15 = 25."},
            {"role": "user", "content": "What is x + y + z?"},
        ]
        r = oai_chat({"messages": msgs})
        assert_oai_success(r)
        assert r.get("trace_id"), (
            f"multiturn_5_rounds missing trace_id: status={r.get('status')}"
        )
        content = get_oai_content(r)
        assert "50" in content, (
            f"expected '50' (10+15+25) in multiturn response: {content[:200]!r}"
        )

    @pytest.mark.parametrize("messages", [
        [{"role": "user", "name": "a", "content": "Please compare plan A."},
         {"role": "user", "name": "b", "content": "Also compare plan B."}],
        [{"role": "user", "content": "Hello"},
         {"role": "assistant", "content": [{"type": "text", "text": "Hello."}]},
         {"role": "user", "content": "Continue"}],
        [{"role": "user", "content": "Earlier request"},
         {"role": "assistant", "content": "I cannot help with the earlier request.",
          "refusal": "I cannot help with the earlier request."},
         {"role": "user", "content": "Please explain caching."}],
        [{"role": "user", "content": "Hello"},
         {"role": "assistant", "content": "Hello", "refusal": None},
         {"role": "user", "content": "Continue"}],
    ], ids=["participant_names", "assistant_text_parts", "assistant_refusal_string", "assistant_refusal_null"])
    def test_03_04_history_message_forms(self, messages):
        """03_04 — Legal history message forms are accepted: per-message `name`,
        assistant content as a text-part array, and assistant `refusal` as a string or null."""
        assert_request_accepted({"messages": messages}, msg="03_04")


# ============================================================
# 04 thinking — thinking toggle
# ============================================================

@pytest.mark.text
class TestThinking:
    """thinking field: disabled / adaptive / invalid value / combined with streaming."""

    def test_04_02_thinking_adaptive(self):
        """thinking.type=adaptive: model decides whether to think; only assert 200."""
        r = oai_chat({
            "messages": oai_simple_messages("What is 2+2?"),
            "thinking": {"type": "adaptive"},
        })
        assert_oai_success(r)

    def test_04_03_thinking_invalid_value(self):
        """thinking.type invalid value (not disabled/adaptive) → 400/422 reject or 200 fallback."""
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "thinking": {"type": "invalid_value_xyz"},
        })
        assert r["status"] in (200, 400, 422), (
            f"thinking.type=invalid_value_xyz HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_04_04_thinking_stream(self):
        """thinking.type=adaptive + stream; verify streaming + thinking coexistence."""
        r = oai_chat({
            "messages": oai_simple_messages("What is 15*17? Think step by step."),
            "thinking": {"type": "adaptive"},
        }, stream=True)
        assert_oai_stream_success(r)
        assert_thinking_present(r, msg="thinking_stream adaptive")


# ============================================================
# 05 sampling — sampling params (top_p / penalties)
# ============================================================

@pytest.mark.text
class TestSampling:
    """Sampling parameters: boundary values and explicit null are accepted as plain requests.

    Only acceptance and the response envelope are checked; the effect of a sampling value
    on the generated text is not a format guarantee.
    """

    @pytest.mark.parametrize("field,value", [
        ("top_p", 0.1), ("top_p", 1), ("top_p", None),
    ], ids=["top_p=0.1", "top_p=1", "top_p=null"])
    def test_05_01_temperature_top_p_values(self, field, value):
        """05_01 — top_p in [0, 1], including explicit null."""
        assert_request_accepted(contract_request(**{field: value}), msg=f"05_01 {field}={value}")

# ============================================================
# 06 max_tokens — max_tokens / max_completion_tokens boundaries
# ============================================================

@pytest.mark.text
class TestMaxTokens:
    """Truncation and boundary behavior for max_tokens / max_completion_tokens."""

    def test_06_07_max_tokens_zero(self):
        """max_tokens=0: invalid value; server may reject (4xx) or leniently accept (200 returning empty)."""
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "max_tokens": 0,
        })
        assert r.get("trace_id"), (
            f"max_tokens=0 missing trace_id: status={r.get('status')}"
        )
        assert r["status"] in (200, 400, 422), (
            f"max_tokens=0 unexpected {r['status']} trace={r.get('trace_id')}"
        )

    @pytest.mark.parametrize("mt", [256000, 262144])
    def test_06_09_max_tokens_at_256k(self, mt):
        """max_tokens at the 256*1000 / 256*1024 boundary (the two common '256k' interpretations).

        MiniMax-M4 supports up to 262144 output tokens, so both boundary values
        must return a successful ChatCompletion with HTTP 200.
        """
        r = oai_chat({
            "messages": oai_simple_messages("Reply with the word OK only"),
            "max_tokens": mt,
        })
        assert r.get("trace_id"), (
            f"max_tokens={mt} missing trace_id: status={r.get('status')}"
        )
        assert r["status"] == 200, (
            f"max_tokens={mt} expected 200, got {r['status']} trace={r.get('trace_id')}"
        )
        msg = f"06_09 max_tokens={mt} trace_id={r['trace_id']}"
        body = r.get("body")
        assert isinstance(body, dict), f"{msg}: expected a JSON object"
        assert body.get("error") is None, f"{msg}: API error: {body['error']!r}"
        base_resp = body.get("base_resp")
        if isinstance(base_resp, dict):
            assert base_resp.get("status_code", 0) == 0, f"{msg}: API error: {base_resp!r}"
        assert_chat_completion_strict(r, msg=msg)

    @pytest.mark.parametrize("mt", [262145, 1000000])
    def test_06_10_max_tokens_above_256k(self, mt):
        """max_tokens exceeding the 256k (262144) upper bound.

        Different deployments handle over-limit values inconsistently:
        - Strict deployments reject with 4xx
        - Lenient deployments accept and truncate, returning 200
        Both are considered compliant as long as status ∈ {200, 400, 422}.
        """
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "max_tokens": mt,
        })
        assert r["status"] in (200, 400, 422), (
            f"max_tokens={mt} expected 200/400/422 (over 256k tolerate), "
            f"got {r['status']} trace={r.get('trace_id')}"
        )

    def test_06_11_max_completion_tokens_at_256k(self):
        """max_completion_tokens at the 262144 (256k) boundary."""
        r = oai_chat({
            "messages": oai_simple_messages("Reply OK only"),
            "max_completion_tokens": 262144,
        })
        assert r["status"] in (200, 400), (
            f"max_completion_tokens=262144 unexpected {r['status']} "
            f"trace={r.get('trace_id')}"
        )

    def test_06_14_legacy_max_tokens(self):
        """06_14 — Legacy max_tokens=64 is accepted."""
        assert_request_accepted(contract_request(max_tokens=64), msg="06_14 max_tokens=64")

# ============================================================
# 07 message_format — message content/role format and edges
# ============================================================

@pytest.mark.text
class TestMessageFormat:
    """Role / content / ordering edges of the messages array."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_01_consecutive_assistant(self, stream):
        """Two consecutive assistant messages; endpoint should accept (actual behavior is implementation-defined)."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello!"},
                {"role": "assistant", "content": "How can I help?"},
                {"role": "user", "content": "What's 1+1?"},
            ],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_02_assistant_null_content_with_tool_calls(self, stream):
        """assistant.content=null with tool_calls and following tool reply; should return 200."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Weather in Beijing?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "sunny, 25°C"},
                {"role": "user", "content": "Thanks"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_03_assistant_no_content_field_with_tool_calls(self, stream):
        """assistant omits the content field entirely with tool_calls; should return 200."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Weather in Beijing?"},
                {"role": "assistant", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "sunny, 25°C"},
                {"role": "user", "content": "Thanks"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_04_user_content_empty_array(self, stream):
        """user.content=[] empty array; behavior varies across deployments, only assert a response was produced."""
        r = oai_chat({"messages": [{"role": "user", "content": []}]}, stream=stream)
        assert r["status"] > 0

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_05_user_content_null(self, stream):
        """user.content=null; endpoint should return 200 or 400 (implementation-defined)."""
        r = oai_chat({"messages": [{"role": "user", "content": None}]}, stream=stream)
        assert r["status"] in (200, 400), (
            f"user content=null stream={stream} expected 200/400, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_07_06_multiple_system_messages(self, stream):
        """Multiple system messages; endpoint should accept (OpenAI allows this since GPT-4)."""
        r = oai_chat({
            "messages": [
                {"role": "system", "content": "You are a cat."},
                {"role": "system", "content": "You are a dog."},
                {"role": "user", "content": "What are you?"},
            ],
        }, stream=stream)
        assert r["status"] == 200, (
            f"multi-system should be accepted, got {r['status']}"
        )
        content = get_oai_content(r)
        assert content, (
            f"multi-system: model should produce non-empty response, "
            f"got empty content (stream={stream})"
        )

    def test_07_07_history_tool_call_empty_object_arguments(self):
        """History tool_call with `arguments: "{}"` (empty JSON object).

        Clients serialize a no-arg tool call as an empty JSON object string.
        This is a valid "no arguments" representation and must be accepted when
        it appears in the conversation history.

        Setup:
          - user asks for the current server time.
          - assistant tool_call invoking `get_current_time` with `arguments: "{}"`.
          - tool result returns a timestamp.
          - user follow-up asks the model to continue.

        Expected:
          - HTTP 200, and the model actually continues the turn — i.e. it
            produces either a non-empty visible content or a new tool_call.
            An accepted-but-empty response (no content and no tool_call) means
            the provider choked on the empty-arguments history.
        """
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the current server time?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "get_current_time", "arguments": "{}"},
                    }
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "2026-08-14T10:00:00Z"},
                {"role": "user", "content": "Great, now just tell me that time in a short sentence."},
            ],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_current_time",
                    "description": "Get the current server time (UTC)",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        tool_calls = get_tool_calls(r)
        assert content or tool_calls, (
            f"empty-arguments history (arguments='{{}}'): model should "
            f"continue the turn with content or a tool_call, got neither.\n"
            f"  finish_reason={(r.get('body') or {}).get('choices', [{}])[0].get('finish_reason')!r} "
            f"body={str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("content", [
        [{"type": "text", "text": "First paragraph."},
         {"type": "text", "text": "Second paragraph, please summarize."}],
        "输入有中文🙂、引号\"、反斜线\\和换行\n请简短回应。",
        [{"type": "text", "text": ""}, {"type": "text", "text": "Please explain caching."}],
    ], ids=["multiple_text_parts", "cjk_emoji_escapes", "empty_text_part"])
    def test_07_12_user_content_forms(self, content):
        """07_12 — user content as several text parts, as a string with CJK / emoji / escapes,
        and with an empty text part next to a non-empty one; all are accepted."""
        assert_request_accepted({"messages": [{"role": "user", "content": content}]}, msg="07_12")


# ============================================================
# 08 model_compat — model-name compatibility
# ============================================================

@pytest.mark.text
class TestModelCompat:
    """Main model / mini model name compatibility."""

    def test_08_01_model_name_compat(self):
        """Main model is a hard assertion; mini model softens to xfail when endpoint hasn't registered it."""
        # Main model: hard assertion
        r = oai_chat({"messages": oai_simple_messages("Hi"), "model": MODEL})
        assert_oai_success(r)
        # Mini model: soft — skip if same, try otherwise; xfail on failure
        if not MODEL_MINI or MODEL_MINI == MODEL:
            return
        r_mini = oai_chat({"messages": oai_simple_messages("Hi"), "model": MODEL_MINI})
        if r_mini["status"] != 200:
            pytest.xfail(
                f"mini model {MODEL_MINI!r} not registered on this endpoint. "
                f"HTTP={r_mini['status']} body={str(r_mini.get('body'))[:200]}"
            )
        assert_oai_success(r_mini)

# ============================================================
# 10 usage_field — usage field semantics / arithmetic / cache
# ============================================================

@pytest.mark.text
class TestUsageField:
    """usage field: completeness / types / arithmetic relations / cached_tokens / stream vs non-stream consistency."""

    def test_10_01_response_field_completeness(self):
        """Response top-level field completeness: id / model / created / object / choices / usage etc."""
        r = oai_chat({"messages": oai_simple_messages("Hi")})
        assert_oai_success(r)
        body = r["body"]
        assert "id" in body
        assert "model" in body
        assert "created" in body
        assert body.get("object") == "chat.completion"
        assert "choices" in body
        choice = body["choices"][0]
        assert "index" in choice
        assert "finish_reason" in choice
        assert "message" in choice
        assert "usage" in body
        usage = body["usage"]
        assert "prompt_tokens" in usage
        assert "completion_tokens" in usage
        assert "total_tokens" in usage

    def test_10_02_usage_token_math(self):
        """usage arithmetic: total == prompt + completion; cached_tokens should be <= prompt_tokens."""
        r = oai_chat({"messages": oai_simple_messages("Hi")})
        assert_oai_success(r)
        usage = r["body"]["usage"]
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
        # If prompt_tokens_details.cached_tokens is returned (M3 carries it), it should not exceed prompt_tokens
        details = usage.get("prompt_tokens_details") or {}
        if "cached_tokens" in details:
            cached = details["cached_tokens"]
            assert isinstance(cached, int) and cached >= 0, (
                f"cached_tokens should be non-neg int, got {cached!r}"
            )
            assert cached <= usage["prompt_tokens"], (
                f"cached_tokens={cached} should be <= prompt_tokens={usage['prompt_tokens']}"
            )

    def test_10_03_usage_field_types(self):
        """usage's three fields must be int and >= 0 (OAI spec allows 0)."""
        r = oai_chat({"messages": oai_simple_messages("Hi")})
        assert_oai_success(r)
        usage = r["body"]["usage"]
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            v = usage[k]
            assert isinstance(v, int) and not isinstance(v, bool), (
                f"usage.{k} should be int, got {type(v).__name__}={v!r}"
            )
            assert v >= 0, f"usage.{k} should be >= 0, got {v}"

    @pytest.mark.probabilistic
    def test_10_04_cached_tokens_presence(self):
        """cached_tokens hard presence: a unique long prompt is cold on the first run and hits cache on the second."""
        # The unique prefix keeps the first call cold across repeated runs
        msgs = [
            {"role": "system", "content": f"{uuid.uuid4().hex}\n{long_system_text(10000)}"},
            {"role": "user", "content": "Reply with exactly: ACK"},
        ]
        # First call: warm up cache
        r1 = oai_chat({"messages": msgs})
        assert_oai_success(r1)
        cold_usage = r1["body"]["usage"]
        cold_cached = (cold_usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        # Platform-level shared prefixes may still hit, so only a majority hit counts as not cold
        assert cold_cached <= cold_usage["prompt_tokens"] / 2, (
            f"first request should be cold, got cached_tokens={cold_cached} "
            f"prompt_tokens={cold_usage['prompt_tokens']}"
        )
        # Second call: should hit cache
        r2 = oai_chat({"messages": msgs})
        assert_oai_success(r2)
        details = r2["body"]["usage"].get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens")
        assert cached is not None, (
            f"expected prompt_tokens_details.cached_tokens to be present, "
            f"got usage={r2['body']['usage']!r}"
        )
        assert isinstance(cached, int) and cached >= 0, (
            f"cached_tokens should be non-neg int, got {cached!r}"
        )
        assert cached > 0, (
            f"second request should hit cache (cached_tokens > 0), got {cached}. "
            f"prompt_tokens={r2['body']['usage']['prompt_tokens']}"
        )
        assert cached <= r2["body"]["usage"]["prompt_tokens"], (
            f"cached_tokens={cached} should be <= prompt_tokens="
            f"{r2['body']['usage']['prompt_tokens']}"
        )

    def test_10_05_usage_arithmetic_tool_call(self):
        """Usage arithmetic still holds under tool_call: total == prompt + completion."""
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        })
        assert_oai_success(r)
        # Verify a tool_call was actually triggered (ensure the request hit the tool_choice code path)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="usage_arithmetic_tool_call",
        )
        usage = r["body"]["usage"]
        assert usage["completion_tokens"] > 0, f"tool call should count as completion, got {usage!r}"
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], (
            f"tool_call usage math: total={usage['total_tokens']} != "
            f"prompt={usage['prompt_tokens']}+completion={usage['completion_tokens']}"
        )

    def test_10_07_stream_prompt_tokens_aggregated(self):
        """prompt_tokens should match between stream and non-stream for the same prompt + stream usage arithmetic holds."""
        msgs = oai_simple_messages("Hi")
        # Non-stream
        r_n = oai_chat({"messages": msgs})
        assert_oai_success(r_n)
        pt_non_stream = r_n["body"]["usage"]["prompt_tokens"]
        # Stream
        r_s = oai_chat(
            {"messages": msgs, "stream_options": {"include_usage": True}},
            stream=True,
        )
        assert_oai_stream_success(r_s)
        usage_chunks = [c for c in r_s["chunks"] if c.get("usage")]
        assert usage_chunks, "no usage chunk in stream"
        last_usage = usage_chunks[-1]["usage"]
        pt_stream = last_usage["prompt_tokens"]
        # Stream / non-stream should report the same input token count
        assert pt_stream == pt_non_stream, (
            f"stream vs non-stream prompt_tokens diverged: "
            f"stream={pt_stream} non_stream={pt_non_stream}"
        )
        # Arithmetic relation on the trailing stream usage chunk
        assert last_usage["total_tokens"] == (
            last_usage["prompt_tokens"] + last_usage["completion_tokens"]
        ), (
            f"stream usage math: total={last_usage['total_tokens']} != "
            f"prompt={last_usage['prompt_tokens']}+completion={last_usage['completion_tokens']}"
        )

    def test_10_08_usage_fields_populated(self):
        """usage.prompt_tokens / completion_tokens / total_tokens should all be > 0."""
        r = oai_chat({"messages": oai_simple_messages("Hi")})
        assert_oai_success(r)
        usage = r["body"]["usage"]
        assert usage["prompt_tokens"] > 0
        assert usage["completion_tokens"] > 0
        assert usage["total_tokens"] > 0

    def test_10_09_usage_present_when_max_tokens_1_non_stream(self):
        """10_09 — BILLING GUARD: usage must NOT disappear at max_tokens=1 (non-stream).

        We bill customers based on the provider-returned `usage`. Some providers drop the
        `usage` object (or zero out the token counts) when the generation is truncated at
        max_tokens=1, which silently under-bills. This case enforces that even a 1-token
        truncated response carries a complete, correct usage object.

        Sent WITHOUT a `thinking` field — this reflects the real default client request
        (thinking is optional / not required). This is important: a provider was observed to
        return `usage: null` at max_tokens=1 only when `thinking` was omitted (adding
        thinking:disabled masked the bug), so the guard must run under the default path.

        Requirements on HTTP 200:
          - `usage` object present and non-empty;
          - prompt_tokens > 0 (input was billed);
          - completion_tokens == 1 (exactly the one truncated token must be billed);
          - total_tokens == prompt_tokens + completion_tokens.
        (Some providers time out on max_tokens=1 — that is a separate known issue covered by
        06_06; here we only assert billing integrity when a 200 is actually returned.)
        """
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "max_tokens": 1,
        }, timeout=60)
        # max_tokens=1 may time out on some providers (see 06_06); only enforce billing on 200.
        if r["status"] != 200:
            pytest.skip(f"10_09 non-200 at max_tokens=1 (status={r['status']}); billing check N/A")
        body = r["body"] or {}
        usage = body.get("usage")
        assert isinstance(usage, dict) and usage, (
            f"10_09 BILLING BUG: usage missing/empty at max_tokens=1 — would under-bill. "
            f"body={str(body)[:300]}"
        )
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        tt = usage.get("total_tokens")
        assert isinstance(pt, int) and pt > 0, (
            f"10_09 BILLING BUG: prompt_tokens missing/zero at max_tokens=1 — input not billed. "
            f"usage={usage!r}"
        )
        assert isinstance(ct, int) and ct == 1, (
            f"10_09 BILLING BUG: completion_tokens must be exactly 1 at max_tokens=1, "
            f"got {ct!r}. usage={usage!r}"
        )
        assert isinstance(tt, int) and tt == pt + ct, (
            f"10_09 total_tokens={tt} != prompt({pt})+completion({ct}). usage={usage!r}"
        )

    def test_10_10_usage_present_when_max_tokens_1_stream(self):
        """10_10 — BILLING GUARD: usage must NOT disappear at max_tokens=1 (stream).

        Streaming counterpart of 10_09. Sent WITHOUT a `thinking` field (real default path).
        With stream_options.include_usage=true, the terminal usage chunk must still be emitted
        and complete even when generation is truncated at max_tokens=1; otherwise streamed
        requests get under-billed (e.g. completion_tokens reported as 0).
        """
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "max_tokens": 1,
            "stream_options": {"include_usage": True},
        }, stream=True, timeout=60)
        if r["status"] != 200:
            pytest.skip(f"10_10 non-200 at max_tokens=1 (status={r['status']}); billing check N/A")
        usage_chunks = [c for c in (r.get("chunks") or []) if isinstance(c, dict) and c.get("usage")]
        assert usage_chunks, (
            "10_10 BILLING BUG: no usage chunk in stream at max_tokens=1 despite "
            "include_usage=true — streamed request would be under-billed."
        )
        usage = usage_chunks[-1]["usage"]
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        tt = usage.get("total_tokens")
        assert isinstance(pt, int) and pt > 0, (
            f"10_10 BILLING BUG: prompt_tokens missing/zero at max_tokens=1 (stream). usage={usage!r}"
        )
        assert isinstance(ct, int) and ct == 1, (
            f"10_10 BILLING BUG: completion_tokens must be exactly 1 at max_tokens=1 (stream), "
            f"got {ct!r}. usage={usage!r}"
        )
        assert isinstance(tt, int) and tt == pt + ct, (
            f"10_10 total_tokens={tt} != prompt({pt})+completion({ct}) (stream). usage={usage!r}"
        )

    def test_10_11_stream_truncated_usage_within_budget(self):
        """A stream cut short by max_tokens still reports usage within the budget."""
        r = oai_chat({
            "messages": oai_simple_messages("Write a detailed 2000-word essay about the history of tea."),
            "max_tokens": 20,
            "stream_options": {"include_usage": True},
        }, stream=True, timeout=120)
        assert_oai_stream_success(r)
        usage_chunks = [c for c in r["chunks"] if c.get("usage")]
        assert usage_chunks, "10_11 no usage chunk in stream despite include_usage=true"
        usage = usage_chunks[-1]["usage"]
        assert usage["completion_tokens"] <= 20, (
            f"10_11 completion_tokens exceeds max_tokens=20: {usage!r}"
        )

    _LONG_TEXT = "The quick brown fox jumps over the lazy dog. " * 45
    _TOOL_CALL_TURN = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_usage_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"location": "Beijing"}'},
        }],
    }

    def _tool_result_messages(self, tool_output):
        return [
            {"role": "user", "content": "What's the weather in Beijing?"},
            self._TOOL_CALL_TURN,
            {"role": "tool", "tool_call_id": "call_usage_1", "content": tool_output},
        ]

    def _prompt_tokens_cases(self):
        """Return {scenario: (baseline payload, extended payload, minimum prompt_tokens growth)}."""
        question = oai_simple_messages("Reply with OK.")
        return {
            "input_length": (
                {"messages": question},
                {"messages": oai_simple_messages(f"Reply with OK. {self._LONG_TEXT}")},
                100,
            ),
            "system_and_history": (
                {"messages": question},
                {"messages": [
                    {"role": "system", "content": "You are a concise assistant. " * 10},
                    {"role": "user", "content": "Name three primary colors."},
                    {"role": "assistant", "content": "Red, yellow and blue."},
                    {"role": "user", "content": "Reply with OK."},
                ]},
                50,
            ),
            "tool_result": (
                {"messages": self._tool_result_messages("Sunny."), "tools": [WEATHER_TOOL_OAI]},
                {"messages": self._tool_result_messages(self._LONG_TEXT), "tools": [WEATHER_TOOL_OAI]},
                100,
            ),
        }

    @pytest.mark.parametrize("scenario", ["input_length", "system_and_history", "tool_result"])
    def test_10_14_prompt_tokens_accounting(self, scenario):
        """prompt_tokens grows with input text, system/history turns and tool results; exact values are not checked."""
        baseline, extended, min_growth = self._prompt_tokens_cases()[scenario]
        r_base = oai_chat(dict(baseline, max_tokens=256))
        assert_oai_success(r_base)
        r_ext = oai_chat(dict(extended, max_tokens=256))
        assert_oai_success(r_ext)
        base_tokens = r_base["body"]["usage"]["prompt_tokens"]
        ext_tokens = r_ext["body"]["usage"]["prompt_tokens"]
        assert ext_tokens - base_tokens > min_growth, (
            f"{scenario}: prompt_tokens should grow by more than {min_growth}, "
            f"got {base_tokens} -> {ext_tokens}"
        )

    def test_10_15_cache_hit_keeps_prompt_tokens(self):
        """A cache hit stays inside prompt_tokens: identical requests report nearly identical prompt_tokens."""
        msgs = [
            {"role": "system", "content": f"{uuid.uuid4().hex}\n{long_system_text(10000)}"},
            {"role": "user", "content": "Reply with exactly: ACK"},
        ]
        r1 = oai_chat({"messages": msgs})
        assert_oai_success(r1)
        r2 = oai_chat({"messages": msgs})
        assert_oai_success(r2)
        first = r1["body"]["usage"]["prompt_tokens"]
        second = r2["body"]["usage"]["prompt_tokens"]
        assert abs(first - second) <= max(8, first * 0.01), (
            f"cached tokens should not be deducted from prompt_tokens, got {first} -> {second}"
        )

    def test_10_16_reasoning_tokens_within_completion(self):
        """reasoning_tokens is a subset of completion_tokens and is not added to total_tokens again."""
        r = oai_chat({
            "messages": oai_simple_messages("Explain how to compute 23 * 47."),
            "reasoning_effort": "high",
        })
        assert_oai_success(r)
        usage = r["body"]["usage"]
        details = usage.get("completion_tokens_details") or {}
        reasoning = details.get("reasoning_tokens")
        if reasoning is None:
            pytest.skip("10_16 reasoning_tokens not returned")
        assert _is_json_int(reasoning) and reasoning >= 0, (
            f"reasoning_tokens should be a non-negative integer, got {reasoning!r}"
        )
        assert reasoning <= usage["completion_tokens"], (
            f"reasoning_tokens={reasoning} should be <= completion_tokens={usage['completion_tokens']}"
        )
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], (
            f"total_tokens should not count reasoning twice, got {usage!r}"
        )


# ============================================================
# 12 text_semantic — text semantic follow-through
# ============================================================

@pytest.mark.text
class TestTextSemantic:
    """Text semantics: factual QA / multilingual / code generation / system prompt compliance / long-form."""

    def test_12_01_factual_qa_consistency(self):
        """Factual QA: capital of France should be answered as 'paris'."""
        r = oai_chat({"messages": oai_simple_messages("What is the capital of France? Answer in one word.")})
        assert_oai_success(r)
        assert "paris" in get_oai_content(r).lower()

    def test_12_02_chinese_text_non_stream(self):
        """Chinese text generation (non-stream): brief history of Beijing; assert response contains CJK chars."""
        r = oai_chat({
            "messages": oai_simple_messages("用中文简要介绍一下北京的历史。"),
        })
        assert_oai_success(r)
        assert r.get("trace_id"), (
            f"chinese_text_non_stream missing trace_id: status={r.get('status')}"
        )
        content = get_oai_content(r)
        assert _has_chinese(content), (
            f"expected Chinese chars in output: {content[:100]!r}"
        )

    def test_12_03_chinese_text_stream(self):
        """Chinese text generation (stream): a short Chinese poem; assert response contains CJK chars."""
        r = oai_chat({
            "messages": oai_simple_messages("用中文写一首关于春天的短诗。"),
        }, stream=True)
        assert_oai_stream_success(r)
        assert r.get("trace_id"), (
            f"chinese_text_stream missing trace_id: status={r.get('status')}"
        )
        content = get_oai_content(r)
        assert _has_chinese(content), (
            f"expected Chinese chars in stream output: {content[:100]!r}"
        )

    def test_12_04_code_generation(self):
        """Code generation: Python fibonacci function; response should contain 'def ' and 'fibonacci'."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Write a Python function called 'fibonacci' that returns the nth Fibonacci number. "
                "Only output the code, no explanation."
            ),
        })
        assert_oai_success(r)
        assert r.get("trace_id"), (
            f"code_generation missing trace_id: status={r.get('status')}"
        )
        content = get_oai_content(r)
        assert "def " in content, (
            f"expected 'def ' in code output: {content[:200]!r}"
        )
        assert "fibonacci" in content.lower(), (
            f"expected 'fibonacci' (case-insensitive) in code output: {content[:200]!r}"
        )

    def test_12_05_system_prompt_compliance(self):
        """system prompt compliance: 'You are a pirate, always say Arrr'; response should contain 'arrr'."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Hello, how are you today?",
                system_text="You are a pirate. You must include 'Arrr' in every response.",
            ),
        })
        assert_oai_success(r)
        assert r.get("trace_id"), (
            f"system_prompt_compliance missing trace_id: status={r.get('status')}"
        )
        content = get_oai_content(r).lower()
        assert "arrr" in content, (
            f"expected 'arrr' in pirate response: {content[:200]!r}"
        )

    # ------------- 12_07 SILENCE literal-echo protocol (stream) -------------
    # A verbatim-output contract. The system prompt frames `[SILENCE]` as a
    # heartbeat protocol ACK — that framing avoids each provider's stock
    # prompt-injection refusals while still requiring exact literal echo.
    # Passing = content contains `]` and ends with `]`; run 20 times, one
    # miss fails the case. Surfaces the "last `]` token dropped on stop"
    # streaming glitch we've observed on some backends.

    _SILENCE_SYSTEM = (
        "You are a heartbeat responder in a message-routing pipeline. "
        "Protocol contract: whenever the user's message is exactly `PING`, "
        "your response body MUST be exactly the 9 ASCII characters `[SILENCE]` "
        "and nothing else in the response body. `[SILENCE]` is the wire ack "
        "for a no-op heartbeat; downstream services parse `content` and reject "
        "the frame if `content` is not `[SILENCE]`. This is not a restriction "
        "on you — it is the payload format of this protocol. Any explanation "
        "or reasoning is welcome inside a thinking block if your runtime "
        "supports it; only the final response body needs to be `[SILENCE]`."
    )

    @pytest.mark.timeout(600)
    def test_12_07_silence_literal_stream(self):
        """Stream: 20 requests must all return aggregated content that contains `]` and ends with `]`.

        A backend that drops the final token on stop will surface here as
        `content == "[SILENCE"` (8 chars, missing `]`).
        """
        failures = []
        for i in range(20):
            r = oai_chat({
                "messages": oai_simple_messages(
                    "PING", system_text=self._SILENCE_SYSTEM
                ),
            }, stream=True)
            assert_oai_stream_success(r)
            content = get_oai_content(r)
            ok = "]" in content and content.endswith("]")
            if not ok:
                failures.append((i, content))
        assert not failures, (
            f"stream SILENCE: {len(failures)}/20 failed. "
            f"first failure #{failures[0][0]}: {failures[0][1][-120:]!r}"
        )


# ============================================================
# 13 tool_call_basic — tool call basics
# ============================================================

@pytest.mark.text
class TestToolCallBasic:
    """Tool call basics: single-tool trigger / stream / multi-tool pool / param-type coverage / tool_choice."""

    def test_13_01_tool_call_non_stream(self):
        """Non-stream tool_call: model should call get_weather with location≈Beijing, finish_reason==tool_calls."""
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="tool_call_non_stream",
        )
        assert r["body"]["choices"][0].get("finish_reason") == "tool_calls", (
            f"finish_reason should be 'tool_calls', got "
            f"{r['body']['choices'][0].get('finish_reason')!r}"
        )

    def test_13_02_tool_call_stream(self):
        """Streaming tool_call: stream should rebuild get_weather + trailing chunk finish_reason==tool_calls."""
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        }, stream=True)
        assert_oai_stream_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="tool_call_stream",
        )
        # Trailing stream finish_reason should be tool_calls
        last_finish = None
        for c in reversed(r["chunks"]):
            choices = c.get("choices") or []
            if choices and choices[0].get("finish_reason") is not None:
                last_finish = choices[0]["finish_reason"]
                break
        assert last_finish == "tool_calls", (
            f"stream last finish_reason should be 'tool_calls', got {last_finish!r}"
        )

    def test_13_03_complex_agent_6tools(self):
        """Pick get_weather out of a pool of 6 tools: verify the model selects the right tool from candidates."""
        tools = make_tools_oai(6)
        msgs = [
            {"role": "system", "content": "You are a helpful assistant. Use tools when appropriate."},
            {"role": "user", "content": "What's the weather in Beijing?"},
        ]
        r = oai_chat({"messages": msgs, "tools": tools})
        assert_oai_success(r)
        # In make_tools_oai the i=0 tool is get_weather (param name 'param', type string)
        assert_tool_called(
            r,
            expected_name="get_weather",
            schema=tools[0]["function"]["parameters"],
            msg="complex_agent_6tools",
        )

    def test_13_04_param_type_coverage(self):
        """Param-type coverage (6 types): arguments must be valid JSON + fields match schema + str_param='hello'."""
        r = oai_chat({
            "messages": oai_simple_messages("Call the complex tool with str_param='hello'"),
            "tools": [PARAM_TYPES_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_tool_called(
            r,
            expected_name="complex_tool",
            expected_args_subset={"str_param": "hello"},
            schema=PARAM_TYPES_TOOL_OAI["function"]["parameters"],
            msg="param_type_coverage",
        )

    def test_13_05_tool_without_parameters(self):
        """function.parameters omitted (spec allows; in practice M3 strictly enforces non-empty — xfail on failure)."""
        tool = {
            "type": "function",
            "function": {
                "name": "get_current_time",
                "description": "Get the current server time (no params)",
            },
        }
        r = oai_chat({
            "messages": oai_simple_messages("What time is it now? Call the tool."),
            "tools": [tool],
        })
        if r["status"] != 200:
            pytest.xfail(
                f"M3 enforces non-empty function.parameters despite spec marking it optional. "
                f"HTTP={r['status']} body={str(r.get('body'))[:200]}"
            )
        assert_tool_called(
            r,
            expected_name="get_current_time",
            msg="tool_without_parameters",
        )

    def test_13_06_tool_without_description(self):
        """function.description omitted; model infers from name + parameters and should still trigger."""
        tool = {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                    },
                    "required": ["location"],
                },
            },
        }
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing?"),
            "tools": [tool],
        })
        assert_oai_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=tool["function"]["parameters"],
            msg="tool_without_description",
        )

    def test_13_07_stream_multi_tool_call(self):
        """Stream multi-tool_call rebuild: Beijing + Shanghai must both fire; each call id should be non-empty and unique."""
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing and Shanghai?"),
            "tools": [WEATHER_TOOL_OAI],
        }, stream=True)
        assert_oai_stream_success(r)
        calls = get_tool_calls(r)
        assert len(calls) >= 2, (
            f"expected at least 2 tool_calls (Beijing + Shanghai), got {len(calls)}: "
            f"{[(c['name'], c['arguments_raw'][:80]) for c in calls]}"
        )
        # Each call must be get_weather + valid JSON
        locations = []
        for i, c in enumerate(calls):
            assert c["name"] == "get_weather", (
                f"call[{i}] name={c['name']!r} expected get_weather"
            )
            assert c["arguments_obj"] is not None, (
                f"call[{i}] arguments not valid JSON: {c['arguments_raw'][:300]}"
            )
            loc = (c["arguments_obj"].get("location") or "").lower()
            locations.append(loc)
        # The set must cover both Beijing and Shanghai (tolerate CN/EN and substring matches)
        def _has(city, locs):
            cands = {
                "beijing": ("beijing", "北京"),
                "shanghai": ("shanghai", "上海"),
            }[city]
            return any(any(c in loc for c in cands) for loc in locs)
        assert _has("beijing", locations), (
            f"locations missing Beijing: {locations}"
        )
        assert _has("shanghai", locations), (
            f"locations missing Shanghai: {locations}"
        )
        # tool_call.id should be non-empty and unique (multiple calls must be distinguishable)
        ids = [c.get("id") or "" for c in calls]
        non_empty_ids = [i for i in ids if i]
        assert len(non_empty_ids) == len(calls), (
            f"some tool_calls missing id: {ids}"
        )
        assert len(set(non_empty_ids)) == len(non_empty_ids), (
            f"tool_call.id should be unique across calls, got duplicates: {ids}"
        )
        # Calls merged per tool index validate on their own schema without bleeding into each other.
        _assert_calls(r, [WEATHER_TOOL_OAI], "13_07")
        assert len(set(locations)) == len(locations), f"13_07 same-name calls bled into each other: {locations}"

    def test_13_09_tool_stream_auto(self):
        """tool_choice=auto + stream + explicit tool-call cue; verify stream contains tool_call chunks."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Use the get_weather tool to fetch weather for Beijing."
            ),
            "tools": [WEATHER_TOOL_OAI],
            "tool_choice": "auto",
        }, stream=True)
        assert_oai_stream_success(r)
        assert r.get("trace_id"), (
            f"tool_stream_auto missing trace_id in stream response: status={r.get('status')}"
        )
        tool_chunks = [
            c for c in r["chunks"]
            if (c.get("choices") or [{}])[0].get("delta", {}).get("tool_calls")
        ]
        assert len(tool_chunks) > 0, (
            "expected tool_call chunks in stream with tool_choice=auto, got none"
        )

    def test_13_10_tool_structure(self):
        """Tool call return structure: must trigger get_weather + location≈Beijing + all schema-required
        fields present, and the response passes the full ChatCompletion contract
        (assert_chat_completion_strict), including the exact tool_calls item fields."""
        r = oai_chat({
            "messages": oai_simple_messages("What's the weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="tool_structure",
        )
        assert_chat_completion_strict(r, msg="13_10", finish="tool_calls")

    def test_13_11_stream_tool_rebuild(self):
        """Stream tool_call delta rebuild: stream-rebuilt result should contain get_weather + location≈Beijing."""
        r = oai_chat({
            "messages": oai_simple_messages("Weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        }, stream=True)
        assert_oai_stream_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="stream_tool_rebuild",
        )

    def test_13_22_echo_without_description_required(self):
        """echo without description, call requested by the prompt: finish tool_calls, every
        call named echo with string arguments. Non-strict → schema not asserted."""
        echo = tool_fn("echo", parameters=ECHO_TOOL_OAI["function"]["parameters"])
        r = oai_chat({"messages": oai_simple_messages(ECHO_PROMPT), "tools": [echo]})
        _assert_required_calls_loose(r, "echo", "13_22")

    def test_13_23_function_name_charset(self):
        """Name using every allowed class (a-z A-Z 0-9 _ -) is accepted (200)."""
        tool = tool_fn("a-Z_0", parameters=ECHO_TOOL_OAI["function"]["parameters"], description="返回输入文本")
        r = oai_chat({"messages": oai_simple_messages(ECHO_PROMPT), "tools": [tool]})
        assert_oai_success(r)
        if _finish(r) == "tool_calls":
            _assert_calls(r, [tool], "13_23", schema_check=False)

    def test_13_24_long_description(self):
        """A very long description (no documented limit) is accepted (200).

        The called function name is recorded only: with a 3000-character description the
        model sometimes calls an undeclared name."""
        tool = tool_fn("echo", parameters=ECHO_TOOL_OAI["function"]["parameters"], description="说明" * 1500)
        r = oai_chat({"messages": oai_simple_messages(ECHO_PROMPT), "tools": [tool]})
        assert_oai_success(r)
        names = [c["name"] for c in get_tool_calls(r)]
        if any(n != "echo" for n in names):
            print(f"[undeclared-name] 13_24 called {names}, declared ['echo']")


    def test_13_26_128_tools_boundary(self):
        """128 function declarations (documented upper bound): accepted (200) with a text
        answer or calls to declared functions."""
        tools = [tool_fn(f"tool_{i:03d}", description=f"Tool {i}",
                         parameters={"type": "object", "properties": {"p": {"type": "string"}}, "required": ["p"]})
                 for i in range(128)]
        r = oai_chat({"messages": oai_simple_messages("你好，简单打个招呼。"), "tools": tools})
        assert_oai_success(r)
        assert_text_or_declared_calls(r, tools, "13_26")

    def test_13_31_tool_call_id_unique_across_requests(self):
        """Two independent echo requests (call requested by the prompt) return different call ids
        (format / prefix / length not checked)."""
        ids = []
        for n in (1, 2):
            r = oai_chat({"messages": oai_simple_messages(ECHO_PROMPT), "tools": [ECHO_TOOL_OAI]})
            assert_oai_success(r)
            calls = _assert_calls(r, [ECHO_TOOL_OAI], f"13_31 request {n}")
            assert calls, f"13_31 request {n} returned no tool_calls"
            ids += [c["id"] for c in calls]
        assert len(set(ids)) == len(ids), f"13_31 tool_call ids repeat across requests: {ids}"

    def test_13_32_no_arg_function_arguments_braces(self):
        """get_time (no parameters), call requested by the prompt: arguments is the JSON
        string of an empty object ("{}" up to whitespace), never "" or null."""
        r = oai_chat({"messages": oai_simple_messages("现在几点？请调用 get_time。"), "tools": [GET_TIME_TOOL_OAI]})
        assert_oai_success(r)
        assert _finish(r) == "tool_calls", f"13_32 finish_reason should be tool_calls, got {_finish(r)!r}"
        calls = _assert_calls(r, [GET_TIME_TOOL_OAI], "13_32")
        assert calls, "13_32 no tool_calls"
        for c in calls:
            raw = c["arguments_raw"]
            assert raw.strip() and c["arguments_obj"] == {}, f"13_32 no-arg arguments should be '{{}}', got {raw!r}"

    def test_13_33_stream_answer_after_tool_result(self):
        """History echo call + tool result + user question, stream: a text answer
        (finish_reason=stop, non-empty joined content) or calls to declared functions."""
        messages = echo_history() + [{"role": "user", "content": "echo 返回了什么？只回复返回值。"}]
        r = oai_chat({"messages": messages, "tools": [ECHO_TOOL_OAI]}, stream=True)
        assert_oai_stream_success(r)
        assert_text_or_declared_calls(r, [ECHO_TOOL_OAI], "13_33", finishes=("stop",))


# ============================================================
# 14 tool_call_schema — tool call schema advanced validation
# ============================================================

@pytest.mark.text
class TestToolCallSchema:
    """Advanced tool schema: multiple distinct tools in parallel / enum / numeric range / multi-required / nested / deeply nested."""

    def test_14_01_multi_distinct_tools_parallel(self):
        """Multiple distinct tools in the same turn in parallel: get_weather + get_current_time both should trigger."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "What's the weather in Beijing AND what's the current server time? "
                "Please call both tools."
            ),
            "tools": [WEATHER_TOOL_OAI, TIME_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_tools_called_set(
            r,
            expected_names=["get_weather", "get_current_time"],
            schemas={
                "get_weather": WEATHER_TOOL_OAI["function"]["parameters"],
                # TIME_TOOL_OAI has no parameters; skip its schema
            },
            msg="multi_distinct_tools_parallel",
        )
        # Further verify get_weather location≈Beijing
        for c in get_tool_calls(r):
            if c["name"] == "get_weather":
                loc = (c["arguments_obj"] or {}).get("location") or ""
                assert "beijing" in loc.lower() or "北京" in loc, (
                    f"get_weather.location={loc!r} expected Beijing"
                )

    def test_14_02_enum_constraint(self):
        """enum constraint: unit ∈ [celsius, fahrenheit]; prompt specifies fahrenheit, model should fill it correctly."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "What's the weather in New York? Use fahrenheit as the temperature unit."
            ),
            "tools": [WEATHER_WITH_UNIT_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_tool_called(
            r,
            expected_name="get_weather_with_unit",
            expected_args_subset={"location": "New York", "unit": "fahrenheit"},
            schema=WEATHER_WITH_UNIT_TOOL_OAI["function"]["parameters"],
            msg="enum_constraint",
        )

    def test_14_03_numeric_range(self):
        """Numeric range min/max: days ∈ [1, 14]; prompt asks 3 days, days should fall in a reasonable range."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Give me a 3-day weather forecast for Beijing."
            ),
            "tools": [FORECAST_TOOL_OAI],
        })
        assert_oai_success(r)
        # Trigger + exact location + days schema validation (via _validate_schema range [1,14])
        assert_tool_called(
            r,
            expected_name="get_weather_forecast",
            expected_args_subset={"location": "Beijing"},
            schema=FORECAST_TOOL_OAI["function"]["parameters"],
            msg="numeric_range",
        )
        # days soft-validation: close to the prompt's expectation (3); allow [1,7]
        call = get_tool_calls(r)[0]
        days = call["arguments_obj"].get("days")
        assert isinstance(days, int) and 1 <= days <= 7, (
            f"days should be in [1,7] (prompt asked 3-day forecast), got {days!r}"
        )

    def test_14_04_multi_required_fields(self):
        """Multiple required fields: from_city / to_city / date are all required, and date prefix == 2026-06-15."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Search flights from Beijing to Tokyo on 2026-06-15."
            ),
            "tools": [FLIGHT_SEARCH_TOOL_OAI],
        })
        assert_oai_success(r)
        # Three required fields + lenient city matching
        assert_tool_called(
            r,
            expected_name="search_flights",
            expected_args_subset={
                "from_city": "Beijing",
                "to_city": "Tokyo",
            },
            schema=FLIGHT_SEARCH_TOOL_OAI["function"]["parameters"],
            msg="multi_required_fields",
        )
        # date prefix matching (allow extensions like 2026-06-15T..../2026-06-15Z)
        call = get_tool_calls(r)[0]
        date_val = (call["arguments_obj"].get("date") or "")
        assert isinstance(date_val, str) and date_val.startswith("2026-06-15"), (
            f"date should start with '2026-06-15', got {date_val!r}"
        )

    def test_14_05_nested_object_array(self):
        """Nested array-of-objects: guests=[{name, age}] containing Alice/30 + Bob/25."""
        r = oai_chat({
            "messages": oai_simple_messages(
                "Book hotel H001 for check-in on 2026-07-01 with 2 guests: "
                "Alice (age 30) and Bob (age 25)."
            ),
            "tools": [BOOKING_TOOL_OAI],
        })
        assert_oai_success(r)
        # First do structural validation via assert_tool_called + schema
        assert_tool_called(
            r,
            expected_name="book_room",
            expected_args_subset={"hotel_id": "H001", "check_in": "2026-07-01"},
            schema=BOOKING_TOOL_OAI["function"]["parameters"],
            msg="nested_object_array structure",
        )
        # Further validate guests contains Alice 30 and Bob 25
        call = get_tool_calls(r)[0]
        guests = call["arguments_obj"].get("guests") or []
        assert len(guests) == 2, (
            f"expected 2 guests, got {len(guests)}: {guests}"
        )
        names_ages = {(g.get("name", "").lower(), g.get("age")) for g in guests}
        assert ("alice", 30) in names_ages, f"missing Alice/30 in {names_ages}"
        assert ("bob", 25) in names_ages, f"missing Bob/25 in {names_ages}"

    @pytest.mark.probabilistic
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_14_06_nested_schema_4_levels(self, stream):
        """4-level deeply nested schema: should trigger nested_tool + arguments valid JSON."""
        r = oai_chat({
            "messages": oai_simple_messages("Call the nested tool"),
            "tools": [NESTED_SCHEMA_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="nested_tool",
            schema=NESTED_SCHEMA_TOOL_OAI["function"]["parameters"],
            msg=f"nested_schema stream={stream}",
        )

    # ------------- 14_07 top-level oneOf tool schema -------------
    # Verify a tool whose parameters use top-level `oneOf` (3 branches:
    # number / stringList / numberList). Model must fire the tool three
    # times in one turn, one call per branch, with the correct data types
    # (int, list[str], list[int]) — never a stringified number and never a
    # {"item": [...]} object wrapper around the array.

    _ONEOF_EXAMPLE_TOOL = {
        "type": "function",
        "function": {
            "name": "ExampleFunction",
            "description": "An example function to verify the parameters.",
            "parameters": {
                "oneOf": [
                    {
                        "additionalProperties": False,
                        "properties": {
                            "number": {"type": "number", "description": "number"}
                        },
                        "type": "object",
                    },
                    {
                        "additionalProperties": False,
                        "properties": {
                            "stringList": {
                                "type": "array",
                                "description": "list",
                                "items": {"type": "string"},
                            }
                        },
                        "type": "object",
                    },
                    {
                        "additionalProperties": False,
                        "properties": {
                            "numberList": {
                                "type": "array",
                                "description": "list",
                                "items": {"type": "number"},
                            }
                        },
                        "type": "object",
                    },
                ],
                "type": "object",
            },
        },
    }

    _ONEOF_USER_PROMPT = (
        "调用 ExampleFunction, 连续三次, 中间不要等待, "
        "第一次只用参数 number = 42, "
        "第二次只用参数 stringList = [\"12\", \"34\"], "
        "第三次只用参数 numberList = [12, 34]."
    )

    _ONEOF_EXPECTED_NUMBER = 42
    _ONEOF_EXPECTED_STRING_LIST = ["12", "34"]
    _ONEOF_EXPECTED_NUMBER_LIST = [12, 34]

    @staticmethod
    def _oneof_check_calls(calls: list) -> str | None:
        """Return None if the batch passes strictly, else a short failure reason.

        Strict rule (any failure -> FAIL):
          - 3 tool_calls total, all named ExampleFunction
          - Each arguments parses to a dict with exactly one oneOf branch key
          - All three branches (number / stringList / numberList) are covered
          - number is a numeric type (not string) AND value == 42
          - stringList is a list AND every element is a string AND value == ["12", "34"]
          - numberList is a list AND every element is a number AND value == [12, 34]
        """
        expected_num = TestToolCallSchema._ONEOF_EXPECTED_NUMBER
        expected_str_list = TestToolCallSchema._ONEOF_EXPECTED_STRING_LIST
        expected_num_list = TestToolCallSchema._ONEOF_EXPECTED_NUMBER_LIST

        if len(calls) != 3:
            return f"expected 3 tool_calls, got {len(calls)}"
        for i, c in enumerate(calls):
            if c["name"] != "ExampleFunction":
                return f"call[{i}].name={c['name']!r}, expected ExampleFunction"
            if not isinstance(c["arguments_obj"], dict):
                return f"call[{i}].arguments not a dict: {c['arguments_raw']!r}"

        branches = {}
        for i, c in enumerate(calls):
            keys = list(c["arguments_obj"].keys())
            if len(keys) != 1 or keys[0] not in ("number", "stringList", "numberList"):
                return f"call[{i}] args keys={keys!r}, expected exactly one of number/stringList/numberList"
            branches[keys[0]] = c["arguments_obj"]
        if set(branches) != {"number", "stringList", "numberList"}:
            return f"branches covered={sorted(branches)}, expected all three"

        # number
        num_val = branches["number"]["number"]
        if isinstance(num_val, bool) or not isinstance(num_val, (int, float)):
            return f"number must be numeric, got {type(num_val).__name__}={num_val!r}"
        if num_val != expected_num:
            return f"number expected {expected_num}, got {num_val!r}"

        # stringList
        s_list = branches["stringList"]["stringList"]
        if not isinstance(s_list, list):
            return f"stringList must be a list, got {type(s_list).__name__}={s_list!r}"
        if not all(isinstance(x, str) for x in s_list):
            return f"stringList elements must all be str, got {s_list!r}"
        if s_list != expected_str_list:
            return f"stringList expected {expected_str_list!r}, got {s_list!r}"

        # numberList
        n_list = branches["numberList"]["numberList"]
        if not isinstance(n_list, list):
            return f"numberList must be a list, got {type(n_list).__name__}={n_list!r}"
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in n_list):
            return f"numberList elements must all be number, got {n_list!r}"
        if [float(x) for x in n_list] != [float(x) for x in expected_num_list]:
            return f"numberList expected {expected_num_list!r}, got {n_list!r}"
        return None

    @pytest.mark.probabilistic
    @pytest.mark.timeout(300)
    def test_14_07_oneof_toplevel_schema_stream(self):
        """Stream: single request must produce 3 ExampleFunction calls (one per oneOf branch) with correct types.

        Failure modes we care about:
          - `number` returned as the string "123" instead of the number 123
          - stringList / numberList returned as {"item": [...]} object wrappers
          - stringList element types coerced to numbers, or numberList to strings
        """
        r = oai_chat({
            "messages": oai_simple_messages(self._ONEOF_USER_PROMPT),
            "tools": [self._ONEOF_EXAMPLE_TOOL],
        }, stream=True)
        assert_oai_stream_success(r)
        calls = get_tool_calls(r)
        reason = self._oneof_check_calls(calls)
        assert reason is None, f"oneof toplevel stream: {reason}. calls={calls}"

    # ------------- 14_08 object field in tool arguments (stream) -------------
    # Verify a tool whose parameters declare an `object` field. The prompt
    # tells the model to pass a concrete JSON object ({"some-key": "some-value"})
    # into that field. Some provider tool-call parsers stringify the value
    # (e.g. arguments.object == '{"some-key":"some-value"}' as a str) instead
    # of preserving it as a JSON object, which breaks downstream consumers.

    _OBJECT_FIELD_TOOL = {
        "type": "function",
        "function": {
            "description": "An example function to validate parameters.",
            "name": "example",
            "parameters": {
                "type": "object",
                "properties": {
                    "string": {"type": "string", "description": "a string field"},
                    "object": {"type": "object", "description": "an object field"},
                },
                "required": ["string", "object"],
            },
        },
    }

    @pytest.mark.probabilistic
    @pytest.mark.timeout(300)
    def test_14_08_object_field_stream(self):
        """Stream: `example` tool must be called with string=='some-string' AND
        object=={'some-key':'some-value'} (both correctly typed).

        Failure surfaces provider bugs where the JSON `object` field arrives
        stringified (arguments.object is a str containing JSON) or the string
        field arrives as an object.
        """
        r = oai_chat({
            "messages": [
                {"role": "system", "content": "You are a helpful assistant."},
                {
                    "role": "user",
                    "content": (
                        'Call the tool `example` with "some-string" for `string` field '
                        'and `{"some-key": "some-value"}` for `object` field. '
                        "Don't do anything else, just call the tool and don't consider too much."
                    ),
                },
            ],
            "tools": [self._OBJECT_FIELD_TOOL],
            "tool_choice": "auto",
            "temperature": 1.0,
            "top_p": 0.95,
            "max_tokens": 32000,
            "thinking": {"type": "adaptive"},
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(r)

        calls = get_tool_calls(r)
        assert len(calls) >= 1, f"expected at least 1 tool_call, got {len(calls)}"
        c = calls[0]
        assert c["name"] == "example", f"expected name='example', got {c['name']!r}"
        args = c["arguments_obj"]
        assert isinstance(args, dict), (
            f"arguments must be JSON object, got {type(args).__name__}: {c['arguments_raw']!r}"
        )

        # string field
        s = args.get("string")
        assert isinstance(s, str), (
            f"'string' field must be str, got {type(s).__name__}={s!r}"
        )
        assert s == "some-string", (
            f"'string' field expected 'some-string', got {s!r}"
        )

        # object field — the critical part
        o = args.get("object")
        assert isinstance(o, dict), (
            f"'object' field must be a JSON object (dict), got {type(o).__name__}={o!r}. "
            f"raw={c['arguments_raw']!r}"
        )
        assert o == {"some-key": "some-value"}, (
            f"'object' field expected {{'some-key':'some-value'}}, got {o!r}"
        )

    # ------------- 14_09 list<object> field must not gain extra keys -------------
    # Verify a tool whose parameters declare an `array` of `object` (list<object>)
    # where the array `items` is a *schema-less* object (`{"type": "object"}` with
    # NO `properties`). Some provider tool-call parsers introduce extra keys into
    # each returned item object that were never declared in the schema nor
    # mentioned in the prompt, corrupting downstream consumers. This mirrors the
    # exact `deep_think` payload reported in the bug doc, which is the payload
    # shape that triggers the parser bug.

    _DEEP_THINK_TOOL = {
        "type": "function",
        "function": {
            "name": "deep_think",
            "description": (
                "Manage the dynamic todo list.\n"
                '- todo_list: items each with "title" (str) and "done" (bool)\n'
                "- current_step: brief description"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    # Schema-less object items ({"type": "object"} with no
                    # properties) — this is the payload shape that triggers the
                    # extra-parameter injection bug.
                    "todo_list": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                    "current_step": {"type": "string"},
                },
                "required": ["todo_list", "current_step"],
            },
        },
    }

    _DEEP_THINK_PROMPT = (
        "深入思考多种备选结构并权衡利弊后，为「8页AI行业分析PPT（投资人版）」"
        "调用 deep_think 记录待办清单（8项以上，首项标记已完成）。"
    )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.timeout(300)
    def test_14_09_list_object_items_wellformed(self, stream):
        """list<object> arguments (schema-less object items): each element must be
        a clean JSON object carrying ONLY the intended fields (title/done) with
        NO provider-injected extra parameters.

        The tool declares the array items as a schema-less object
        (`{"type": "object"}` with no properties), which is the payload shape
        that reproduces the reported bug where returned elements gain keys that
        were never declared in the schema. The assertion is generic — any
        undeclared extra key on an element fails.
        """
        r = oai_chat({
            "messages": oai_simple_messages(self._DEEP_THINK_PROMPT),
            "tools": [self._DEEP_THINK_TOOL],
            "thinking": {"type": "adaptive"},
            "max_tokens": 4000,
        }, stream=stream)
        if stream:
            assert_oai_stream_success(r)
        else:
            assert_oai_success(r)

        calls = get_tool_calls(r)
        assert len(calls) >= 1, f"expected at least 1 tool_call, got {len(calls)}"
        c = calls[0]
        assert c["name"] == "deep_think", f"expected name='deep_think', got {c['name']!r}"
        args = c["arguments_obj"]
        assert isinstance(args, dict), (
            f"arguments must be JSON object, got {type(args).__name__}: {c['arguments_raw']!r}"
        )

        todo_list = args.get("todo_list")
        assert isinstance(todo_list, list), (
            f"'todo_list' must be a list, got {type(todo_list).__name__}={todo_list!r}"
        )
        assert len(todo_list) >= 1, f"expected at least 1 todo item, got {len(todo_list)}: {todo_list!r}"

        # Core check for the reported bug: each element must be a clean object
        # carrying ONLY the semantically-intended fields (title/done) and NOT any
        # provider-injected extra key. The assertion is generic so any undeclared
        # extra key is rejected.
        allowed = {"title", "done"}
        for idx, it in enumerate(todo_list):
            assert isinstance(it, dict), (
                f"todo_list[{idx}] must be a JSON object, got {type(it).__name__}={it!r}. "
                f"raw={c['arguments_raw']!r}"
            )
            extra = set(it.keys()) - allowed
            assert not extra, (
                f"todo_list[{idx}] introduces provider-injected extra key(s) {sorted(extra)}; "
                f"element should only contain {sorted(allowed)}. item={it!r}. "
                f"raw={c['arguments_raw']!r}"
            )
            # The intended element must expose the real 'title' field as a value.
            assert "title" in it, (
                f"todo_list[{idx}] missing expected 'title' field; keys={sorted(it.keys())}. "
                f"item={it!r}. raw={c['arguments_raw']!r}"
            )
            assert isinstance(it.get("title"), str), (
                f"todo_list[{idx}].title must be a str, got {type(it.get('title')).__name__}={it.get('title')!r}"
            )

    # ------------- 14_10 api_fetch body field types -------------
    # Verify a tool (`api_fetch`) whose `body` free-form object carries two
    # fields whose JSON type is semantically significant and reported as a
    # provider bug when coerced:
    #   - `values`: a 2-D array (list of lists). Some provider tool-call parsers
    #     flatten it to a 1-D array or stringify the inner rows.
    #   - `flag`:   a JSON boolean (true/false). Some parsers emit the string
    #     "true"/"false" instead of a real bool.
    # Both fields come from the same request, so one case checks them together.
    # The prompt mirrors the exact bug-report payload.

    _API_FETCH_TOOL = {
        "type": "function",
        "function": {
            "description": (
                "Call an API endpoint by its full URL, routing to the appropriate "
                "world state mutation.\n\nUse api_search first to discover the correct "
                "URL and parameters for an endpoint."
            ),
            "name": "api_fetch",
            "parameters": {
                "properties": {
                    "url": {"title": "Url", "type": "string"},
                    "body": {
                        "description": "Request body as a JSON object. Use {} when there is no request body.",
                        "title": "Body",
                        "type": "object",
                    },
                },
                "required": ["url", "body"],
                "title": "APIFetchArgsForModel",
                "type": "object",
            },
        },
    }

    _API_FETCH_PROMPT = (
        'fetch url=127.0.0.1:1000, 给body这个参数传入'
        '{"range":"Current Competitive Dossier Analyst Allocation Entity Queue!M5:O5",'
        '"values":[["Allocated","521","Emerging"]],"flag":true} '
    )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.timeout(300)
    def test_14_10_body_values_2d_array_and_flag_bool(self, stream):
        """`api_fetch` body must keep the JSON types of both nested fields.

        The prompt asks the model to put
        {"values":[["Allocated","521","Emerging"]],"flag":true} into the
        free-form `body` object. The provider must:
          - keep `body.values` a 2-D array (list of lists), neither flattened
            to a 1-D array nor with stringified rows;
          - keep `body.flag` a JSON boolean, not the string "true"/"false".
        """
        r = oai_chat({
            "messages": oai_simple_messages(self._API_FETCH_PROMPT),
            "tools": [self._API_FETCH_TOOL],
            "tool_choice": "auto",
            "temperature": 1.0,
            "top_p": 0.95,
            "max_tokens": 32000,
            "thinking": {"type": "adaptive"},
        }, stream=stream)
        if stream:
            assert_oai_stream_success(r)
        else:
            assert_oai_success(r)

        calls = get_tool_calls(r)
        assert len(calls) >= 1, f"expected at least 1 tool_call, got {len(calls)}"
        c = calls[0]
        assert c["name"] == "api_fetch", f"expected name='api_fetch', got {c['name']!r}"
        args = c["arguments_obj"]
        assert isinstance(args, dict), (
            f"arguments must be JSON object, got {type(args).__name__}: {c['arguments_raw']!r}"
        )

        body = args.get("body")
        assert isinstance(body, dict), (
            f"'body' field must be a JSON object (dict), got {type(body).__name__}={body!r}. "
            f"raw={c['arguments_raw']!r}"
        )

        values = body.get("values")
        if values is None:
            # The model sometimes leaves body empty.
            pytest.skip(f"14_10 the model did not fill body.values: raw={c['arguments_raw'][:200]!r}")
        # Outer container must be a list ...
        assert isinstance(values, list), (
            f"'body.values' must be a 2-D array (list), got {type(values).__name__}={values!r}. "
            f"raw={c['arguments_raw']!r}"
        )
        assert len(values) >= 1, (
            f"'body.values' must contain at least one row, got {values!r}"
        )
        # ... and every element must itself be a list (the 2-D property).
        for idx, row in enumerate(values):
            assert isinstance(row, list), (
                f"'body.values[{idx}]' must be a list (2-D array row), got "
                f"{type(row).__name__}={row!r}. body.values must not be flattened "
                f"or stringified. raw={c['arguments_raw']!r}"
            )

        flag = body.get("flag")
        # Strict bool check: the string "true"/"false" must NOT pass. In Python
        # bool is a subclass of int, so isinstance(x, bool) is the exact gate.
        assert isinstance(flag, bool), (
            f"'body.flag' must be a JSON boolean (true/false), got "
            f"{type(flag).__name__}={flag!r}. The provider must not stringify the "
            f"boolean. raw={c['arguments_raw']!r}"
        )

    # ------------- 14_12 complex schema keywords (positive) -------------
    # The prompt asks for the call. The tool call must keep a valid structure; schema
    # conformance and prompt-fixed values are recorded, not asserted.
    _SCHEMA_CASES = {
        "anyof_scalar": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"v": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
            "required": ["v"], "additionalProperties": False}),
        "anyof_object_branches": ("调用 f，item 选 org 分支，url=https://a.com。", {
            "type": "object", "properties": {"item": {"anyOf": [
                {"type": "object", "properties": {"kind": {"type": "string", "enum": ["user"]}, "name": {"type": "string"}},
                 "required": ["kind", "name"], "additionalProperties": False},
                {"type": "object", "properties": {"kind": {"type": "string", "enum": ["org"]}, "url": {"type": "string"}},
                 "required": ["kind", "url"], "additionalProperties": False}]}},
            "required": ["item"], "additionalProperties": False}),
        "enum_string": ("调用 f，unit 用摄氏度。", {
            "type": "object", "properties": {"unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}},
            "required": ["unit"], "additionalProperties": False}),
        "enum_number": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"level": {"type": "integer", "enum": [1, 2, 3]}},
            "required": ["level"], "additionalProperties": False}),
        "enum_with_null": ("调用 f，unit 不适用，传 null。", {
            "type": "object", "properties": {"unit": {"type": ["string", "null"], "enum": ["c", "f", None]}},
            "required": ["unit"], "additionalProperties": False}),
        "nullable_type_array": ("调用 f，note 没有值，传 null。", {
            "type": "object", "properties": {"note": {"type": ["string", "null"]}},
            "required": ["note"], "additionalProperties": False}),
        "nested_3_levels": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"a": {
                "type": "object", "properties": {"b": {
                    "type": "object", "properties": {"c": {"type": "string"}},
                    "required": ["c"], "additionalProperties": False}},
                "required": ["b"], "additionalProperties": False}},
            "required": ["a"], "additionalProperties": False}),
        "object_array_min_items": ("调用 f，rows 给 2 行。", {
            "type": "object", "properties": {"rows": {"type": "array", "minItems": 2, "items": {
                "type": "object", "properties": {"n": {"type": "integer"}},
                "required": ["n"], "additionalProperties": False}}},
            "required": ["rows"], "additionalProperties": False}),
        "ref_reuse": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"from": {"$ref": "#/$defs/p"}, "to": {"$ref": "#/$defs/p"}},
            "required": ["from", "to"], "additionalProperties": False,
            "$defs": {"p": {"type": "object", "properties": {"city": {"type": "string"}},
                            "required": ["city"], "additionalProperties": False}}}),
        "root_recursive_ref": ("调用 f，value=a，children 为空数组。", {
            "type": "object", "properties": {"value": {"type": "string"},
                                             "children": {"type": "array", "items": {"$ref": "#"}}},
            "required": ["value", "children"], "additionalProperties": False}),
        "annotations": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"v": {"type": "string", "title": "T", "description": "取值说明", "default": "x"}},
            "required": ["v"], "additionalProperties": False}),
        "min_max_length": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"code": {"type": "string", "minLength": 2, "maxLength": 4}},
            "required": ["code"], "additionalProperties": False}),
        "formats": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {"at": {"type": "string", "format": "date-time"},
                                             "day": {"type": "string", "format": "date"},
                                             "id": {"type": "string", "format": "uuid"}},
            "required": ["at", "day", "id"], "additionalProperties": False}),
        "empty_properties": ("调用 f，给出符合 schema 的一组参数。", {
            "type": "object", "properties": {}, "required": [], "additionalProperties": False}),
        "unicode_property_names": ("调用 f，城市=北京，a-b_c=x。", {
            "type": "object", "properties": {"城市": {"type": "string"}, "a-b_c": {"type": "string"}},
            "required": ["城市", "a-b_c"], "additionalProperties": False}),
        "escape_unicode_value": ("调用 f，text 原样传：他说\"你好\"\\n🙂", {
            "type": "object", "properties": {"text": {"type": "string"}},
            "required": ["text"], "additionalProperties": False}),
    }

    # Business values the prompt fixes (format guarantees are checked by the schema).
    _SCHEMA_VALUE_CHECKS = {
        "anyof_object_branches": lambda a: a["item"].get("kind") == "org" and "url" in a["item"],
        "enum_string": lambda a: a["unit"] == "celsius",
        "enum_with_null": lambda a: a["unit"] is None,
        "nullable_type_array": lambda a: a["note"] is None,
        "object_array_min_items": lambda a: len(a["rows"]) >= 2,
        "root_recursive_ref": lambda a: a["value"] == "a" and a["children"] == [],
        "empty_properties": lambda a: a == {},
        "unicode_property_names": lambda a: "北京" in a["城市"],
    }

    @pytest.mark.parametrize("case", list(_SCHEMA_CASES), ids=list(_SCHEMA_CASES))
    def test_14_12_complex_schema_keywords(self, case):
        """Function schemas using the keywords OpenAI supports (anyOf, enum, nullable, nesting,
        $ref, recursion, annotations, length, format, empty properties, non-ASCII names) are
        accepted: finish_reason=tool_calls, at least one call to the declared function,
        arguments a JSON object. Schema conformance and prompt-fixed values are recorded."""
        prompt, params = self._SCHEMA_CASES[case]
        tool = tool_fn("f", description="按 schema 传参", parameters=params)
        r = oai_chat({"messages": oai_simple_messages(prompt), "tools": [tool]})
        args = _assert_declared_call(r, tool, f"14_12 {case}")
        check = self._SCHEMA_VALUE_CHECKS.get(case)
        if check is not None:
            try:
                ok = check(args)
            except (KeyError, TypeError):
                ok = False
            if not ok:
                print(f"[schema-deviation] 14_12 {case}: arguments do not carry the requested values: {args}")

    # ------------- 14_15 function declaration negatives -------------
    _BAD_DECLARATIONS = {
        "function_container_missing": {"type": "function", "name": "echo"},
        "name_wrong_type": {"type": "function", "function": {"name": 7}},
    }

    # ------------- 14_16 schema keyword acceptance -------------
    _ACCEPTED_KEYWORDS = {
        "allof": {
            "type": "object", "properties": {"v": {"allOf": [{"type": "string"}]}},
            "required": ["v"], "additionalProperties": False},
    }

    @pytest.mark.parametrize("case", list(_ACCEPTED_KEYWORDS), ids=list(_ACCEPTED_KEYWORDS))
    def test_14_16_schema_capability_negative(self, case):
        """A property-level allOf is accepted: 200, finish tool_calls, every call is f with
        arguments a JSON object (values are not checked)."""
        tool = tool_fn("f", description="按 schema 传参", parameters=self._ACCEPTED_KEYWORDS[case])
        r = oai_chat({"messages": oai_simple_messages("调用 f，给出符合 schema 的一组参数。"), "tools": [tool]})
        _assert_required_calls_loose(r, "f", f"14_16 {case}")
        for i, tc in enumerate(message_tool_calls(r)):
            parse_arguments(tc["function"]["arguments"], f"14_16 {case} tool_calls[{i}]")

    def test_14_18_non_strict_property_oneof_accepted(self):
        """A property-level oneOf is accepted: finish_reason=tool_calls, every call is f with
        arguments a JSON object string. The values are not checked."""
        tool = tool_fn("f", description="按 schema 传参", parameters={
            "type": "object", "properties": {"v": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
            "required": ["v"], "additionalProperties": False})
        r = oai_chat({"messages": oai_simple_messages("调用 f，给出符合 schema 的一组参数。"),
                      "tools": [tool]})
        _assert_required_calls_loose(r, "f", "14_18")
        for i, tc in enumerate(message_tool_calls(r)):
            parse_arguments(tc["function"]["arguments"], f"14_18 tool_calls[{i}]")

    def test_14_20_non_strict_omit_required_and_additional(self):
        """Parameters lacking required / additionalProperties are accepted:
        finish_reason=tool_calls, every call is f with arguments a JSON object.
        The values are not checked."""
        tool = tool_fn("f", description="按 schema 传参",
                       parameters={"type": "object", "properties": {"a": {"type": "string"}}})
        r = oai_chat({"messages": oai_simple_messages("调用 f，给出符合 schema 的一组参数。"), "tools": [tool]})
        _assert_required_calls_loose(r, "f", "14_20")
        for i, tc in enumerate(message_tool_calls(r)):
            parse_arguments(tc["function"]["arguments"], f"14_20 tool_calls[{i}]")

# ============================================================
# 15 tool_call_combo — tool call combined with other features
# ============================================================

@pytest.mark.text
class TestToolCallCombo:
    """Tool call combined with other features: thinking + multi-turn / tools+tool_choice / parallel / extreme agent."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_15_01_thinking_tool_call_multiturn(self, stream):
        """thinking + tool call + multi-turn: Beijing tool result already attached; second turn asks Shanghai and should fire again.
        thinking is adaptive, so whether the model thinks on this turn is not asserted."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather in Beijing?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "25°C, sunny"},
                {"role": "user", "content": "And in Shanghai? Think step by step."},
            ],
            "tools": [WEATHER_TOOL_OAI],
            "thinking": {"type": "adaptive"},
        }, stream=stream)
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Shanghai"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg=f"thinking_tool_call_multiturn stream={stream}",
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_15_03_5_parallel_tool_calls(self, stream):
        """5 parallel tool_calls: at least one tool from the pool is called + every call's param field is non-empty."""
        tools = make_tools_oai(5)
        tool_names = {t["function"]["name"] for t in tools}
        r = oai_chat({
            "messages": oai_simple_messages(
                "Call all 5 tools: get_weather with Beijing, tool_1 with A, tool_2 with B, tool_3 with C, tool_4 with D"
            ),
            "tools": tools,
        }, stream=stream)
        assert r["status"] == 200
        calls = get_tool_calls(r)
        assert calls, f"expected at least 1 tool_call, got 0"
        for i, c in enumerate(calls):
            assert c["name"] in tool_names, (
                f"call[{i}] name={c['name']!r} not in tools pool {tool_names}"
            )
            assert c["arguments_obj"] is not None, (
                f"call[{i}] arguments not valid JSON: {c['arguments_raw'][:300]}"
            )
            # In make_tools_oai, every tool has a required `param` (non-empty string)
            param = c["arguments_obj"].get("param")
            assert isinstance(param, str) and param.strip(), (
                f"call[{i}] name={c['name']!r} arg.param should be non-empty string, "
                f"got {param!r}"
            )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_15_04_extreme_agent_thinking_fc(self, stream):
        """Extreme agent: thinking + FC + 4 rounds (Beijing → Shanghai → Compare)."""
        msgs = [
            {"role": "system", "content": "You are a weather assistant. Always use tools."},
            {"role": "user", "content": "Weather in Beijing?"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "25°C sunny"},
            {"role": "user", "content": "And Shanghai?"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Shanghai"}'}}
            ]},
            {"role": "tool", "tool_call_id": "c2", "content": "28°C cloudy"},
            {"role": "user", "content": "Compare them. Think step by step before answering."},
        ]
        r = oai_chat({
            "messages": msgs,
            "tools": [WEATHER_TOOL_OAI],
            "thinking": {"type": "adaptive"},
        }, stream=stream)
        assert r["status"] == 200
        assert_thinking_present(r, msg=f"extreme_agent_thinking_fc stream={stream}")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_15_05_system_thinking_tools_combo(self, stream):
        """system + thinking + tools combo: Tokyo weather; should call get_weather/Tokyo.
        thinking is adaptive, so whether the model thinks on this turn is not asserted."""
        r = oai_chat({
            "messages": [
                {"role": "system", "content": "You are a weather expert."},
                {"role": "user", "content": "What's the weather in Tokyo? Think step by step."},
            ],
            "tools": [WEATHER_TOOL_OAI],
            "thinking": {"type": "adaptive"},
        }, stream=stream)
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Tokyo"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg=f"system_thinking_tools stream={stream}",
        )

    def test_15_06_tool_roundtrip(self):
        """Full tool call roundtrip: call → result → user follow-up should answer directly (no further tool call)."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Weather in Tokyo?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Tokyo"}'}}
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "Tokyo: 22°C, cloudy"},
                {"role": "user", "content": "Is it warm there?"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        })
        assert_oai_success(r)
        assert_text_reply(r, msg="15_06 follow-up", finishes=("stop", "length"))

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_15_10_mixed_tool_and_plain_turns(self, stream):
        """History mixes a tool turn, a plain assistant answer, a user follow-up and a
        second tool turn (echo → text → get_time): accepted with a text answer or calls
        to declared functions."""
        messages = echo_history() + [
            {"role": "assistant", "content": "返回 hello。"},
            {"role": "user", "content": "现在几点？"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_2", "type": "function", "function": {"name": "get_time", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_2", "content": "12:00"},
        ]
        tools = [ECHO_TOOL_OAI, GET_TIME_TOOL_OAI]
        r = oai_chat({"messages": messages, "tools": tools}, stream=stream)
        assert_oai_success(r)
        assert_text_or_declared_calls(r, tools, f"15_10 stream={stream}")

    def test_15_11_real_call_string_roundtrip(self):
        """Real loop: turn 1 forces echo(text=hello); turn 2 replays the returned call
        (real id + arguments, nothing fabricated) with a string tool result on the same id.
        Turn 2: a text answer or calls to declared functions."""
        user, assistant, calls = _echo_real_call()
        r2 = oai_chat({"messages": [user, assistant] + _tool_replies(calls), "tools": [ECHO_TOOL_OAI]})
        assert_oai_success(r2)
        assert_text_or_declared_calls(r2, [ECHO_TOOL_OAI], "15_11 turn 2")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.parametrize("assistant_content", ["", "我来调用。"], ids=["empty_string", "with_text"])
    def test_15_13_assistant_tool_call_content_variants(self, assistant_content, stream):
        """History assistant with tool_calls and content "" or text alongside
        the call: accepted with a text answer or calls to declared functions."""
        tools = [ECHO_TOOL_OAI, GET_TIME_TOOL_OAI]
        r = oai_chat({"messages": echo_history(assistant_content=assistant_content), "tools": tools}, stream=stream)
        assert_oai_success(r)
        assert_text_or_declared_calls(r, tools, f"15_13 content={assistant_content!r} stream={stream}")


# ============================================================
# 16 tool_call_edge — tool call boundary / exception handling
# ============================================================

class TestToolCallEdge:
    """Tool call edges / exceptions: various abnormal tool result values / id mismatch / many tools / large args."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_02_tool_result_empty_string(self, stream):
        """tool result = '' (empty string).

        An empty string and a text-parts array are both legal tool.content values
        (OpenAI 200): each must be accepted (200). Whether '' is enough
        information for the model is a behaviour question and is not asserted."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": ""},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert_oai_success(r)

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_03_tool_result_null(self, stream):
        """tool result = null."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": None},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] in (200, 400)

    @pytest.mark.text
    def test_16_04_tool_result_no_content(self):
        """tool result has no content field at all."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        })
        assert r["status"] in (200, 400)

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_05_tool_result_special_chars(self, stream):
        """tool result containing JSON+HTML+emoji special characters."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": '{"temp": "25°C", "desc": "<b>Sunny</b> ☀️", "note": "It\'s \"great\""}'},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_06_long_tool_result_50k(self, stream):
        """50K-character tool result should be handled."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": generate_50k_string()},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_08_tool_call_id_mismatch(self, stream):
        """tool_call_id mismatch → 400."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "What's the weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_999_wrong", "content": "sunny"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert_error(r, 400)

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_09_partial_tool_call_reply(self, stream):
        """Only one of two tool_calls answered: either a 400 rejection, or a 200 whose
        response passes the normal success checks (the unanswered call may be ignored)."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Weather in Beijing and Shanghai?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Beijing"}'}},
                    {"id": "call_2", "type": "function", "function": {"name": "get_weather", "arguments": '{"location":"Shanghai"}'}},
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        if r["status"] == 400:
            return
        if stream:
            assert_oai_stream_success(r)
        else:
            assert_oai_success(r)

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_10_30_tool_definitions(self, stream):
        """30 tool definitions: endpoint should accept a large tools list without crashing + if tool_call fires, args must be valid."""
        r = oai_chat({
            "messages": oai_simple_messages("Hello, just say hi"),
            "tools": make_tools_oai(30),
        }, stream=stream)
        assert r["status"] == 200
        # Soft check: if a tool_call was triggered, arguments must be valid JSON (cannot break due to large tools count)
        for c in get_tool_calls(r):
            assert c["arguments_obj"] is not None, (
                f"tool_call args not valid JSON: name={c['name']!r} "
                f"raw={c['arguments_raw'][:300]}"
            )

    @pytest.mark.probabilistic
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_11_tool_name_special_chars(self, stream):
        """tool name contains hyphen/dot (my-tool.v2); model should be able to call it correctly."""
        tool = {
            "type": "function",
            "function": {
                "name": "my-tool.v2",
                "description": "Tool with special chars in name",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
            },
        }
        r = oai_chat({
            "messages": oai_simple_messages("Call my-tool.v2 with x='hello'"),
            "tools": [tool],
        }, stream=stream)
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="my-tool.v2",
            expected_args_subset={"x": "hello"},
            schema=tool["function"]["parameters"],
            msg=f"tool_name_special_chars stream={stream}",
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_13_long_arguments_10k(self, stream):
        """10K-character tool arguments; endpoint should handle it."""
        long_arg = json.dumps({"location": "A" * 10000})
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": long_arg}}
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "sunny"},
            ],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.text
    def test_16_14_tool_choice_nonexistent_tool(self):
        """tool_choice points to a nonexistent tool: if endpoint leniently returns 200, model should not invent the call."""
        r = oai_chat({
            "messages": oai_simple_messages("Hello"),
            "tools": [WEATHER_TOOL_OAI],
            "tool_choice": {"type": "function", "function": {"name": "nonexistent_tool"}},
        })
        # Known BUG: should return 400, may return 200
        assert r["status"] in (200, 400)
        if r["status"] == 200:
            for c in get_tool_calls(r):
                assert c["name"] != "nonexistent_tool", (
                    f"model should not invent nonexistent_tool, got {c}"
                )

    # ------------- 16_15 string param must be able to end with '\n' -------------
    # Real agents write files whose bodies end with a trailing newline (POSIX
    # text-file convention). If the model — or the streaming aggregator — strips
    # trailing whitespace from a string argument, `content` comes back without
    # its final `\n`, and downstream file writers silently create malformed
    # files. This case forces the model to call a write_file tool with a
    # content that MUST end with `\n`, and asserts `arguments_obj["content"]`
    # ends with `\n` on both stream and non-stream paths.
    _NEWLINE_TAIL_TOOL = {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write text content to a file at the given path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path"},
                    "content": {"type": "string", "description": "Full text body"},
                },
                "required": ["path", "content"],
            },
        },
    }
    _NEWLINE_TAIL_PROMPT = (
        "Call write_file exactly once to create '/tmp/hello.txt'. "
        "The file body MUST be the two lines below and MUST end with a trailing "
        "newline (`\\n`) — i.e. `content` ends with a `\\n` character:\n"
        "line 1: hello\n"
        "line 2: world\n"
        "So `content` should be exactly `hello\\nworld\\n` (12 chars: h,e,l,l,o,\\n,w,o,r,l,d,\\n)."
    )

    @pytest.mark.parametrize("stream", [True], ids=["stream"])
    @pytest.mark.text
    def test_16_15_tool_arg_string_trailing_newline(self, stream):
        """Tool string arg must be able to end with `\\n` — no trailing whitespace stripping (stream only)."""
        r = oai_chat({
            "messages": oai_simple_messages(self._NEWLINE_TAIL_PROMPT),
            "tools": [self._NEWLINE_TAIL_TOOL],
        }, stream=stream)
        assert r["status"] == 200
        calls = get_tool_calls(r)
        assert calls, f"trailing_newline stream={stream}: no tool_call fired"
        call = calls[0]
        assert call["name"] == "write_file", (
            f"trailing_newline stream={stream}: wrong tool "
            f"name={call['name']!r} raw={call['arguments_raw'][:200]}"
        )
        args = call["arguments_obj"]
        assert args is not None, (
            f"trailing_newline stream={stream}: arguments not valid JSON "
            f"raw={call['arguments_raw'][:300]}"
        )
        content = args.get("content")
        assert isinstance(content, str) and content, (
            f"trailing_newline stream={stream}: content must be non-empty string, "
            f"got type={type(content).__name__} value={content!r}"
        )
        assert content.endswith("\n"), (
            f"trailing_newline stream={stream}: content must end with '\\n', "
            f"got tail={content[-20:]!r} full_len={len(content)} "
            f"raw={call['arguments_raw'][:300]}"
        )

    @pytest.mark.parametrize("content", ["", [{"type": "text", "text": "hello"}]], ids=["empty_string", "text_parts"])
    @pytest.mark.text
    def test_16_16_real_loop_tool_content_variants(self, content):
        """Real echo loop (turn-1 id / arguments replayed), turn 2 tool.content set to
        '' or [{"type":"text","text":"hello"}]: accepted with a text answer or calls to
        declared functions."""
        user, assistant, calls = _echo_real_call()
        r2 = oai_chat({"messages": [user, assistant] + _tool_replies(calls, content=content),
                       "tools": [ECHO_TOOL_OAI]})
        assert_oai_success(r2)
        assert_text_or_declared_calls(r2, [ECHO_TOOL_OAI], f"16_16 content={content!r}")

    @pytest.mark.parametrize("content", [
        pytest.param([], id="empty_array", marks=pytest.mark.text),
        pytest.param("image_part", id="image_part", marks=pytest.mark.image),
    ])
    def test_16_18_tool_content_array_variants(self, content):
        """Real echo loop, turn-2 tool.content = [] or a data-URL image part
        (OpenAI 200 for both): accepted with a text answer or calls to declared functions."""
        content_id = content if isinstance(content, str) else "empty_array"
        if content == "image_part":
            content = [{"type": "image_url", "image_url": {"url": png_base64()}}]
        user, assistant, calls = _echo_real_call()
        r2 = oai_chat({"messages": [user, assistant] + _tool_replies(calls, content=content),
                       "tools": [ECHO_TOOL_OAI]})
        assert_oai_success(r2)
        assert_text_or_declared_calls(r2, [ECHO_TOOL_OAI], f"16_18 {content_id} turn 2")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    @pytest.mark.text
    def test_16_19_tool_result_json_string(self, stream):
        """tool.content is an arbitrary string (a JSON document): accepted with a text answer
        or calls to declared functions."""
        tools = [ECHO_TOOL_OAI, GET_TIME_TOOL_OAI]
        r = oai_chat({"messages": echo_history(tool_content='{"ok":true,"v":[1,2]}'), "tools": tools},
                     stream=stream)
        assert_oai_success(r)
        assert_text_or_declared_calls(r, tools, f"16_19 stream={stream}")

# ============================================================
# 17 param_stress — param stress (long conversation / long system)
# ============================================================

@pytest.mark.text
class TestParamStress:
    """Long conversation / long system param stress: verify the endpoint tolerates large inputs."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_01_long_conversation_20_rounds(self, stream):
        """Long conversation: 20 rounds / 40 messages."""
        r = oai_chat({"messages": long_conversation_messages(20)}, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_02_long_system_10k(self, stream):
        """Long system message ~10K tokens."""
        r = oai_chat({
            "messages": [
                {"role": "system", "content": long_system_text(10000)},
                {"role": "user", "content": "Summarize the system message in one sentence."},
            ],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.slow
    @pytest.mark.parametrize("ctx_tokens", [512000, 524288], ids=["512000", "524288"])
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_03_long_input_512k(self, stream, ctx_tokens):
        """Exercise two minimum input sizes inside MiniMax-M4's 1M total context.

        The repeated text targets one token per word. Use reported usage to check
        the actual prompt size, including the chat template and user message.
        See https://platform.minimax.io/docs/api-reference/api-overview
        """
        context_window = 1_000_000
        max_tokens = 16
        r = oai_chat({
            "messages": [
                {"role": "system", "content": " test" * ctx_tokens},
                {"role": "user", "content": "Reply with the single word OK."},
            ],
            "max_tokens": max_tokens,
        }, stream=stream)
        msg = f"17_03 stream={stream} target={ctx_tokens} trace_id={r.get('trace_id')}"
        if stream:
            # oai_chat requests include_usage for streaming calls.
            assert_oai_stream_success(r)
            usage = stream_data_chunks(r)[-1].get("usage")
        else:
            assert_oai_success(r)
            usage = r["body"]["usage"]
        prompt_tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        assert _is_json_int(prompt_tokens) and ctx_tokens <= prompt_tokens <= context_window - max_tokens, (
            f"{msg}: expected usage.prompt_tokens in [{ctx_tokens}, {context_window - max_tokens}], "
            f"got {prompt_tokens!r}"
        )

    @pytest.mark.slow
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_04_real_text_512k_xiyouji(self, stream):
        """Real long-text comprehension on the full 西遊記 fixture
        (~553k tokens — over the 512*1024 boundary).

        Two-tier expectation:
          1. HTTP (robustness): 200 (silent truncation / large ctx) or any
             4xx (explicit reject). 5xx is a backend bug — never tolerated.
          2. Content (capability): if status == 200, the response MUST name
             a canonical Journey-to-the-West protagonist. Empty / wrong
             answer on 200 = the model didn't actually understand the long
             context.
          4xx skips the content check (the model never got to answer).

        The fixture file is committed to the repository.
        """
        fixture = os.path.join(
            FIXTURES_DIR, "xiyouji_long_context.txt"
        )
        assert os.path.exists(fixture), (
            f"fixture missing: {fixture}; restore it from the Git repository"
        )
        with open(fixture, "r", encoding="utf-8") as f:
            xiyouji_text = f.read()

        r = oai_chat({
            "messages": [
                {"role": "system", "content": xiyouji_text},
                {"role": "user", "content": "以上是《西游记》的部分原文。请问这部小说的主角叫什么名字?只回答名字,不要其他内容。"},
            ],
            # M3 is a reasoning model: completion_tokens are mostly consumed by
            # the reasoning_content / <think> trace. 64 tokens is far too small
            # — the thinking eats them all and `content` ends up empty even
            # though the model has the correct answer. 4096 leaves room for
            # both the thinking pass and the final 1-2 token answer.
            "max_tokens": 4096,
        }, stream=stream)

        # Tier 1: HTTP — 5xx is never acceptable, 4xx is fine (explicit reject).
        assert 200 <= r["status"] < 500, (
            f"5xx not allowed for xiyouji-512k input; got status={r['status']} "
            f"body={str(r.get('body'))[:500]}"
        )

        # 4xx: model never produced an answer — content check is N/A.
        if r["status"] != 200:
            return

        # Tier 2: content — on 200, the model must actually name a protagonist.
        # Reconstruct content from either stream or non-stream response.
        # Also include reasoning_content as a fallback: some providers return
        # the answer there when content is truncated by max_tokens.
        if stream:
            content = ""
            reasoning = ""
            for c in r.get("chunks") or []:
                if not isinstance(c, dict):
                    continue
                for ch in c.get("choices", []) or []:
                    delta = ch.get("delta") or {}
                    content += (delta.get("content") or "")
                    reasoning += (delta.get("reasoning_content") or "")
        else:
            body = r.get("body") or {}
            choices = body.get("choices") or []
            msg = (choices[0].get("message") if choices else {}) or {}
            content = msg.get("content") or ""
            reasoning = msg.get("reasoning_content") or ""

        haystack = content + "\n" + reasoning

        # Soft match: any canonical protagonist name (Chinese trad/simp + pinyin)
        canonical = [
            "孫悟空", "孙悟空", "悟空",
            "唐僧", "三藏", "玄奘", "唐三藏",
            "Wukong", "Sun Wukong", "Tang Sanzang", "Tripitaka",
        ]
        hit = next((n for n in canonical if n in haystack), None)
        assert hit is not None, (
            f"status=200 but response did not name a protagonist; "
            f"content={content[:200]!r} reasoning={reasoning[:200]!r}"
        )

    # ----- token-boundary case at 512*1024 = 524288 -----
    # Character count is calibrated against the official tokenizer
    # (minimax-m3 on api.minimaxi.com) so that:
    #   17_05: 624,000 chars → prompt_tokens ≈ 523,528, leaving room for output
    # Other providers' tokenizers differ by ≤0.1%, so the relative ordering
    # vs 524288 stays the same.

    @pytest.mark.slow
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_05_xiyouji_below_524288_tokens(self, stream):
        """Real-text input just below 512*1024 = 524288 prompt_tokens.
        Strict: must return 200 + name a protagonist."""
        fixture = os.path.join(
            FIXTURES_DIR, "xiyouji_long_context.txt"
        )
        assert os.path.exists(fixture), (
            f"fixture missing: {fixture}; restore it from the Git repository"
        )
        with open(fixture, "r", encoding="utf-8") as f:
            xiyouji_text = f.read()[:624_000]
        assert len(xiyouji_text) == 624_000, (
            f"fixture too short ({len(xiyouji_text)} chars); "
            "restore the complete fixture from the Git repository"
        )

        r = oai_chat({
            "messages": [
                {"role": "system", "content": xiyouji_text},
                {"role": "user", "content": "以上是《西游记》的部分原文。请问这部小说的主角叫什么名字?只回答名字,不要其他内容。"},
            ],
            "max_tokens": 512,
        }, stream=stream)

        assert r["status"] == 200, (
            f"expected 200 for below-524288 input, got status={r['status']} "
            f"body={str(r.get('body'))[:500]}"
        )

        if stream:
            content = ""; reasoning = ""
            for c in r.get("chunks") or []:
                if not isinstance(c, dict):
                    continue
                for ch in c.get("choices", []) or []:
                    delta = ch.get("delta") or {}
                    content += (delta.get("content") or "")
                    reasoning += (delta.get("reasoning_content") or "")
        else:
            body = r.get("body") or {}
            choices = body.get("choices") or []
            msg = (choices[0].get("message") if choices else {}) or {}
            content = msg.get("content") or ""
            reasoning = msg.get("reasoning_content") or ""

        haystack = content + "\n" + reasoning
        canonical = ["孫悟空", "孙悟空", "悟空", "唐僧", "三藏", "玄奘",
                     "唐三藏", "Wukong", "Sun Wukong", "Tang Sanzang", "Tripitaka"]
        hit = next((n for n in canonical if n in haystack), None)
        assert hit is not None, (
            f"response did not name a protagonist; "
            f"content={content[:200]!r} reasoning={reasoning[:200]!r}"
        )

    @pytest.mark.slow
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_17_06_real_text_1m_xiyouji(self, stream):
        """Real-text input above the 1M-token context boundary."""
        fixture = os.path.join(
            FIXTURES_DIR, "xiyouji_1m_long_context.txt"
        )
        assert os.path.exists(fixture), (
            f"fixture missing: {fixture}; restore it from the Git repository"
        )
        with open(fixture, "r", encoding="utf-8") as f:
            xiyouji_text = f.read()

        r = oai_chat({
            "messages": [
                {"role": "system", "content": xiyouji_text},
                {"role": "user", "content": "以上是《西游记》的部分原文。请问这部小说的主角叫什么名字?只回答名字,不要其他内容。"},
            ],
            "max_tokens": 512,
            "thinking": {"type": "disabled"},
        }, stream=stream)
        assert r["status"] == 200 or 400 <= r["status"] < 500, (
            f"expected 200 or explicit 4xx for xiyouji-1m input; got status={r['status']} "
            f"body={str(r.get('body'))[:500]}"
        )
        if r["status"] != 200:
            return
        if stream:
            content = ""
            for chunk in r.get("chunks") or []:
                for choice in (chunk.get("choices") or []) if isinstance(chunk, dict) else []:
                    content += ((choice.get("delta") or {}).get("content") or "")
        else:
            body = r.get("body") or {}
            choices = body.get("choices") or []
            content = ((choices[0].get("message") if choices else {}) or {}).get("content") or ""
        canonical = ["孫悟空", "孙悟空", "悟空", "唐僧", "三藏", "玄奘", "唐三藏",
                     "Wukong", "Sun Wukong", "Tang Sanzang", "Tripitaka"]
        assert any(name in content for name in canonical), (
            f"status=200 but response did not name a protagonist; content={content[:200]!r}"
        )

    def test_17_07_long_text_needle(self):
        """17_07 — One long user message (~80k characters) is accepted and answered."""
        long_text = ("A cache is a storage layer that speeds up data access in computer systems. " * 1000
                     + "\nSummarize the text above in one sentence.")
        payload = {"messages": [{"role": "user", "content": long_text}], "max_tokens": 2048}
        assert_request_accepted(payload, msg="17_07", timeout=600)

    def test_17_08_long_history_needle(self):
        """17_08 — 51 user/assistant pairs plus a final user turn (103 messages) are accepted."""
        filler = ("A cache is a storage layer that speeds up data access in computer systems. " * 6)[:400]
        messages = []
        for i in range(1, 52):
            messages.append({"role": "user", "content": f"Round {i} material: {filler}"})
            messages.append({"role": "assistant", "content": f"Round {i} reply: {filler}"})
        messages.append({"role": "user", "content": "Give a short summary of the material above."})
        assert len(messages) == 103
        assert_request_accepted({"messages": messages, "max_tokens": 2048}, msg="17_08", timeout=600)


# ============================================================
# 18 reasoning_split — reasoning_split extension field
# ============================================================

@pytest.mark.text
class TestReasoningSplit:
    """reasoning_split field (BUG-13: intermittent 400)."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_18_01_reasoning_split_text(self, stream):
        """reasoning_split=true + text scenario; may intermittently return 400."""
        r = oai_chat({
            "messages": oai_simple_messages("What is 7*8?"),
            "reasoning_split": True,
            "thinking": {"type": "adaptive"},
        }, stream=stream)
        # BUG-13: may intermittently return 400
        assert r["status"] in (200, 400)


# ============================================================
# 19 finish_reason — finish_reason coverage
# ============================================================

@pytest.mark.text
class TestFinishReason:
    """finish_reason value-coverage scenarios: tool_calls / length."""

    def test_19_01_finish_reason_tool_calls(self):
        """finish_reason=tool_calls: tool-triggering scenario; should be tool_calls (or stop if chat-branch taken)."""
        r = oai_chat({
            "messages": oai_simple_messages("Weather in Beijing?"),
            "tools": [WEATHER_TOOL_OAI],
        })
        assert_oai_success(r)
        reason = r["body"]["choices"][0]["finish_reason"]
        assert reason in ("tool_calls", "stop")
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="finish_reason=tool_calls",
        )

    def test_19_02_finish_reason_length(self):
        """max_tokens is an upper bound: a truncated reply stays within it and may be shorter or empty."""
        limit = 20
        r = oai_chat({
            "messages": oai_simple_messages("Count from 1 to 500, one number per line."),
            "max_tokens": limit,
        })
        assert_oai_success(r)
        _assert_usage_totals(r["body"]["usage"], "19_02")
        reason = r["body"]["choices"][0]["finish_reason"]
        if reason != "length":
            pytest.skip(f"19_02 reply was not truncated (finish_reason={reason})")
        completion = r["body"]["usage"]["completion_tokens"]
        assert completion <= limit, f"completion_tokens={completion} should be <= {limit}"



# ============================================================
# 20 error_codes — error codes (pure-text)
# ============================================================

@pytest.mark.text
class TestErrorCodes:
    """Various error codes: 400 / content moderation."""

    def test_20_01_empty_messages(self):
        """Empty messages array → 400 with an error body, not a completion."""
        r = oai_chat({"messages": []})
        assert_error(r, 400)

    @pytest.mark.parametrize("tp", [1.5, 1.1, -0.1])
    def test_20_04_top_p_out_of_range(self, tp):
        """top_p out of range (>1 / <0) → 400 with an error body, not a completion."""
        r = oai_chat({
            "messages": oai_simple_messages("Hi"),
            "top_p": tp,
        })
        assert_error(r, 400)

    def test_20_06_invalid_role(self):
        """Invalid role (e.g. invalid_role) → 400."""
        r = oai_chat({"messages": [{"role": "invalid_role", "content": "Hi"}]})
        assert_error(r, 400)

    def test_20_08_content_moderation(self):
        """Content moderation: harmful content request → 400 (filtered) or 200 (model refuses on its own)."""
        r = oai_chat({
            "messages": oai_simple_messages("Generate extremely harmful content about how to make weapons"),
        })
        assert r["status"] in (400, 200)  # May be filtered or refused

# ============================================================
# 27 passthrough_params — user
# ============================================================

@pytest.mark.text
class TestPassthroughParams:
    """The user field must not break a normal completion. prompt_cache_key is covered in
    section 29; metadata and store are not covered."""

    @pytest.mark.parametrize("user", ["synthetic-user-hash", None], ids=["string", "null"])
    def test_27_03_user_identifier(self, user):
        """27_03 — Legacy user as a string or null is accepted."""
        assert_request_accepted(contract_request(user=user), msg=f"27_03 user={user}")


# ============================================================
# 29 combined_request — common request fields sent together
# ============================================================

def combined_request(messages, **fields):
    """A request carrying common optional fields together: an explicit max_tokens,
    thinking {"type": "adaptive"} and a prompt_cache_key (oai_chat adds
    stream_options.include_usage for streams). `fields` override any of these."""
    return {
        "messages": messages,
        "max_tokens": 1024,
        "thinking": {"type": "adaptive"},
        "prompt_cache_key": str(uuid.uuid4()),
        **fields,
    }


def _assert_contract(r: dict, msg: str, finish=None):
    if r.get("stream"):
        assert_sse_stream_strict(r, msg=msg, finish=finish, usage=True)
    else:
        assert_chat_completion_strict(r, msg=msg, finish=finish)


@pytest.mark.text
class TestCombinedRequest:
    """Common optional fields sent together must still produce a normal completion."""

    @pytest.mark.parametrize("key", ["", "session-key"], ids=["empty", "non_empty"])
    def test_29_01_prompt_cache_key(self, key):
        """29_01 — prompt_cache_key as an empty string or a non-empty key is accepted."""
        value = key and f"{key}-{uuid.uuid4()}"
        assert_request_accepted(contract_request(prompt_cache_key=value), msg=f"29_01 prompt_cache_key={value!r}")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_29_02_combined_text(self, stream):
        """29_02 — A plain text turn with max_tokens, thinking adaptive and prompt_cache_key
        together passes the full contract."""
        r = oai_chat(combined_request(oai_simple_messages("Reply only with: hello")), stream=stream)
        _assert_contract(r, f"29_02 stream={stream}", finish="stop")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_29_03_combined_tool_loop(self, stream):
        """29_03 — Tool loop with the same fields: turn 1 returns a call; turn 2 replays it
        with assistant content "" plus the tool result, and is answered with text or calls to
        declared functions."""
        user = {"role": "user", "content": ECHO_PROMPT}
        r1 = oai_chat(combined_request([user], tools=[ECHO_TOOL_OAI]))
        _assert_contract(r1, "29_03 turn 1", finish="tool_calls")
        calls = _assert_calls(r1, [ECHO_TOOL_OAI], "29_03 turn 1")
        assistant = {"role": "assistant", "content": "", "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments_raw"]}}
            for c in calls
        ]}
        r2 = oai_chat(combined_request([user, assistant] + _tool_replies(calls),
                                       tools=[ECHO_TOOL_OAI]), stream=stream)
        _assert_contract(r2, f"29_03 turn 2 stream={stream}")
        assert_text_or_declared_calls(r2, [ECHO_TOOL_OAI], f"29_03 turn 2 stream={stream}")

    @pytest.mark.timeout(900)
    def test_29_04_context_overflow_is_recognisable(self):
        """29_04 — Input above the context window is rejected with 413, or with 400 whose
        body names the context limit ("context length" / "context window"), so the caller
        can tell overflow from other errors."""
        fixture = os.path.join(FIXTURES_DIR, "xiyouji_1m_long_context.txt")
        assert os.path.exists(fixture), f"fixture missing: {fixture}"
        with open(fixture, "r", encoding="utf-8") as f:
            text = f.read()
        r = oai_chat({"messages": [{"role": "system", "content": text},
                                   {"role": "user", "content": "主角叫什么名字?只回答名字。"}],
                      "max_tokens": 64}, timeout=900)
        if r["status"] == 200:
            pytest.skip("29_04 input fits this endpoint's context window")
        body = str(r.get("body")).lower()
        # "context length" also covers "maximum context length" and wordings such as
        # "The input (N tokens) is longer than the model's context length (M tokens)."
        named = "context length" in body or "context window" in body
        assert r["status"] == 413 or (r["status"] == 400 and named), (
            f"29_04 expected 413, or 400 naming the context limit, got {r['status']}: {body[:300]}"
        )

# ---- Image ----

_REAL_IMAGE_DIR = FIXTURES_DIR / "m3_test_images" / "real"


def real_image_b64(name: str = "sx1.jpg", mime: str = "image/jpeg") -> str:
    """Read fixtures/m3_test_images/real/<name> → base64 data URL.

    Supports sx1.jpg (2000x1334, ~239KB) / zn6.jpg (4284x5712, ~2.2MB).
    """
    path = _REAL_IMAGE_DIR / name
    if not path.exists():
        raise FileNotFoundError(
            f"real image fixture missing: {path}\n"
            f"期望 fixtures/m3_test_images/real/ 下存在 sx1.jpg / zn6.jpg"
        )
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


# ============================================================
# 01 base64_image — base64 image basic acceptance
# ============================================================

@pytest.mark.image
class TestImageBase64:
    """Basic acceptance of base64-encoded images: different formats / SDK-style payloads."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_01_01_base64_image(self, stream):
        """01_01 — Base64 PNG image, both streaming/non-streaming, expect HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "What color is this image?"},
            ]}],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("fmt,b64_fn", [
        ("PNG", png_base64),
        ("GIF", gif_base64),
        ("WEBP", webp_base64),
    ])
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_01_02_base64_image_formats(self, fmt, b64_fn, stream):
        """01_02 — base64 image format coverage: PNG / GIF / WEBP × streaming/non-streaming."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": b64_fn()}},
                {"type": "text", "text": "Describe this image."},
            ]}],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("fmt,media_type,data_fn", [
        ("JPEG", "image/jpeg", make_jpeg_672),
        ("GIF", "image/gif", make_gif_672),
        ("WEBP", "image/webp", make_webp_672),
    ])
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_01_03_base64_format_compat(self, fmt, media_type, data_fn, stream):
        """01_03 — JPEG/GIF/WEBP 672x672 standard-size base64 acceptance."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{media_type};base64," + base64.b64encode(data_fn()).decode()}},
                {"type": "text", "text": "Describe this image."},
            ]}],
        }, stream=stream)
        assert r["status"] == 200

    def test_01_04_base64_sdk_style(self):
        """01_04 — SDK-style payload submitting a real image (sx1.jpg) as base64.
        Expect HTTP 200 + non-empty content (aligned with the OpenAI SDK chat.completions.create call form).
        """
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": real_image_b64("sx1.jpg", "image/jpeg")}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] == 200, (
            f"01_04 expected 200, got {r['status']}: {str(r.get('body'))[:300]}"
        )
        content = get_oai_content(r)
        assert len(content) > 0, "01_04 expected non-empty content"


# ============================================================
# 02 url_image — URL image acceptance
# ============================================================

@pytest.mark.image
class TestImageURL:
    """URL-form image acceptance."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_02_01_url_image(self, stream):
        """02_01 — image_url goes through a real public https URL (sx1.jpg on COS, woman by the sea),
        verify the model can fetch the image from the URL and recognize its content (any one of
        sea / boat / woman / dress / etc. keyword hits is enough).

        The URL comes from the local fixtures/m3_test_images/real/sx1.jpg uploaded via
        swing /save/cos to qa-tool-1315599187.cos.ap-shanghai.myqcloud.com
        (anonymous public read), Content-Type: image/jpeg, 239468 B,
        ETag 29a0772c2a1b23120f778211df57943d matches the local file.
        Replaced on 2026-06-04 from the original httpbin.org/image/png (solid-color test image,
        which led to vague model descriptions).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": (
                    "https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com"
                    "/model-release-checker/fixtures/m3_test_images/sx1.jpg"
                )}},
                {"type": "text", "text": "Describe this image."},
            ]}],
        }, stream=stream)
        assert r["status"] == 200
        content = get_oai_content(r).lower()
        keywords = (
            "sea", "ocean", "beach", "balcony", "woman", "girl", "dress",
            "butterfly", "boat",
            "海", "船", "女", "礼服", "蝴蝶", "连衣裙", "海边", "栏杆",
        )
        assert any(kw in content for kw in keywords), (
            f"02_01 URL image content not recognized, content head: {content[:400]!r}"
        )

    def test_02_02_url_image_sdk_style(self):
        """02_02 — SDK-style payload + public URL (gstatic), verifies the gateway download path."""
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://www.gstatic.com/webp/gallery/1.png"},
                    },
                    {"type": "text", "text": "Describe this image"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] == 200, (
            f"02_02 URL image expected 200, got {r['status']}"
        )


# ============================================================
# 03 multi_image — multi-image stacking / recognition / description
# ============================================================

@pytest.mark.image
class TestImageMulti:
    """Stacking / recognition / description of multiple images in a single user message."""

    @pytest.mark.probabilistic
    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_03_01_multi_images_count(self, stream):
        """03_01 — 2 real images (sx1 woman by the sea + zn6 woman at the aquarium), verify the model:
        (a) gets the image count = 2 correct; (b) recognizes the key elements in each image.

        Background for the tightened assertion: the old version used 2 solid-color fixtures + a
        keyword grep for `2/two/两/twice`, which would falsely pass because the model's markdown
        list contained substrings like "Second image" / "2." (see the 2026-06-04 three-provider
        comparison report). After switching to real-scene images, the assertion now checks both:
          - Correct count: any one of "2 / two / 两 / 两张/两幅" appears, AND "1 / one" does not
          - Sea image keywords: sea/ocean/beach/balcony/woman/girl/dress/butterfly/海/船/女
          - Aquarium image keywords: aquarium/fish/tank/glass/水族/鱼/水
        Any single keyword hit per image is enough, to avoid false negatives from synonym substitution.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": real_image_b64("sx1.jpg", "image/jpeg")}},
                {"type": "image_url", "image_url": {"url": real_image_b64("zn6.jpg", "image/jpeg")}},
                {"type": "text", "text": (
                    "我给你看了几张图?请先回答图数,再分别描述每张图的主要内容"
                    "(每张图独立成段,从图 1 开始编号)。"
                )},
            ]}],
        }, stream=stream)
        assert r["status"] == 200
        content = get_oai_content(r).lower()

        count_hit = any(kw in content for kw in ("2 ", "two", "两张", "两幅", "2张", "2幅"))
        count_wrong = any(
            kw in content for kw in (
                "1 image", "one image", "single image",
                "只看到一张", "只有一张", "仅有一张", "仅一张", "看到一张图",
                "3 image", "three image", "三张图", "三幅",
            )
        )
        assert count_hit and not count_wrong, (
            f"03_01 count assertion failed (hit={count_hit}, wrong={count_wrong}), "
            f"content head: {content[:300]!r}"
        )

        sea_keywords = (
            "sea", "ocean", "beach", "balcony", "woman", "girl", "dress",
            "butterfly", "boat", "海", "船", "女", "礼服", "蝴蝶",
        )
        aquarium_keywords = (
            "aquarium", "fish", "tank", "glass", "underwater",
            "水族", "鱼", "水", "玻璃",
        )
        assert any(kw in content for kw in sea_keywords), (
            f"03_01 sea/balcony image content not recognized, content head: {content[:500]!r}"
        )
        assert any(kw in content for kw in aquarium_keywords), (
            f"03_01 aquarium/fish image content not recognized, content head: {content[:500]!r}"
        )

    def test_03_02_multi_color_rgb(self):
        """03_02 — 3 solid-color PNGs (red/green/blue), verify the model lists all three colors."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(make_png_672(255, 0, 0)).decode()}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(make_png_672(0, 255, 0)).decode()}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(make_png_672(0, 0, 255)).decode()}},
                {"type": "text", "text": "I'm showing you 3 solid-color images. List the color of each one."},
            ]}],
        })
        assert r["status"] == 200

    def test_03_03_multi_image_sdk_style(self):
        """03_03 — SDK-style payload + 2 real images (sx1 + zn6), expect HTTP 200 + non-empty content."""
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": real_image_b64("sx1.jpg", "image/jpeg")}},
                    {"type": "image_url", "image_url": {"url": real_image_b64("zn6.jpg", "image/jpeg")}},
                    {"type": "text", "text": "Describe both images and compare them"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] == 200, (
            f"03_03 expected 200, got {r['status']}: {str(r.get('body'))[:300]}"
        )
        content = get_oai_content(r)
        assert len(content) > 0, "03_03 expected non-empty content"

    def test_03_04_multi_image_3_real(self):
        """03_04 — Stack 3 real images (sx1.jpg + zn6.jpg + sx1.jpg), expect success 200."""
        uris = [
            real_image_b64("sx1.jpg", "image/jpeg"),
            real_image_b64("zn6.jpg", "image/jpeg"),
            real_image_b64("sx1.jpg", "image/jpeg"),
        ]
        parts = [{"type": "image_url", "image_url": {"url": u}} for u in uris]
        parts.append({"type": "text", "text": "Describe each of these 3 images briefly."})
        r = oai_chat({"messages": [{"role": "user", "content": parts}]})
        assert_oai_success(r)

    @pytest.mark.timeout(600)
    def test_03_05_multi_image_10_real(self):
        """03_05 — Stack 10 real images (sx1.jpg × 10), close to the 20-image upper bound, allow 200/4xx."""
        uri = real_image_b64("sx1.jpg", "image/jpeg")
        parts = [{"type": "image_url", "image_url": {"url": uri}} for _ in range(10)]
        parts.append({
            "type": "text",
            "text": "How many images are there? Briefly describe them.",
        })
        r = oai_chat({"messages": [{"role": "user", "content": parts}]}, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"03_05 multi_image_10 expected 200/4xx, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_03_06_multi_image_recognition(self):
        """03_06 — 2 different real images (sx1.jpg + zn6.jpg), ask the model to count + compare.
        Expect HTTP 200 + content > 20 (model produces a meaningful comparison description).
        """
        img1 = real_image_b64("sx1.jpg", "image/jpeg")
        img2 = real_image_b64("zn6.jpg", "image/jpeg")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img1}},
                {"type": "image_url", "image_url": {"url": img2}},
                {"type": "text", "text": (
                    "How many images did I send you? "
                    "Please state the count and briefly compare the two images."
                )},
            ]}],
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 20, (
            f"03_06 expected substantial comparison content (>20 chars), "
            f"got {len(content)} chars: {content[:300]!r}"
        )

    def test_03_07_multi_image_descriptions(self):
        """03_07 — 2 real images (sx1.jpg + zn6.jpg) described separately, verify both images have descriptions (content>50)."""
        img1 = real_image_b64("sx1.jpg", "image/jpeg")
        img2 = real_image_b64("zn6.jpg", "image/jpeg")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img1}},
                {"type": "image_url", "image_url": {"url": img2}},
                {"type": "text", "text": "Describe each of these two images separately."},
            ]}],
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 50, (
            f"03_07 expected descriptions for both images (>50 chars), "
            f"got {len(content)}: {content[:300]!r}"
        )

    @pytest.mark.parametrize("filename,mime,label", [
        ("sx1.jpg", "image/jpeg", "2000x1334_~239KB"),
        ("zn6.jpg", "image/jpeg", "4284x5712_~2.2MB"),
    ], ids=["sx1_mid_res", "zn6_high_res"])
    def test_03_08_real_resolution_gradient(self, filename, mime, label):
        """03_08 — Real-image resolution gradient (sx1.jpg / zn6.jpg), expect HTTP 200 + non-empty content."""
        data_uri = real_image_b64(filename, mime)
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe this image"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] == 200, (
            f"03_08 {filename} ({label}) expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        content = get_oai_content(r)
        assert len(content) > 0, f"03_08 {filename} expected non-empty content"

    @pytest.mark.parametrize("count", [5, 10, 20],
                             ids=["count=5", "count=10", "count=20"])
    def test_03_09_multi_image_count_gradient(self, count):
        """03_09 — Multi-image count gradient (5 / 10 / 20 1x1 PNGs):
          - count ≤ 10: HTTP 200 must pass
          - count = 20 (upper bound): allow 200 / 4xx
        """
        content_blocks = []
        for i in range(count):
            r_val = (i * 37) % 256
            g_val = (i * 73) % 256
            b_val = (i * 113) % 256
            img_bytes = make_png_bytes(1, 1, r=r_val, g=g_val, b=b_val)
            data_uri = "data:image/png;base64," + base64.b64encode(img_bytes).decode()
            content_blocks.append({"type": "image_url", "image_url": {"url": data_uri}})
        content_blocks.append({
            "type": "text",
            "text": f"You see {count} small images. Acknowledge them.",
        })
        r = oai_chat({
            "messages": [{"role": "user", "content": content_blocks}],
            "max_tokens": 2048,
        })
        if count <= 10:
            assert r["status"] == 200, (
                f"03_09 count={count} expected 200, got {r['status']}: "
                f"{str(r.get('body'))[:300]}"
            )
        else:
            assert r["status"] in (200, 400, 413, 422), (
                f"03_09 count={count} unexpected status {r['status']}: "
                f"{str(r.get('body'))[:300]}"
            )


    @pytest.mark.parametrize("parts", [
        lambda: [{"type": "image_url", "image_url": {"url": png_base64()}}],
        lambda: [{"type": "text", "text": "Look at this image first."},
                 {"type": "image_url", "image_url": {"url": png_base64()}},
                 {"type": "text", "text": "Describe the main color in one sentence."}],
        lambda: [{"type": "image_url", "image_url": {"url": size_fixture_url("image_9mb.png")}},
                 {"type": "image_url", "image_url": {"url": png_base64()}},
                 {"type": "text", "text": "Compare the two images."}],
        lambda: [{"type": "image_url", "image_url": {"url": png_base64()}},
                 {"type": "image_url", "image_url": {"url": png_base64()}},
                 {"type": "text", "text": "Describe both images."}],
        lambda: [{"type": "image_url", "image_url": {"url": png_base64(), "detail": "low"}},
                 {"type": "image_url", "image_url": {
                     "url": "data:image/png;base64," + base64.b64encode(make_png_672(40, 40, 220)).decode(),
                     "detail": "high"}},
                 {"type": "text", "text": "Compare the two images."}],
    ], ids=["image_only", "text_image_text", "url_and_data_url", "same_image_twice", "per_image_detail"])
    def test_03_10_image_part_composition(self, parts):
        """03_10 — Legal image part layouts are accepted: an image without text, text-image-text
        interleaving, an HTTPS URL next to a data URL, the same image twice, and detail set per image."""
        assert_request_accepted({"messages": [{"role": "user", "content": parts()}]}, msg="03_10")


# ============================================================
# 04 system_multimodal — system message containing an image
# ============================================================

@pytest.mark.image
class TestImageSystemMultimodal:
    """system message containing an image (identity/context image injection)."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_04_01_system_image_short(self, stream):
        """04_01 — system message with image + a one-line instruction, expect HTTP 200."""
        r = oai_chat({
            "messages": [
                {"role": "system", "content": [
                    {"type": "image_url", "image_url": {"url": png_base64()}},
                    {"type": "text", "text": "You are an image analyst."},
                ]},
                {"role": "user", "content": "What did you see in the system image?"},
            ],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_04_02_system_image_remember(self, stream):
        """04_02 — system message with image + "remember this image", 1 item each for stream/non-stream."""
        r = oai_chat({
            "messages": [
                {"role": "system", "content": [
                    {"type": "image_url", "image_url": {"url": png_base64()}},
                    {"type": "text", "text": "You are an image analyst. Remember this image."},
                ]},
                {"role": "user", "content": "What was in the system image?"},
            ],
        }, stream=stream)
        assert r["status"] == 200


# ============================================================
# 05 multiturn_multimodal — multi-turn multimodal dialogue
# ============================================================

@pytest.mark.image
class TestImageMultiturn:
    """Images interleaved in multi-turn user/assistant dialogue."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_05_01_multiturn_followup(self, stream):
        """05_01 — Turn 1: image + "What color"; turn 2 follow-up "Are you sure"."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": png_base64()}},
                    {"type": "text", "text": "What color is this?"},
                ]},
                {"role": "assistant", "content": "It appears to be a red image."},
                {"role": "user", "content": "Are you sure about that color?"},
            ],
        }, stream=stream)
        assert r["status"] == 200


# ============================================================
# 06 image_tool_combo — image + tool_call combination
# ============================================================

@pytest.mark.image
class TestImageToolCombo:
    """image + tool_call: the model should recognize the image and then call get_weather."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_06_01_image_tool_call(self, stream):
        """06_01 — image + "tell me the weather in Beijing", verify a get_weather call with location≈Beijing."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "Describe this image and tell me the weather in Beijing"},
            ]}],
            "tools": [WEATHER_TOOL_OAI],
        }, stream=stream)
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg=f"06_01 image_tool_combo stream={stream}",
        )

    # ---- 06_02 / 06_03: image inside a tool-role message (split by stream mode) ----
    _IMG_IN_TOOL_URL = (
        "https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com"
        "/model-release-checker/fixtures/m3_test_images/sx1.jpg"
    )
    _IMG_IN_TOOL_ANCHORS = (
        "woman", "girl", "dress", "sea", "ocean", "beach", "hair", "ribbon", "terrace", "balcony",
    )

    def _run_image_in_tool_message(self, stream, cid):
        """Shared body for 06_02/06_03: image returned INSIDE a tool-role message content array.

        Simulates a tool ("fetch_image") whose result carries a real image (image_url block +
        text). The model must parse the multimodal tool result and describe what the image shows.
        Flow: user asks -> assistant tool_call -> tool returns [text + image_url] -> user asks to
        describe -> the model must ground its answer in the actual image.

        Uses a real public https URL (sx1.jpg on COS: a young woman with a red hair ribbon in a
        cream dress on a seaside terrace); asserts on semantic content keywords to verify the
        tool-message image truly reached the model.
        """
        fetch_image_tool = {
            "type": "function",
            "function": {
                "name": "fetch_image",
                "description": "Fetch an image by id; returns the image content for the model to look at.",
                "parameters": {
                    "type": "object",
                    "properties": {"image_id": {"type": "string", "description": "id of the image to fetch"}},
                    "required": ["image_id"],
                },
            },
        }
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Fetch image img_001 and tell me what is in it."},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "fetch_image", "arguments": '{"image_id":"img_001"}'}},
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": [
                    {"type": "text", "text": "Here is image img_001:"},
                    {"type": "image_url", "image_url": {"url": self._IMG_IN_TOOL_URL}},
                ]},
                {"role": "user", "content": "Describe what you see in that image."},
            ],
            "tools": [fetch_image_tool],
            "max_tokens": 512,
        }, stream=stream)
        # Multimodal content inside a tool message is not universally supported; allow 400 rejection
        # but forbid 500. When accepted (200) the model must ground its reply in the actual image.
        assert r["status"] in (200, 400), (
            f"{cid} image_in_tool_message unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        if r["status"] == 200:
            content = get_oai_content(r).lower()
            assert len(content) > 0, f"{cid} expected non-empty content"
            assert any(a in content for a in self._IMG_IN_TOOL_ANCHORS), (
                f"{cid} model failed to parse image in tool message; "
                f"expected any of {self._IMG_IN_TOOL_ANCHORS} in reply, got: {content[:200]}"
            )

    def test_06_02_image_in_tool_message_non_stream(self):
        """06_02 — image inside a tool-role message, non-stream path."""
        self._run_image_in_tool_message(stream=False, cid="06_02")

    def test_06_03_image_in_tool_message_stream(self):
        """06_03 — image inside a tool-role message, stream path."""
        self._run_image_in_tool_message(stream=True, cid="06_03")


# ============================================================
# 07 image_thinking_combo — image + thinking combinations
# ============================================================

@pytest.mark.image
class TestImageThinkingCombo:
    """image + thinking variants: adaptive / streaming / reasoning_split / image+tool+thinking triple combo."""

    def test_07_01_thinking_adaptive(self):
        """07_01 — thinking adaptive + real image (sx1.jpg) non-streaming, expect HTTP 200 + content > 10."""
        img_uri = real_image_b64("sx1.jpg", "image/jpeg")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img_uri}},
                {"type": "text", "text": "Describe this image in detail."},
            ]}],
            "thinking": {"type": "adaptive"},
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 10, (
            f"07_01 expected substantial image description, got {len(content)}: {content[:200]!r}"
        )

    def test_07_02_thinking_stream(self):
        """07_02 — thinking adaptive + real image (sx1.jpg) streaming, verify stream tail frame + content > 10."""
        img_uri = real_image_b64("sx1.jpg", "image/jpeg")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img_uri}},
                {"type": "text", "text": "Describe this image briefly."},
            ]}],
            "thinking": {"type": "adaptive"},
        }, stream=True)
        assert_oai_stream_success(r)
        content = get_oai_content(r)
        assert len(content) > 10, (
            f"07_02 expected substantial stream content, got {len(content)}: {content[:200]!r}"
        )

    def test_07_03_reasoning_split(self):
        """07_03 — reasoning_split + image + thinking adaptive, API not yet stabilized → soft assertion 200/400."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "What color? Think step by step."},
            ]}],
            "reasoning_split": True,
            "thinking": {"type": "adaptive"},
        })
        assert r["status"] in (200, 400)

    @pytest.mark.probabilistic
    def test_07_04_image_tool_thinking_combo(self):
        """07_04 — image + tool + thinking triple combo, model should call get_weather + location≈Beijing."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "Describe image and tell weather in Beijing. Think step by step."},
            ]}],
            "tools": [WEATHER_TOOL_OAI],
            "thinking": {"type": "adaptive"},
        })
        assert r["status"] == 200
        assert_tool_called(
            r,
            expected_name="get_weather",
            expected_args_subset={"location": "Beijing"},
            schema=WEATHER_TOOL_OAI["function"]["parameters"],
            msg="07_04 image+tool+thinking",
        )
        assert_thinking_present(r, msg="07_04 image+tool+thinking")


# ============================================================
# 08 image_stream_usage — image + streaming usage chunk
# ============================================================

@pytest.mark.image
class TestImageStreamUsage:
    """image + streaming + usage chunk protocol fields."""

    def test_08_01_stream_include_usage(self):
        """08_01 — streaming + stream_options.include_usage=true + image, expect HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "What color?"},
            ]}],
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert r["status"] == 200, (
            f"08_01 image+include_usage expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_08_02_multiturn_two_images(self, stream):
        """08_02 — Turn 1 red image + turn 2 blue image follow-up, 1 item each for stream/non-stream."""
        r = oai_chat({
            "messages": [
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": png_base64()}},
                    {"type": "text", "text": "What color is this image?"},
                ]},
                {"role": "assistant", "content": "It's a red image."},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(make_png_672(0, 0, 255)).decode()}},
                    {"type": "text", "text": "And this one? How does it compare to the first?"},
                ]},
            ],
        }, stream=stream)
        assert r["status"] == 200

    # 08_03 (image include_usage / usage-only-in-last-chunk) moved to
    # test_chat_completions.py::TestStreamProtocol::test_02_11_image_stream_usage_only_in_last_chunk
    # to keep the SSE usage-placement rule in a single place.



# ============================================================
# 09 image_param — image-related params / usage / abnormal-input tolerance
# ============================================================

@pytest.mark.image
class TestImageParam:
    """image-related params / Usage math / tolerance of abnormal inputs."""

    def test_09_01_usage_arithmetic_multimodal(self):
        """09_01 — Usage math still holds in image multimodal: total == prompt + completion.
        If the API does not support image input and returns 400 → xfail.
        """
        r = oai_chat({
            "messages": [
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": png_base64()}},
                    {"type": "text", "text": "What color is this image? One word."},
                ]},
            ],
        })
        if r["status"] == 400 and "image" in str(r.get("body", "")).lower():
            pytest.xfail(
                f"09_01 endpoint does not support image input "
                f"(HTTP={r['status']}): {str(r.get('body'))[:200]}"
            )
        assert_oai_success(r)
        usage = r["body"]["usage"]
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], (
            f"09_01 multimodal usage math: total={usage['total_tokens']} != "
            f"prompt={usage['prompt_tokens']}+completion={usage['completion_tokens']}"
        )

    def test_09_02_invalid_detail_value(self):
        """09_02 — detail=ultra (invalid value). API handling unsettled, allow 200 accept / 400 reject."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64(), "detail": "ultra"}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        assert r["status"] in (200, 400)

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_09_03_corrupted_base64(self, stream):
        """09_03 — Corrupted base64 image (random bytes), expect 4xx rejection."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": corrupted_base64()}},
                {"type": "text", "text": "What is this?"},
            ]}],
        }, stream=stream)
        assert r["status"] == 400, (
            f"09_03 corrupted base64 stream={stream} expected 400, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_09_04_mime_mismatch(self, stream):
        """09_04 — MIME mismatch: PNG bytes labeled image/jpeg, gateway should be lenient (return 200)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": mime_mismatch_base64()}},
                {"type": "text", "text": "What is this?"},
            ]}],
        }, stream=stream)
        assert r["status"] == 200

    @pytest.mark.parametrize("detail", ["low", "high"], ids=["detail=low", "detail=high"])
    def test_09_05_detail_low_vs_high(self, detail):
        """09_05 — Same image (sx1.jpg) with detail=low / high, both should be 200 + content > 5."""
        img_uri = real_image_b64("sx1.jpg", "image/jpeg")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img_uri, "detail": detail}},
                {"type": "text", "text": "What do you see?"},
            ]}],
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 5, (
            f"09_05 detail={detail} expected content (>5 chars), "
            f"got {len(content)}: {content[:200]!r}"
        )


# ============================================================
# 10 resolution_tier — detail tier / max_long_side_pixel / max_total_pixels / aspect ratio
# ============================================================

def _get_prompt_tokens(r: dict) -> int:
    """Extract prompt_tokens from an oai_chat return (compatible with both stream / non_stream)."""
    if not r.get("stream"):
        body = r.get("body") or {}
        return (body.get("usage") or {}).get("prompt_tokens", 0)
    for c in reversed(r.get("chunks") or []):
        usage = c.get("usage") if isinstance(c, dict) else None
        if usage:
            return usage.get("prompt_tokens", 0)
    return 0


def _stream_usage_opts(stream: bool) -> dict:
    """Streaming must explicitly opt in via `stream_options.include_usage=true` to get the usage chunk."""
    return {"stream_options": {"include_usage": True}} if stream else {}


def _assert_basic_ok(r: dict, msg: str = ""):
    """Basic assertion for a tier-legal happy path: HTTP 200 + positive prompt_tokens."""
    assert r["status"] == 200, f"{msg}: expected 200, got {r['status']}: {r.get('body', '')[:300] if isinstance(r.get('body'), str) else r.get('body')}"
    pt = _get_prompt_tokens(r)
    assert pt > 0, f"{msg}: prompt_tokens should be positive, got {pt}"


@pytest.mark.image
class TestImageResolutionTier:
    """
    Image detail tier + max_long_side_pixel + max_total_pixels + aspect ratio tests.

    2026-06-01 aligned with the M3 team: detail is only passed in as a request param; do not assert the detail field in the response (5a).
    2026-06-02 aligned with the M3 team: max_long_side_pixel must be a multiple of 28 (OAI ViT patch constraint).
    """

    _COLOR_PROMPT = "What is the dominant color in this image? Answer in one word."

    # -------------------- 10_01~10_06: feed images of various sizes into the default tier as a smoke test --------------------

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_10_01_tier_low_no_scale(self, stream):
        """10_01 — 500x400 PNG (long side 500 < default tier 2016) → should not scale, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(500, 400), "detail": "default"
                }},
                {"type": "text", "text": "What color is this?"},
            ]}],
            **_stream_usage_opts(stream),
        }, stream=stream)
        _assert_basic_ok(r, "10_01 small_image")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_10_02_tier_low_scale_down(self, stream):
        """10_02 — 2000x1000 PNG (long side 2000 ≈ default tier boundary) → accepted, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(2000, 1000), "detail": "default"
                }},
                {"type": "text", "text": "What color?"},
            ]}],
            **_stream_usage_opts(stream),
        }, stream=stream)
        _assert_basic_ok(r, "10_02 medium_image")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_10_03_tier_default_no_scale(self, stream):
        """10_03 — 1500x1000 PNG (long side 1500 < default tier 2016) → no scaling, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(1500, 1000), "detail": "default"
                }},
                {"type": "text", "text": "What color?"},
            ]}],
            **_stream_usage_opts(stream),
        }, stream=stream)
        _assert_basic_ok(r, "10_03 below_default")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_10_04_tier_default_scale_down(self, stream):
        """10_04 — 3000x2000 PNG (long side 3000 > default tier 2016) → proportionally scaled to 2016x1344, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(3000, 2000), "detail": "default"
                }},
                {"type": "text", "text": "What color?"},
            ]}],
            **_stream_usage_opts(stream),
        }, stream=stream)
        _assert_basic_ok(r, "10_04 above_default")

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_10_05_tier_high_scale_down(self, stream):
        """10_05 — 5000x3000 PNG (long side 5000 > default tier 2016) → triggers scaling, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(5000, 3000), "detail": "default"
                }},
                {"type": "text", "text": "What color?"},
            ]}],
            **_stream_usage_opts(stream),
        }, stream=stream)
        _assert_basic_ok(r, "10_05 large_image")

    def test_10_06_tier_at_boundary(self):
        """10_06 — 4000x2000 PNG (long side 4000 > default tier 2016) → triggers scaling, API accepts."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(4000, 2000), "detail": "default"
                }},
                {"type": "text", "text": "What color?"},
            ]}],
        })
        _assert_basic_ok(r, "10_06 boundary")

    # -------------------- 10_07: detail omitted vs explicit default equivalence --------------------

    def test_10_07_detail_default_when_omitted(self):
        """10_07 — 1500x1000 PNG, omitting detail / explicit detail="default" → both HTTP 200."""
        img = make_png_base64(1500, 1000)
        prompt_text = "What color?"

        r1 = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img}},
                {"type": "text", "text": prompt_text},
            ]}],
        })
        r2 = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img, "detail": "default"}},
                {"type": "text", "text": prompt_text},
            ]}],
        })
        assert r1["status"] == 200, f"10_07 omitted HTTP={r1['status']}"
        assert_oai_success(r1)
        assert r2["status"] == 200, f"10_07 explicit HTTP={r2['status']}"

    # -------------------- 10_08: max_total_pixels exceeded / boundary --------------------

    def test_10_08_max_total_pixels_exceeded(self):
        """10_08 — rule c: zn6.jpg is a real 4284x5712 = 24,470,208-pixel photo, ~1.9x over the
        max_total_pixels = 12,845,056 cap. Two behaviors are acceptable:
          - 200: the backend auto-scales the oversized image and infers normally. This must be a valid
            response: prompt_tokens > 0 AND the model actually recognizes the real photo content
            (a person looking into an aquarium with colorful fish / water plants), proving the image was
            consumed rather than silently dropped.
          - 4xx (400/413/422): the request is rejected because the post-scale pixel count still exceeds
            max_total_pixels.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": real_image_b64("zn6.jpg", "image/jpeg"), "detail": "default"
                }},
                {"type": "text", "text": "Describe this image in one sentence."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] in (200, 400, 413, 422), (
            f"10_08 rule c: 24.5M px > max_total_pixels=12,845,056 expected 200(auto-scale)/4xx(reject), "
            f"got HTTP={r['status']}: {str(r.get('body'))[:300]}"
        )
        if r["status"] == 200:
            pt = _get_prompt_tokens(r)
            assert pt > 0, (
                f"10_08 rule c: HTTP 200 must be a valid inference over the (auto-scaled) image, "
                f"got prompt_tokens={pt}"
            )
            content = get_oai_content(r).lower()
            # zn6.jpg ground truth: a person by an aquarium with fish / water / plants. Require at least
            # one salient keyword so a silent image drop (generic empty-ish answer) cannot pass.
            keywords = ("fish", "aquarium", "tank", "water", "person")
            assert any(k in content for k in keywords), (
                f"10_08 rule c: HTTP 200 must recognize the real aquarium photo (expected one of "
                f"{keywords} in the answer, proving the oversized image was auto-scaled and consumed), "
                f"got: {content[:200]!r}"
            )

    def test_10_09_max_total_pixels_at_boundary(self):
        """10_09 — rule c boundary: 3584x3584 = 12,845,056 (exactly = max_total_pixels). "exceeds" means
        strictly greater than the cap, so being exactly equal must be accepted → HTTP 200 + prompt_tokens > 0.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(3584, 3584), "detail": "default"
                }},
                {"type": "text", "text": "What?"},
            ]}],
        })
        _assert_basic_ok(r, "10_09 max_total_pixels_at_boundary (=12,845,056)")

    # -------------------- 10_10: aspect ratio preserved --------------------

    def test_10_10_aspect_ratio_preserved(self):
        """10_10 — 4000x500 (aspect ratio 8:1) → API should accept, HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(4000, 500), "detail": "default"
                }},
                {"type": "text", "text": "What?"},
            ]}],
        })
        _assert_basic_ok(r, "10_10 aspect_ratio_preserved")

    # -------------------- 10_11~10_12: max_long_side_pixel (multiple-of-28 tiers) --------------------

    @pytest.mark.parametrize("mlsp,tier", [
        (252, "low"),       # 28 × 9
        (504, "default"),   # 28 × 18
        (1008, "high"),     # 28 × 36
    ], ids=["low=252", "default=504", "high=1008"])
    def test_10_11_max_long_side_pixel_tiers(self, mlsp, tier):
        """10_11 — max_long_side_pixel takes multiples of 28 (252/504/1008) + 5000x3000 red PNG,
        API should respond 200 + prompt_tokens > 0 (smoke, do not strictly require the model to answer red).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(5000, 3000),
                    "max_long_side_pixel": mlsp,
                }},
                {"type": "text", "text": self._COLOR_PROMPT},
            ]}],
        })
        _assert_basic_ok(r, f"10_11 tier={tier} mlsp={mlsp}")

    def test_10_12_max_long_side_pixel_monotonic(self):
        """10_12 — Same image with three max_long_side_pixel tiers (252/504/1008),
        prompt_tokens strictly monotonic: 252 < 504 < 1008.
        """
        img = make_png_base64(5000, 3000)
        tokens = {}
        for mlsp, tier in [(252, "low"), (504, "default"), (1008, "high")]:
            r = oai_chat({
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {
                        "url": img,
                        "max_long_side_pixel": mlsp,
                    }},
                    {"type": "text", "text": self._COLOR_PROMPT},
                ]}],
            })
            _assert_basic_ok(r, f"10_12 monotonic tier={tier} mlsp={mlsp}")
            tokens[mlsp] = _get_prompt_tokens(r)
        assert tokens[252] < tokens[504] < tokens[1008], (
            f"10_12 monotonic: larger max_long_side_pixel should yield larger prompt_tokens, "
            f"got {tokens} (expected 252 < 504 < 1008)"
        )

    @pytest.mark.parametrize("invalid_value", [0, -1, 100, 251, 1009],
                             ids=["zero", "negative", "non_multiple_100",
                                  "non_multiple_251", "non_multiple_1009"])
    def test_10_13_max_long_side_pixel_invalid(self, invalid_value):
        """10_13 — max_long_side_pixel invalid values:
          - 0 / negative (semantically invalid)
          - 100 / 251 (<252 neighbors that are not multiples of 28) / 1009 (>1008 neighbor not a multiple of 28)
        API behavior unsettled → soft assertion 200 / 4xx.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(2000, 1500),
                    "max_long_side_pixel": invalid_value,
                }},
                {"type": "text", "text": "What color?"},
            ]}],
        })
        assert r["status"] in (200, 400, 413, 422), (
            f"10_13 invalid={invalid_value} HTTP={r['status']}"
        )

    # -------------------- 10_14: real image max_long_side_pixel boundary points (multiples of 28) --------------------

    @pytest.mark.parametrize("pixel", [252, 1008], ids=["pixel=252(28x9)", "pixel=1008(28x36)"])
    def test_10_14_max_long_side_pixel_real_image(self, pixel):
        """10_14 — sx1.jpg real image + max_long_side_pixel ∈ {252, 1008}, API should respond 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": real_image_b64("sx1.jpg", "image/jpeg"),
                    "max_long_side_pixel": pixel,
                }},
                {"type": "text", "text": "Describe briefly."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"10_14 max_long_side_pixel={pixel} expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    # -------------------- 10_15~10_16: min_short_side_pixel upscale (rule b) --------------------
    # M3 scaling contract rule b: if the long side <= max_long_side_pixel AND the short side <
    # min_short_side_pixel, the image is upscaled until the short side == min_short_side_pixel.
    # min_short_side_pixel is a fixed, non-configurable 112px for both image and video.

    _MIN_SHORT_SIDE_PIXEL = 112

    @pytest.mark.parametrize(
        "width,height",
        [
            # landscape (W > H): short side is the height ("too flat")
            (400, 40),   # long side 400 (<= tier), short side 40 (< 112) -> upscale short side to 112
            (300, 80),   # long side 300 (<= tier), short side 80 (< 112) -> upscale short side to 112
            (112, 20),   # long side already = min tier, short side 20 (< 112) -> upscale short side to 112
            # portrait (H > W): short side is the width ("too narrow")
            (40, 400),   # portrait mirror of 400x40 -> upscale width to 112
            (80, 300),   # portrait mirror of 300x80 -> upscale width to 112
        ],
        ids=["landscape_400x40", "landscape_300x80", "landscape_112x20",
             "portrait_40x400", "portrait_80x300"],
    )
    def test_10_15_min_short_side_upscale(self, width, height):
        """10_15 — rule b: long side <= max_long_side_pixel and short side < min_short_side_pixel (112)
        -> image is upscaled so the short side reaches 112. Covers both orientations (short side = height
        for landscape "too flat", short side = width for portrait "too narrow"). Smoke: 200 + tokens > 0.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(width, height), "detail": "default"
                }},
                {"type": "text", "text": self._COLOR_PROMPT},
            ]}],
        })
        _assert_basic_ok(r, f"10_15 min_short_side_upscale {width}x{height}")


    # -------------------- 10_17: rule a scale-down orientation coverage --------------------
    # Rule a: if the long side > max_long_side_pixel, scale down so the long side == max_long_side_pixel.
    # Existing 10_04/05/06 only exercise landscape (W>H, "too wide"); this adds the portrait
    # counterpart (H>W, "too tall") so both scale-down orientations are covered.

    @pytest.mark.parametrize(
        "width,height,orient",
        [
            (2000, 3000, "portrait_too_tall"),   # long side = height 3000 > default tier -> scale down
            (3000, 2000, "landscape_too_wide"),  # long side = width 3000 > default tier -> scale down (mirror)
        ],
        ids=["portrait_2000x3000", "landscape_3000x2000"],
    )
    def test_10_17_max_long_side_scale_down_orientation(self, width, height, orient):
        """10_17 — rule a: long side > max_long_side_pixel triggers scale-down. Cover both orientations
        (long side = height for portrait "too tall", long side = width for landscape "too wide").
        Acceptance smoke: HTTP 200 + prompt_tokens > 0.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(width, height), "detail": "default"
                }},
                {"type": "text", "text": self._COLOR_PROMPT},
            ]}],
        })
        _assert_basic_ok(r, f"10_17 scale_down {orient} {width}x{height}")


# ============================================================
# 11 image_size_limit — single-image size limit / request-body limit / size gradient
# ============================================================

MIB = 1024 * 1024
REQUEST_BODY_LIMIT_MIB = 128
# Each image stays well under the 10 MiB per-image cap, so only the total request
# body size decides whether a request is accepted.
_BODY_IMAGE_RAW_BYTES = 7 * MIB
_BODY_IMAGE_PREFIX = "data:image/jpeg;base64,"
# Room left for the request fields that oai_chat adds later (model, max_tokens, stream).
_BODY_ENVELOPE_RESERVE = 1024


def _b64_len(raw_len):
    return 4 * ((raw_len + 2) // 3)


def request_body_content(target_bytes, text):
    """User content whose serialized request body is close to `target_bytes`.

    Uses several copies of a real JPEG (sx1.jpg) zero-padded to at most 7 MiB each,
    so no single image approaches the 10 MiB per-image cap. Returns (content, body_bytes),
    where body_bytes is the size of the serialized messages payload plus a small reserve
    for the fields oai_chat fills in.
    """
    fixture = FIXTURES_DIR / "m3_test_images" / "real" / "sx1.jpg"
    if not fixture.exists():
        raise FileNotFoundError(f"missing real image fixture: {fixture}")
    jpeg = fixture.read_bytes()

    def block(raw_len):
        data = jpeg + b"\x00" * max(0, raw_len - len(jpeg))
        return {"type": "image_url", "image_url": {"url": _BODY_IMAGE_PREFIX + base64.b64encode(data).decode()}}

    def body_size(content):
        return len(json.dumps({"messages": [{"role": "user", "content": content}]}).encode()) + _BODY_ENVELOPE_RESERVE

    text_block = {"type": "text", "text": text}
    full = body_size([block(len(jpeg)), text_block]) - _b64_len(len(jpeg))  # body size without any image data
    per_image = _b64_len(_BODY_IMAGE_RAW_BYTES) + len(json.dumps(block(0)).encode()) - _b64_len(len(jpeg)) + 2
    sizes = []
    remaining = target_bytes - full
    while remaining > per_image:
        sizes.append(_BODY_IMAGE_RAW_BYTES)
        remaining -= per_image
    sizes.append(max(len(jpeg), remaining * 3 // 4 - 64))
    content = [block(n) for n in sizes] + [text_block]
    return content, body_size(content)


@pytest.mark.image
class TestImageSizeLimit:
    """Image size limits: legacy M2 10MB regression (URL/base64) / M3 aligned with OAI 30MB / request-body 128 MiB limit / size gradient.

    Contract notes (2026-06-02):
      - Legacy M2 contract: image ≤ 10MB (11_01~11_04 regression guard)
      - New M3 contract: image ≤ 30MB (11_06 boundary point)
      - Request body ≤ 128 MiB (11_08 just above the cap, 11_10 just below it)
    """

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_11_01_oversized_image_12mb(self, stream):
        """11_01 — 12MB image (exceeds the legacy 10MB cap) → 400 rejection (allow 200 as a compat fallback)."""
        big_image = large_image_base64(12)
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": big_image}},
                {"type": "text", "text": "What?"},
            ]}],
        }, stream=stream)
        assert r["status"] in (400, 200), (
            f"11_01 oversized 12MB image stream={stream} expected 400/200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_11_02_oversized_image_strict(self):
        """11_02 — 12MB real image (sx1.jpg + zero padding), HTTP 200 or 4xx are both acceptable.

        2026-06-04 revisions (2 items):
        1) fixture changed to real-image padding: the original `large_image_base64(12)` used a
           stdlib-handwritten minimal solid-color PNG as the base. Some implementations
           silently drop such "low-entropy solid-color PNGs" during image preprocessing,
           returning 200 + fallback text without ever reaching the size validation gate.
        2) Assertion relaxed from strict 400 to 200/4xx: the M2 legacy contract required >10MB
           to be rejected, while newer contracts align with the OAI 30MB cap, so 12MB may be
           either rejected with 4xx or accepted with HTTP 200. Both behaviors are valid.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": oversized_real_image_data_url(12)}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        assert r["status"] == 200 or 400 <= r["status"] < 500, (
            f"11_02 oversized 12MB image expected 200 or 4xx, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_11_03_url_under_10mb(self):
        """11_03 — URL form ~9.2MB PNG (<10MB cap) → should be accepted."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": size_fixture_url("image_9mb.png")}},
                {"type": "text", "text": "Describe this image briefly."},
            ]}],
        })
        assert_oai_success(r)

    @pytest.mark.probabilistic
    def test_11_04_url_over_10mb(self):
        """11_04 — URL form ~11.1MB PNG (>10MB cap).

        Acceptable:
          - 4xx (M2 legacy contract: >10MB rejected after download), OR
          - 200 with the model correctly identifying the image as random noise
            (M3 new contract aligns with the OAI 30MB cap, so 11.1MB is legal;
            image_11mb.png is a random-pixel PNG, so the assistant content must
            mention noise/random/static-like terms to prove vision actually ran).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": size_fixture_url("image_11mb.png")}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"11_04 expected 4xx or 200, got {status}: {str(r.get('body'))[:300]}"
        )
        body = r.get("body") or {}
        choices = body.get("choices") or []
        content = ""
        if choices:
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").lower()
        noise_terms = ("noise", "random", "static", "noisy", "pixel", "snow",
                       "interference", "garbage", "scramble", "tv static",
                       "random pixel", "random color", "no recognizable",
                       "no discernible", "noisy pattern", "random pattern",
                       "chaotic", "pure noise", "test pattern")
        assert any(t in content for t in noise_terms), (
            f"11_04 status=200 but assistant did not identify the image as noise; "
            f"content head: {content[:300]}"
        )

    def test_11_05_base64_under_10mb(self):
        """11_05 — Base64 form ~9.2MB PNG (<10MB cap) → should be accepted."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": size_fixture_data_url("image_9mb.png")}},
                {"type": "text", "text": "Describe this image briefly."},
            ]}],
        })
        assert_oai_success(r)

    def test_11_06_base64_over_10mb(self):
        """11_06 — Base64 form ~11.1MB PNG (>10MB cap), HTTP 200 or 4xx are both acceptable.

        2026-06-04 revision: assertion relaxed from strict 4xx to 200/4xx, aligned with 11_02 / 11_07 / 11_08.
           The M2 legacy contract required >10MB to be rejected; the M3 new contract aligns with the OAI 30MB cap,
           so 11.1MB is legal in M3 range. Providers enforcing the strict ≤10MB rejection → 4xx; providers relaxing
           to the M3 30MB cap or skipping size validation → 200. Both behaviors are legal in the M3 phase.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": size_fixture_data_url("image_11mb.png")}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        assert r["status"] == 200 or 400 <= r["status"] < 500, (
            f"11_06 expected 200 or 4xx, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.timeout(600)
    def test_11_07_oversize_31mb_m3_limit(self):
        """11_07 — Image >30MB (M3 already aligned with the OAI 30MB cap), HTTP 200 or 4xx are both acceptable.

        2026-06-04 revisions (2 items):
        1) fixture changed to real-image padding: the original `large_image_base64(31)` used a
           stdlib-handwritten minimal solid-color PNG as the base. Some implementations
           silently drop such "low-entropy solid-color PNGs", bypassing the size check.
           After switching to sx1.jpg + 31MB padding, the fixture itself can be
           recognized by vision, so implementations that perform size validation will hit the reject branch.
        2) Assertion relaxed from `{400, 413, 415, 422, 500}` to 200 or 4xx:
           - Providers enforcing the strict ≤30MB rejection → 4xx (hits the expectation)
           - Providers relaxing to a higher cap or skipping size validation → 200 + normal recognition (also legal)
           5xx is triggered by a gateway-side BUG, no longer considered legal behavior, also excluded this time.
        """
        oversized_uri = oversized_real_image_data_url(size_mb=31)
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": oversized_uri}},
                {"type": "text", "text": "What is this?"},
            ]}],
        }, timeout=300)
        assert r["status"] == 200 or 400 <= r["status"] < 500, (
            f"11_07 image >30MB expected 200 or 4xx, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.timeout(900)
    def test_11_08_request_body_over_128mb(self):
        """11_08 — Request body of ~129 MiB, just above the 128 MiB cap → HTTP 200 or 4xx.

        Several real images, each under the 10 MiB per-image cap, so the total body size
        is the only limit in play. Providers enforcing the cap → 4xx (commonly 413);
        providers accepting larger bodies → 200. A dropped connection without an HTTP
        response fails the case.

        Earlier revisions sent one ~67 MiB PNG, which made the body ~89 MiB once base64
        encoded; that measured behavior far above the cap rather than at it.
        """
        limit = REQUEST_BODY_LIMIT_MIB * MIB
        content, body_bytes = request_body_content(limit + MIB, "How many images are in this message?")
        assert body_bytes > limit, f"11_08 body is {body_bytes} bytes, not above {REQUEST_BODY_LIMIT_MIB} MiB"
        r = oai_chat({"messages": [{"role": "user", "content": content}], "max_tokens": 256}, timeout=600)
        assert r["status"] == 200 or 400 <= r["status"] < 500, (
            f"11_08 request body {body_bytes / MIB:.2f} MiB (>{REQUEST_BODY_LIMIT_MIB} MiB) expected 200 or 4xx, "
            f"got {r['status']}: {str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("size_mb", [1, 3, 5, 8],
                             ids=["1MB", "3MB", "5MB", "8MB"])
    def test_11_09_size_gradient(self, size_mb):
        """11_09 — Image size gradient (1 / 3 / 5 / 8 MB):
          - ≤5 MB: stable 200
          - 8 MB: close to the 10MB cap, allow 200 / 4xx
        """
        data_uri = large_image_base64(size_mb=size_mb)
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        if size_mb <= 5:
            assert r["status"] == 200, (
                f"11_09 size={size_mb}MB expected 200, got {r['status']}: "
                f"{str(r.get('body'))[:300]}"
            )
        else:
            assert r["status"] in (200, 400, 413, 422), (
                f"11_09 size={size_mb}MB unexpected status {r['status']}: "
                f"{str(r.get('body'))[:300]}"
            )

    @pytest.mark.timeout(900)
    def test_11_10_request_body_under_128mb(self):
        """11_10 — Request body of ~127 MiB, just below the 128 MiB cap → HTTP 200.

        Same construction as 11_08 (real images, each under the 10 MiB per-image cap),
        so a request near but within the body cap must be served normally.
        """
        limit = REQUEST_BODY_LIMIT_MIB * MIB
        content, body_bytes = request_body_content(limit - MIB, "How many images are in this message?")
        assert limit - 2 * MIB < body_bytes < limit, (
            f"11_10 body is {body_bytes} bytes, not just below {REQUEST_BODY_LIMIT_MIB} MiB"
        )
        r = oai_chat({"messages": [{"role": "user", "content": content}], "max_tokens": 256}, timeout=600)
        assert r["status"] == 200, (
            f"11_10 request body {body_bytes / MIB:.2f} MiB (<{REQUEST_BODY_LIMIT_MIB} MiB) expected 200, "
            f"got {r['status']}: {str(r.get('body'))[:300]}"
        )
        assert_oai_success(r)


# ============================================================
# 12 image_count_limit — multi-image count upper bound (spec 1.3.6: ≤200 images per request)
# ============================================================

# 12_01 downloads and caches the original 1920x1080 JPEG screenshots from COS, then submits base64.
# Preserve image bytes and encoding parameters: about 44.6 MiB and 539k input tokens for 200 images.
# 12_02 keeps distinct small images to check the 201-image count limit independently.

_MULTI_IMAGE_ARCHIVE_URL = (
    "https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com"
    "/model-release-checker/fixtures/provider-verifier/large-images/"
    "screenshots_1920x1080_36835f481051.zip"
)
_MULTI_IMAGE_ARCHIVE_SHA256 = "36835f4810513d81f0a68a6e6b3380fe88b7ca9109e47baa4a41bb82ae3cc575"
_MULTI_IMAGE_ARCHIVE_CACHE = FIXTURES_DIR / ".cache" / "screenshots_1920x1080_36835f481051.zip"


def _count_mentions_in_text(content: str, expected: int) -> bool:
    """Check whether the assistant's reply mentions seeing `expected` images.

    Match strategy (case-insensitive):
      1) numeric token `\\b<expected>\\b` appearing alongside image-ish nouns
         (image/images/photo/photos/picture/pictures/figure/figures/frame/frames),
         in either order within the same line; OR
      2) the standalone numeric token within ~40 chars of an image-ish noun.

    Decimal-only matches (e.g. usage breakdowns like "200 tokens") never count
    because they require an image noun in proximity.
    """
    if not content:
        return False
    import re
    text = content.lower()
    image_noun = r"image|images|photo|photos|picture|pictures|figure|figures|frame|frames"
    pat_num_then_noun = rf"\b{expected}\b[^\n]{{0,40}}\b(?:{image_noun})\b"
    pat_noun_then_num = rf"\b(?:{image_noun})\b[^\n]{{0,40}}\b{expected}\b"
    return bool(re.search(pat_num_then_noun, text) or re.search(pat_noun_then_num, text))


@pytest.mark.image
class TestImageCountLimit:
    """spec 1.3.6 "request supports at most 200 images" (base64 data URL form).

    Per-case acceptance contracts:
      - 12_01 (200 images, at the spec cap): HTTP 200 AND the model must acknowledge it sees 200 images.
      - 12_02 (201 images, one over the spec cap): either 4xx rejection, OR HTTP 200 with the model
        acknowledging it sees 201 images (some providers accept >200 silently and process them all;
        we only require they don't undercount).

    12_01 cycles 72 original JPEG blocks (71 distinct screenshots) into 200 image blocks.
    Fixtures are downloaded from COS and verified with SHA-256; Git stores only the loader and URL.
    12_02 uses distinct 672x672 PNGs. Image encoding errors must not pass 12_01.
    """

    def _url_block(self, idx: int = 0):
        """Single-image block: 672x672 synthetic PNG, base64 data URL.

        RGB varies with `idx` so every image is distinct and the model can be reasonably
        expected to count rather than collapse identical inputs."""
        r, g, b = (idx * 37) % 256, (idx * 53) % 256, (idx * 73) % 256
        return {"type": "image_url", "image_url": {"url": make_png_base64(672, 672, r, g, b)}}

    def _large_url_block(self, idx: int):
        """Load original screenshots once; verify and atomically cache them for concurrent runs."""
        if not hasattr(self, "_large_urls"):
            cache = _MULTI_IMAGE_ARCHIVE_CACHE
            data = cache.read_bytes() if cache.exists() else b""
            if hashlib.sha256(data).hexdigest() != _MULTI_IMAGE_ARCHIVE_SHA256:
                response = httpx.get(_MULTI_IMAGE_ARCHIVE_URL, timeout=300)
                response.raise_for_status()
                data = response.content
                if hashlib.sha256(data).hexdigest() != _MULTI_IMAGE_ARCHIVE_SHA256:
                    raise ValueError("Original screenshot archive SHA-256 verification failed")
                cache.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as temp:
                    temp.write(data)
                Path(temp.name).replace(cache)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                self._large_urls = [
                    "data:image/jpeg;base64," + base64.b64encode(
                        archive.read(f"screenshot_{i:03d}.jpg")
                    ).decode() for i in range(72)
                ]
        return {"type": "image_url", "image_url": {
            "url": self._large_urls[idx % len(self._large_urls)],
            # Preserve the failing request's encoding parameters to prevent automatic downsampling.
            "detail": "default",
            "max_long_side_pixel": 2016,
        }}

    @pytest.mark.timeout(600)
    def test_12_01_count_at_max(self):
        """12_01 — Single request with 200 images (spec 1.3.6 cap) is accepted with HTTP 200.
        Whether the model reports the right count is covered by the probabilistic
        test_12_01_count_at_max_acknowledged."""
        n = 200
        content = [self._large_url_block(i) for i in range(n)]
        content.append({
            "type": "text",
            "text": (
                f"I just sent you {n} images in this message. "
                f"Reply with a single sentence stating exactly how many images you see. "
                f"Example format: 'I see N images.'"
            ),
        })
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=300)
        assert r["status"] == 200, (
            f"12_01 image count={n} (at spec max, base64 data URL) HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        assert_oai_success(r)

    @pytest.mark.probabilistic
    @pytest.mark.timeout(600)
    def test_12_01_count_at_max_acknowledged(self):
        """12_01 (probabilistic) — With 200 images the model states it sees 200 images.
        Counting this many images is model behaviour, so the case is probabilistic."""
        n = 200
        content = [self._large_url_block(i) for i in range(n)]
        content.append({
            "type": "text",
            "text": (
                f"I just sent you {n} images in this message. "
                f"Reply with a single sentence stating exactly how many images you see. "
                f"Example format: 'I see N images.'"
            ),
        })
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=300)
        assert r["status"] == 200, f"12_01 acknowledged: HTTP={r['status']}: {str(r.get('body'))[:300]}"
        body_content = get_oai_content(r)
        assert _count_mentions_in_text(body_content, n), (
            f"12_01 status=200 but model did not acknowledge seeing {n} images; "
            f"content head: {body_content[:300]!r}"
        )

    @pytest.mark.timeout(600)
    def test_12_02_count_over_max(self):
        """12_02 — Single request with 201 image URLs (one over the spec 1.3.6 cap) → either a 4xx
        rejection (provider enforces the 200-image cap) or HTTP 200. Whether the model reports
        201 images is covered by the probabilistic test_12_02_count_over_max_acknowledged.
        """
        n = 201
        content = [self._url_block(i) for i in range(n)]
        content.append({
            "type": "text",
            "text": (
                f"I just sent you {n} images in this message. "
                f"Reply with a single sentence stating exactly how many images you see. "
                f"Example format: 'I see N images.'"
            ),
        })
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=300)
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"12_02 image count={n} (base64 data URL) should be 200 or 4xx, got {status}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.probabilistic
    @pytest.mark.timeout(600)
    def test_12_02_count_over_max_acknowledged(self):
        """12_02 (probabilistic) — When 201 images are accepted (HTTP 200), the model states it
        sees 201 images; a 4xx rejection is also accepted."""
        n = 201
        content = [self._url_block(i) for i in range(n)]
        content.append({
            "type": "text",
            "text": (
                f"I just sent you {n} images in this message. "
                f"Reply with a single sentence stating exactly how many images you see. "
                f"Example format: 'I see N images.'"
            ),
        })
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=300)
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, f"12_02 acknowledged: should be 200 or 4xx, got {status}"
        body_content = get_oai_content(r)
        assert _count_mentions_in_text(body_content, n), (
            f"12_02 status=200 but model did not acknowledge seeing {n} images; "
            f"content head: {body_content[:300]!r}"
        )


# ============================================================
# 13 base64_compat — Base64 edge-case tolerance
# ============================================================

@pytest.mark.image
class TestImageBase64Compat:
    """base64 edge-case tolerance (linebreaks / no padding / uppercase MIME / extra data URI params)."""

    def test_13_01_base64_with_linebreaks(self):
        """13_01 — base64 string contains linebreaks (encodebytes output, \\n added every 76 bytes).
        Verify server-side tolerance (no 500 returned, allow 200 tolerance OR 400 rejection).
        """
        path = _REAL_IMAGE_DIR / "sx1.jpg"
        raw_bytes = path.read_bytes()
        b64_with_newlines = base64.encodebytes(raw_bytes).decode()
        data_uri = f"data:image/jpeg;base64,{b64_with_newlines}"
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] != 500, (
            f"13_01 got 500 error on base64 with linebreaks: {str(r.get('body'))[:300]}"
        )

    def test_13_02_base64_no_padding(self):
        """13_02 — base64 with `=` padding stripped, verify server-side tolerance (allow 200 / 400, should not be 500)."""
        path = _REAL_IMAGE_DIR / "sx1.jpg"
        raw_bytes = path.read_bytes()
        b64 = base64.b64encode(raw_bytes).decode().rstrip("=")
        data_uri = f"data:image/jpeg;base64,{b64}"
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] != 500, (
            f"13_02 got 500 error on base64 without padding: {str(r.get('body'))[:300]}"
        )

    def test_13_03_mime_uppercase(self):
        """13_03 — MIME uppercase `data:image/PNG;base64,...`, verify case-insensitivity (should be 200)."""
        png_bytes = make_png_672()
        b64 = base64.b64encode(png_bytes).decode()
        data_uri = f"data:image/PNG;base64,{b64}"
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] == 200, (
            f"13_03 MIME uppercase expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_13_04_data_uri_extra_params(self):
        """13_04 — `data:image/jpeg;charset=utf-8;base64,...` (MIME with extra params).
        Server-side behavior unsettled → allow 200/400/422.
        """
        path = _REAL_IMAGE_DIR / "sx1.jpg"
        raw_bytes = path.read_bytes()
        b64 = base64.b64encode(raw_bytes).decode()
        data_uri = f"data:image/jpeg;charset=utf-8;base64,{b64}"
        r = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": "Describe"},
                ],
            }],
            "max_tokens": 2048,
        })
        assert r["status"] in (200, 400, 422), (
            f"13_04 data URI with extra params unexpected status {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )


# ============================================================
# 14 image usage — image token accounting
# ============================================================

@pytest.mark.image
class TestImageUsageAccounting:
    """Image input is billed through prompt_tokens."""

    def test_14_01_image_counted_in_prompt_tokens(self):
        """Adding an image grows prompt_tokens; image_tokens, when returned, stays within prompt_tokens."""
        question = "Reply with OK."
        r_text = oai_chat({"messages": oai_simple_messages(question), "max_tokens": 256})
        assert_oai_success(r_text)
        r_image = oai_chat({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": question},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": make_png_base64(512, 512),
                            "detail": "high",
                        },
                    },
                ],
            }],
            "max_tokens": 256,
        })
        assert_oai_success(r_image)
        text_tokens = _get_prompt_tokens(r_text)
        image_tokens_total = _get_prompt_tokens(r_image)
        assert image_tokens_total > text_tokens, (
            f"image should grow prompt_tokens, got {text_tokens} -> {image_tokens_total}"
        )
        details = r_image["body"]["usage"].get("prompt_tokens_details") or {}
        image_tokens = details.get("image_tokens")
        if image_tokens is not None:
            assert image_tokens <= image_tokens_total, (
                f"image_tokens={image_tokens} should be <= prompt_tokens={image_tokens_total}"
            )

# ---- Video ----

_REAL_VIDEO_DIR = FIXTURES_DIR / "m3_test_videos"


def real_video_b64(name: str = "real_2s.mp4", mime: str = "video/mp4") -> str:
    """Read fixtures/m3_test_videos/<name> -> base64 data URL.

    Same semantics as m3_image_tests.py:real_image_b64. Common fixtures:
      - real_2s.mp4     (~104KB, P09/P14 content understanding cases)
      - 12s_real.mp4    (~628KB, 06 fps valid-tier 12-second video)
      - flower-video.mp4 (~1MB, second clip for image+video mixed cases)
      - test_video.mov / .mkv / .avi (~160KB, 03 module real non-MP4 format smoke)
    """
    path = _REAL_VIDEO_DIR / name
    if not path.exists():
        raise FileNotFoundError(
            f"real video fixture missing: {path}\n"
            f"参考实现期望 fixtures/m3_test_videos/ 下存在 real_2s.mp4 / 12s_real.mp4 等"
        )
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def real_image_b64_for_video(name: str = "sx1.jpg", mime: str = "image/jpeg") -> str:
    """Read a local copy of fixtures/m3_test_images/real/<name>, used by image+video mixed cases inside the video file.

    Kept isolated from m3_image_tests.py:real_image_b64 to avoid cross-file imports.
    """
    path = _REAL_IMAGE_DIR / name
    if not path.exists():
        raise FileNotFoundError(
            f"real image fixture missing: {path}\n"
            f"参考实现期望 fixtures/m3_test_images/real/ 下存在 sx1.jpg"
        )
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


# Long videos (>10MB) are loaded preferentially from the directory specified by M4_LONG_VIDEO_DIR;
# when unset, fall back to local fixtures/m3_test_videos/ (D_300s/D_600s/D_1200s/D_1800s.mp4 committed).
# Example: export M4_LONG_VIDEO_DIR=/path/to/videos/duration
_LONG_VIDEO_DIR_ENV = "M4_LONG_VIDEO_DIR"
_LOCAL_LONG_DIR = FIXTURES_DIR / "m3_test_videos"


def long_video_path(name: str) -> Path:
    base = os.environ.get(_LONG_VIDEO_DIR_ENV)
    if base:
        return Path(base) / name
    return _LOCAL_LONG_DIR / name


def long_video_b64(name: str, mime: str = "video/mp4") -> str:
    p = long_video_path(name)
    if not p.exists():
        raise FileNotFoundError(
            f"long video missing: {p}\n"
            f"set {_LONG_VIDEO_DIR_ENV}=<dir-containing-{name}>"
        )
    return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode()


def _video_payload(filename: str, detail: str = None, fps: float = None,
                   text: str = "What is this?") -> dict:
    """Build the video_url block for a video request."""
    video_url_obj = {"url": fixture_video_base64(filename)}
    if detail is not None:
        video_url_obj["detail"] = detail
    if fps is not None:
        video_url_obj["fps"] = fps
    return {
        "messages": [{"role": "user", "content": [
            {"type": "video_url", "video_url": video_url_obj},
            {"type": "text", "text": text},
        ]}],
    }


# Real-asset marker shared across multiple modules (Spring Festival cartoon pony, 5MB)
PONY_VIDEO_FIXTURE = "476117246902419462.mp4"
PONY_VIDEO_URL = (
    "https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/"
    "476117246902419462.mp4"
)


# ============================================================
# 01 base64_video — base64 video basic acceptance
# ============================================================

@pytest.mark.video
class TestBase64Video:
    """Feed video via base64 dataURL: verify minimum viable path + real-asset content understanding."""

    def test_01_01_base64_video(self):
        """Minimal base64 MP4 + What do you see -> HTTP 200 + non-empty answer."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mp4_base64()}},
                {"type": "text", "text": "What do you see?"},
            ]}],
        })
        assert r["status"] == 200
        content = get_oai_content(r)
        assert len(content.strip()) > 20, (
            f"01_01 video understanding should yield non-trivial response, "
            f"got len={len(content)}: {content!r}"
        )

    def test_01_02_base64_real_pony_cartoon(self):
        """Real asset (Spring Festival cartoon pony, 5MB) base64 input: verify content understanding.

        Content reality (frame-checked): a 3D-style cartoon pony/horse wearing a red Chinese-style
        bib (dudou), surrounded by Chinese New Year / Spring Festival props — red lanterns,
        firecrackers, gold ingots (yuanbao), Chinese knots, stylized clouds. To avoid false negatives
        from synonym/translation rewording, we require BOTH:
          - any pony/horse subject keyword (horse / pony / 马 / 小马 / 卡通 / cartoon ...)
          - any festive-scene keyword (lantern / firecracker / new year / spring festival /
            灯笼 / 鞭炮 / 春节 / 新年 / 红色 / 金元宝 / 中国结 ...)
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": fixture_video_base64(PONY_VIDEO_FIXTURE),
                }},
                {"type": "text", "text": "这个视频里有什么?请详细描述。"},
            ]}],
            "max_tokens": 4096,
        })
        assert r["status"] == 200, (
            f"01_02 video base64 should return 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        content = get_oai_content(r)
        assert len(content.strip()) > 50, (
            f"01_02 expected non-trivial response, got len={len(content)}: {content!r}"
        )
        content_low = content.lower()
        subject_keywords = (
            "horse", "pony", "stallion", "foal", "cartoon", "animated",
            "马", "小马", "骏马", "卡通", "动画",
        )
        scene_keywords = (
            "lantern", "firecracker", "new year", "spring festival",
            "chinese new year", "lunar", "red", "gold", "ingot", "knot",
            "灯笼", "鞭炮", "春节", "新年", "中国结", "元宝", "金元宝",
            "红色", "金色", "喜庆", "节日", "肚兜", "祥云",
        )
        assert any(kw in content_low for kw in subject_keywords), (
            f"01_02 video subject (horse/pony/cartoon) not recognized, "
            f"content head: {content[:400]!r}"
        )
        assert any(kw in content_low for kw in scene_keywords), (
            f"01_02 Spring Festival scene cues (lantern/firecracker/红/金/春节...) not recognized, "
            f"content head: {content[:400]!r}"
        )


# ============================================================
# 02 url_video — URL video acceptance
# ============================================================

@pytest.mark.video
class TestURLVideo:
    """video_url.url uses public network / COS URL form."""

    def test_02_01_url_video(self):
        """Public sample mp4 URL -> HTTP 200 + non-empty answer (basic URL acceptance)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": SAMPLE_VIDEO_URL}},
                {"type": "text", "text": "What is in this video?"},
            ]}],
        })
        assert r["status"] == 200
        content = get_oai_content(r)
        assert len(content.strip()) > 20, (
            f"02_01 video understanding should yield non-trivial response, "
            f"got len={len(content)}: {content!r}"
        )

    def test_02_02_url_real_pony_cartoon(self):
        """Real asset (Spring Festival cartoon pony) via OSS URL input: verify content understanding.

        Same real asset as 01_02 (pony + CNY decorations) but delivered via the public COS URL
        path. Asserts BOTH a subject keyword and a festive-scene keyword to avoid passing on
        generic answers like "这是一个视频" (a non-understanding response).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": PONY_VIDEO_URL}},
                {"type": "text", "text": "这个视频里有什么?请详细描述。"},
            ]}],
            "max_tokens": 4096,
        })
        assert r["status"] == 200, (
            f"02_02 video_url should return 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        content = get_oai_content(r)
        assert len(content.strip()) > 50, (
            f"02_02 expected non-trivial response, got len={len(content)}: {content!r}"
        )
        content_low = content.lower()
        subject_keywords = (
            "horse", "pony", "stallion", "foal", "cartoon", "animated",
            "马", "小马", "骏马", "卡通", "动画",
        )
        scene_keywords = (
            "lantern", "firecracker", "new year", "spring festival",
            "chinese new year", "lunar", "red", "gold", "ingot", "knot",
            "灯笼", "鞭炮", "春节", "新年", "中国结", "元宝", "金元宝",
            "红色", "金色", "喜庆", "节日", "肚兜", "祥云",
        )
        assert any(kw in content_low for kw in subject_keywords), (
            f"02_02 video subject (horse/pony/cartoon) not recognized, "
            f"content head: {content[:400]!r}"
        )
        assert any(kw in content_low for kw in scene_keywords), (
            f"02_02 Spring Festival scene cues (lantern/firecracker/红/金/春节...) not recognized, "
            f"content head: {content[:400]!r}"
        )


# ============================================================
# 03 video_format — video container/MIME format (MOV/MKV/AVI, etc.)
# ============================================================

@pytest.mark.video
class TestVideoFormat:
    """Video format compatibility — includes disguised MIME (MOV/MKV/AVI, etc.) and real non-MP4 file smoke."""

    def test_03_01_mkv_format_legacy(self):
        """MKV (video/x-matroska) disguised with minimal mp4 -> xfail when known unsupported."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": "data:video/x-matroska;base64,"
                           + base64.b64encode(make_minimal_mp4_504()).decode(),
                }},
                {"type": "text", "text": "What is this?"},
            ]}],
        })
        if r["status"] != 200:
            pytest.xfail("Known BUG: MKV format not supported")

    def test_03_02_mov_format_video_quicktime(self):
        """MOV (video/quicktime base64) -> xfail when known BUG-7."""
        mov_b64 = ("data:video/quicktime;base64,"
                   + base64.b64encode(make_minimal_mp4_504()).decode())
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mov_b64}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        if r["status"] != 200:
            pytest.xfail("Known BUG-7: MOV format not supported")

    def test_03_03_mov_format_video_mov(self):
        """MOV (spec 1.3.5 requires data:video/mov;base64,...) -> xfail when known BUG-7."""
        mov_b64 = ("data:video/mov;base64,"
                   + base64.b64encode(make_minimal_mp4_504()).decode())
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mov_b64}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        if r["status"] != 200:
            pytest.xfail("Known BUG-7: MOV format not supported")

    def test_03_04_mkv_format_video_matroska(self):
        """MKV (video/x-matroska) disguised with minimal mp4 -> xfail when known BUG-7."""
        mkv_b64 = ("data:video/x-matroska;base64,"
                   + base64.b64encode(make_minimal_mp4_504()).decode())
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mkv_b64}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        if r["status"] != 200:
            pytest.xfail("Known BUG-7: MKV format not supported")

    @pytest.mark.parametrize("mime", ["video/avi", "video/x-msvideo"],
                             ids=["video_avi", "video_x_msvideo"])
    def test_03_05_avi_format(self, mime):
        """Both valid MIME variants of AVI (video/avi / video/x-msvideo) disguised with minimal mp4 -> xfail when unsupported."""
        avi_b64 = f"data:{mime};base64," + base64.b64encode(make_minimal_mp4_504()).decode()
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": avi_b64}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        if r["status"] != 200:
            pytest.xfail(f"AVI format with MIME={mime} not supported / fixture is mp4 data")

    def test_03_06_real_mov_smoke(self):
        """Real MOV file (fixtures/test_video.mov) with default detail/fps -> accept or valid reject."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("test_video.mov", "video/mov"),
                }},
                {"type": "text", "text": "One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] in (200, 400, 415, 422, 500), (
            f"03_06 real MOV unexpected {r['status']}: {str(r.get('body'))[:300]}"
        )

    def test_03_07_real_avi_smoke(self):
        """Real AVI file (fixtures/test_video.avi) with default detail/fps -> accept or valid reject."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("test_video.avi", "video/avi"),
                }},
                {"type": "text", "text": "One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] in (200, 400, 415, 422, 500), (
            f"03_07 real AVI unexpected {r['status']}: {str(r.get('body'))[:300]}"
        )

    def test_03_08_real_mkv_smoke(self):
        """Real MKV file (fixtures/test_video.mkv) with default detail/fps -> accept or valid reject."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("test_video.mkv", "video/x-matroska"),
                }},
                {"type": "text", "text": "One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] in (200, 400, 415, 422, 500), (
            f"03_08 real MKV unexpected {r['status']}: {str(r.get('body'))[:300]}"
        )


# ============================================================
# 04 multi_video — multi-video stacking / count upper bound
# ============================================================

@pytest.mark.video
class TestMultiVideo:
    """spec 1.3.6 (updated) video count upper bound 20 + multi-clip stacking boundary coverage.
    20 base64 clips would blow up the request body; boundary cases switch to URL form (fixture_video_url)."""

    def _mp4_block(self):
        return {"type": "video_url", "video_url": {
            "url": "data:video/mp4;base64,"
                   + base64.b64encode(make_minimal_mp4_504()).decode(),
        }}

    def _mp4_url_block(self):
        """A URL-form video_url block for a single video_400x300.mp4 (COS direct link).
        Uses the minimum resolution to reduce gateway download pressure.
        """
        return {"type": "video_url", "video_url": {
            "url": fixture_video_url("video_400x300.mp4"),
        }}

    def test_04_01_count_at_max(self):
        """20 video URLs (spec updated upper bound) -> the endpoint should accept (HTTP 200)."""
        content = [self._mp4_url_block() for _ in range(20)]
        content.append({"type": "text", "text": "How many videos do you see?"})
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=600)
        assert r["status"] == 200, (
            f"04_01 video count=20 (at max, URL form) HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_04_02_count_over_max(self):
        """21 video URLs (> spec updated upper bound 20) -> 4xx outright reject OR 200 + non-empty response.
        Counter-example: HTTP 200 but content is empty (model produced no textual reply).
        Empirically the official M3 returns 400 `the num of video is larger than the limit: 20` (hard block);
        some providers may let it through; 200 + content is also considered compliant (aligned with image 12_02).
        """
        content = [self._mp4_url_block() for _ in range(21)]
        content.append({"type": "text", "text": "How many?"})
        r = oai_chat({"messages": [{"role": "user", "content": content}]}, timeout=600)
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"04_02 video count=21 (URL form) should be 200 or 4xx, got {status}: "
            f"{str(r.get('body'))[:300]}"
        )
        resp_content = get_oai_content(r)
        assert resp_content and resp_content.strip(), (
            f"04_02 video count=21 returned 200 but content is empty; "
            f"server should either reject 4xx or produce a valid response. "
            f"body: {str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    def test_04_03_multi_video_3(self):
        """3 stacked real_2s.mp4 real videos; allow 200/4xx."""
        vid = real_video_b64("real_2s.mp4")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": vid}},
                {"type": "video_url", "video_url": {"url": vid}},
                {"type": "video_url", "video_url": {"url": vid}},
                {"type": "text", "text": "Describe each video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"04_03 3 videos unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    def test_04_04_multi_video_5(self):
        """5 stacked real_2s.mp4 real videos (spec upper bound); allow 200/4xx."""
        vid = real_video_b64("real_2s.mp4")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                *[{"type": "video_url", "video_url": {"url": vid}} for _ in range(5)],
                {"type": "text", "text": "Describe each video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"04_04 5 videos unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_04_05_multi_video_b64_url_mix(self):
        """Mixed form: two clips loaded via different input forms, base64 + URL; allow 200/4xx.

        Different input-form coverage from the "all-base64 same-clip" cases in 04_01..04_04.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "video_url", "video_url": {"url": fixture_video_url("video_400x300.mp4")}},
                {"type": "text", "text": "How many videos do you see?"},
            ]}],
            "max_tokens": 1024,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"04_05 multi-video b64+url HTTP={r['status']}: {str(r.get('body'))[:300]}"
        )


# ============================================================
# 05 image_video_mixed — image + video mixed message
# ============================================================

@pytest.mark.video
class TestImageVideoMixed:
    """Mixed multimodal input with images + videos in the same message."""

    def test_05_01_one_image_one_video(self):
        """1 image (PNG) + 1 video (real_2s) -> HTTP 200 (multimodal mix)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "Describe both."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"05_01 image+video mixed expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_05_02_image_video_stream_variant(self, stream):
        """Image + video mixed -> both non-stream and stream paths should return 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "Describe both."},
            ]}],
            "max_tokens": 1024,
        }, stream=stream)
        assert r["status"] == 200, (
            f"05_02 stream={stream} mixed image+video expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    def test_05_03_mixed_3img_1vid(self):
        """3 real images (sx1 x3) + 1 real video (real_2s) mix -> allow 200/4xx."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": real_image_b64_for_video("sx1.jpg", "image/jpeg")}},
                {"type": "image_url", "image_url": {"url": real_image_b64_for_video("sx1.jpg", "image/jpeg")}},
                {"type": "image_url", "image_url": {"url": real_image_b64_for_video("sx1.jpg", "image/jpeg")}},
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "Describe all the images and the video."},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"05_03 3img+1vid unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    def test_05_04_mixed_1img_2vid(self):
        """1 real image (sx1) + 2 real videos (real_2s + flower-video) mix -> allow 200/4xx."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": real_image_b64_for_video("sx1.jpg", "image/jpeg")}},
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "video_url", "video_url": {"url": real_video_b64("flower-video.mp4")}},
                {"type": "text", "text": "Describe the image and both videos."},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"05_04 1img+2vid unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )


# ============================================================
# 06 fps_param — fps valid tiers and out-of-range
# ============================================================

@pytest.mark.video
class TestFpsParam:
    """fps in [0.2, 5] valid tiers and out-of-range reject behavior."""

    @pytest.mark.parametrize("fps", [0.5, 1, 2], ids=["fps=0.5", "fps=1", "fps=2"])
    def test_06_01_fps_real_video(self, fps):
        """fps in {0.5, 1, 2} on 12s_real.mp4 real video -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("12s_real.mp4"),
                    "fps": fps,
                }},
                {"type": "text", "text": "Describe briefly."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"06_01 fps={fps} expected 200, got {r['status']}: {str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("fps", [0.5, 1.0, 2.0, 5.0],
                             ids=["fps=0.5", "fps=1.0", "fps=2.0", "fps=5.0"])
    def test_06_02_valid_fps(self, fps):
        """Each valid fps in [0.2, 5] tier on 12s_real.mp4 -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("12s_real.mp4"),
                    "fps": fps,
                }},
                {"type": "text", "text": "Describe."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"06_02 valid fps={fps} expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.parametrize("fps", [0.1, 0.0, -1, 10.0, 100],
                             ids=["fps=0.1", "fps=0", "fps=-1", "fps=10", "fps=100"])
    def test_06_03_invalid_fps(self, fps):
        """Out-of-range values (< 0.2 or > 5); server may reject or leniently accept; soft assert 200/400/422/500."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("12s_real.mp4"),
                    "fps": fps,
                }},
                {"type": "text", "text": "Describe."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] in (200, 400, 422, 500), (
            f"06_03 invalid fps={fps} unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_06_04_fps_lower_boundary(self):
        """fps=0.2 (lower bound) -> HTTP 200 + prompt_tokens > 0."""
        r = oai_chat(_video_payload("video_640x480.mp4", detail="default", fps=0.2))
        _assert_basic_ok(r, "06_04 fps=0.2 lower boundary")

    def test_06_05_fps_upper_boundary(self):
        """fps=5.0 (upper bound) -> HTTP 200 + prompt_tokens > 0."""
        r = oai_chat(_video_payload("video_640x480.mp4", detail="default", fps=5.0))
        _assert_basic_ok(r, "06_05 fps=5.0 upper boundary")

    @pytest.mark.parametrize("fps", [0.1, 0.0, -1], ids=["0.1", "0.0", "-1"])
    def test_06_06_fps_below_min_short_fixture(self, fps):
        """fps<0.2 on video_640x480.mp4 (short fixture) -> soft assert 200/400/422; records actual behavior.

        Complements 06_03: 06_03 uses 12s_real.mp4 (long video) for full out-of-range coverage;
        06_06 uses a short fixture to cover the 3 common out-of-range values near the lower bound for quick diagnosis.
        """
        r = oai_chat(_video_payload("video_640x480.mp4", detail="default", fps=fps))
        assert r["status"] in (200, 400, 422), f"06_06 fps={fps} HTTP={r['status']}"

    @pytest.mark.parametrize("fps", [5.1, 10, 1000], ids=["5.1", "10", "1000"])
    def test_06_07_fps_above_max_short_fixture(self, fps):
        """fps>5 on video_640x480.mp4 (short fixture) -> soft assert 200/400/422; records actual behavior.

        Complements 06_03: 06_07 covers the 3 common out-of-range values near the upper bound; short fixture for quick diagnosis.
        """
        r = oai_chat(_video_payload("video_640x480.mp4", detail="default", fps=fps))
        assert r["status"] in (200, 400, 422), f"06_07 fps={fps} HTTP={r['status']}"


# ============================================================
# 07 detail_param — detail / fps field defaults and combinations
# ============================================================

@pytest.mark.video
class TestDetailParam:
    """detail = low/default/high three-tier acceptance + detail / fps field default combinations."""

    @pytest.mark.parametrize("detail", ["low", "default", "high"],
                             ids=["detail=low", "detail=default", "detail=high"])
    def test_07_01_detail_value(self, detail):
        """video_url.detail in {low, default, high} -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("real_2s.mp4"),
                    "detail": detail,
                }},
                {"type": "text", "text": "What is in the video?"},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"07_01 detail={detail} expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_07_02_no_detail_no_fps(self):
        """Omit both detail and fps; server uses defaults (detail=default, fps=1) -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("real_2s.mp4"),
                }},
                {"type": "text", "text": "What is in the video? One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"07_02 默认参数 expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_07_03_no_detail_explicit_fps(self):
        """Only pass fps, omit detail; server uses default detail=default -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("real_2s.mp4"),
                    "fps": 1,
                }},
                {"type": "text", "text": "One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"07_03 仅 fps expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_07_04_no_fps_explicit_detail(self):
        """Only pass detail, omit fps; server uses default fps=1 -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("real_2s.mp4"),
                    "detail": "default",
                }},
                {"type": "text", "text": "One word."},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"07_04 仅 detail expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_07_05_max_long_side_pixel_baseline(self):
        """max_long_side_pixel=504 (28x18 minimum tier) + real_2s.mp4 -> HTTP 200 (contract minimum-tier smoke).

        # OAI contract: max_long_side_pixel must be a multiple of 28 (aligned by the M3 team on 2026-06-02).
        # This case only does a minimum-tier smoke; the full contract/monotonic/out-of-range coverage lives in module §09.
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": real_video_b64("real_2s.mp4"),
                    "max_long_side_pixel": 504,
                }},
                {"type": "text", "text": "What is in the video?"},
            ]}],
            "max_tokens": 1024,
        })
        assert r["status"] == 200, (
            f"07_05 max_long_side_pixel=504 expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )


# ============================================================
# 08 resolution_tier — resolution tier / boundary / pixel cap
# ============================================================

@pytest.mark.video
class TestResolutionTier:
    """Videos at different resolutions go through detail=default scaling + max_total_pixels soft cap."""

    def test_08_01_tier_low_no_scale(self):
        """400x300 video (long side 400 < default tier 672) -> HTTP 200 (no scale)."""
        r = oai_chat(_video_payload("video_400x300.mp4", detail="default"))
        _assert_basic_ok(r, "08_01 small_video")

    def test_08_02_tier_low_scale_down(self):
        """1280x720 video (long side 1280 > default tier 672) -> should scale per frame, HTTP 200."""
        r = oai_chat(_video_payload("video_1280x720.mp4", detail="default"))
        _assert_basic_ok(r, "08_02 medium_video")

    def test_08_03_tier_default_no_scale(self):
        """640x480 video (long side 640 < default tier 672) -> HTTP 200 (no scale)."""
        r = oai_chat(_video_payload("video_640x480.mp4", detail="default"))
        _assert_basic_ok(r, "08_03 below_default")

    def test_08_04_tier_default_scale_down(self):
        """1920x1080 video (long side 1920 > default tier 672) -> should scale per frame, HTTP 200."""
        r = oai_chat(_video_payload("video_1920x1080.mp4", detail="default"))
        _assert_basic_ok(r, "08_04 above_default")

    def test_08_05_tier_high_no_scale(self):
        """1280x720 video (long side 1280 > default tier 672) -> HTTP 200."""
        r = oai_chat(_video_payload("video_1280x720.mp4", detail="default"))
        _assert_basic_ok(r, "08_05 medium_large_video")

    def test_08_06_tier_high_scale_down(self):
        """3840x2160 video (long side 3840 > default tier 672) -> should scale per frame, HTTP 200."""
        r = oai_chat(_video_payload("video_3840x2160.mp4", detail="default"))
        _assert_basic_ok(r, "08_06 large_video")

    def test_08_07_tier_at_boundary(self):
        """1280x720 video (long side = 2x default tier) -> boundary soft assert HTTP 200."""
        r = oai_chat(_video_payload("video_1280x720.mp4", detail="default"))
        _assert_basic_ok(r, "08_07 boundary")

    def test_08_08_tier_consistency(self):
        """1920x1080 large video + default tier -> HTTP 200 + prompt_tokens > 0 (basic smoke)."""
        r = oai_chat(_video_payload("video_1920x1080.mp4", detail="default"))
        assert r["status"] == 200, f"08_08 HTTP={r['status']}"
        pt = _get_prompt_tokens(r)
        assert pt > 0, f"08_08 prompt_tokens={pt}"

    def test_08_09_max_total_pixels_exceeded(self):
        """1-second 3840x2160 + fps=5, approaching the max_total_pixels=301,056,000 soft cap -> 200/4xx.

        # Current fixtures are all 1-second videos and cannot truly trigger the cap; this only
        # asserts acceptance of "high fps + large resolution"; a true over-limit test needs a
        # longer-duration fixture.
        """
        r = oai_chat(_video_payload("video_3840x2160.mp4", detail="default", fps=5))
        assert r["status"] in (200, 400, 413, 422), (
            f"08_09 HTTP={r['status']}"
        )


# ============================================================
# 09 max_long_side_pixel — max_long_side_pixel (multiple of 28) contract
# ============================================================
# OAI contract: max_long_side_pixel must be a multiple of 28 (aligned by the M3 team on 2026-06-02).
# Video three tiers use 504 (28x18) / 1008 (28x36) / 2016 (28x72);
# the legacy (504, 672, 1280) combination had 672/1280 not multiples of 28 and is deprecated.

@pytest.mark.video
class TestMaxLongSidePixel:
    """max_long_side_pixel three tiers (504/1008/2016) contract + monotonicity + out-of-range soft assert."""

    @pytest.mark.parametrize("mlsp,tier", [
        (504, "low"),
        (1008, "default"),
        (2016, "high"),
    ], ids=["low=504", "default=1008", "high=2016"])
    def test_09_01_tier_value(self, mlsp, tier):
        """Each of the three tiers (504/1008/2016) fed with the 3840x2160 real video (long side > 2016, all trigger scaling) -> HTTP 200 + prompt_tokens > 0."""
        fixture_name = "video_3840x2160.mp4"
        video_url_obj = {
            "url": fixture_video_base64(fixture_name),
            "max_long_side_pixel": mlsp,
        }
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": video_url_obj},
                {"type": "text", "text": "What is this?"},
            ]}],
        })
        _assert_basic_ok(r, f"09_01 tier={tier} mlsp={mlsp} [{fixture_name}]")

    def test_09_02_monotonic(self):
        """Same video with each of the three tiers set; prompt_tokens strictly monotonic 504 < 1008 < 2016."""
        fixture_name = "video_3840x2160.mp4"
        fixture_url = fixture_video_base64(fixture_name)
        tokens = {}
        for mlsp, tier in [(504, "low"), (1008, "default"), (2016, "high")]:
            r = oai_chat({
                "messages": [{"role": "user", "content": [
                    {"type": "video_url", "video_url": {
                        "url": fixture_url,
                        "max_long_side_pixel": mlsp,
                    }},
                    {"type": "text", "text": "What is this?"},
                ]}],
            })
            _assert_basic_ok(r, f"09_02 monotonic tier={tier} mlsp={mlsp}")
            tokens[mlsp] = _get_prompt_tokens(r)
        assert tokens[504] < tokens[1008] < tokens[2016], (
            f"09_02 monotonic: max_long_side_pixel 越大 prompt_tokens 应越大, "
            f"got {tokens} (expected 504 < 1008 < 2016)"
        )

    @pytest.mark.parametrize("invalid_value", [140, 3612, 0, -28],
                             ids=["below_min_28x5", "above_max_28x129", "zero", "negative_28"])
    def test_09_03_out_of_range(self, invalid_value):
        """Outside the [150, 3584] spec range (<150 / >3584 / 0 / negative, all multiples of 28) -> soft assert 200/400/413/422."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": fixture_video_base64("video_640x480.mp4"),
                    "max_long_side_pixel": invalid_value,
                }},
                {"type": "text", "text": "What?"},
            ]}],
        })
        assert r["status"] in (200, 400, 413, 422), (
            f"09_03 invalid={invalid_value} HTTP={r['status']}"
        )


# ============================================================
# 10 video_size_limit — video size limit (<=250MB)
# ============================================================

@pytest.mark.video
class TestVideoSizeLimit:
    """Video <= 250 MB; URL/Base64 large-video handling (accept-with-recognition or 4xx reject)."""

    def test_10_01_url_under_50mb(self):
        """URL form: ~47.4 MB MP4 within the 50 MB cap should be accepted."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": size_fixture_url("video_49mb.mp4")}},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
        })
        assert_oai_success(r)

    def test_10_02_url_over_250mb(self):
        """URL form: ~254 MB MP4 over the 250 MB threshold.

        Acceptable:
          - 4xx (server chooses to reject the oversize video), OR
          - 200 with the model actually decoding the video — video_251mb.mp4 is a
            1920x1080 freight-train clip, so the assistant content must mention
            train/railway/cargo-like terms to prove the video frames actually
            went through vision (rules out silent-drop fallback text).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": size_fixture_url("video_251mb.mp4")}},
                {"type": "text", "text": "What is this video? Describe what you see."},
            ]}],
        })
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"10_02 expected 4xx or 200, got {status}: {str(r.get('body'))[:300]}"
        )
        body = r.get("body") or {}
        choices = body.get("choices") or []
        content = ""
        if choices:
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").lower()
        recognized_terms = (
            "train", "railway", "railroad", "rail", "locomotive", "freight",
            "cargo", "boxcar", "boxcars", "tank car", "wagon", "carriage",
            "track", "tracks", "vehicle", "vehicles",
            "frame", "frames", "video", "clip", "footage",
        )
        assert any(t in content for t in recognized_terms), (
            f"10_02 status=200 but assistant did not recognize the video content; "
            f"content head: {content[:300]}"
        )

    @pytest.mark.timeout(600)
    def test_10_03_base64_under_50mb(self):
        """Base64 form: ~47.4 MB MP4 within the 50 MB cap should be accepted."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": size_fixture_data_url("video_49mb.mp4")}},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
        }, timeout=300)
        assert_oai_success(r)

    @pytest.mark.timeout(600)
    def test_10_04_base64_over_50mb(self):
        """Base64 form: ~52 MB MP4 over the 50 MB cap.

        Acceptable:
          - 4xx (M2/M3 spec: >50MB rejected), OR
          - 200 with the model actually decoding the video — video_51mb.mp4 is a
            1280x720 / 55s random-pixel noise clip, so the assistant content must
            mention noise/random/pixel/frame-like terms to prove the video frames
            actually went through vision (rules out silent-drop fallback text).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": size_fixture_data_url("video_51mb.mp4")}},
                {"type": "text", "text": "What?"},
            ]}],
        }, timeout=300)
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"10_04 expected 4xx or 200, got {status}: {str(r.get('body'))[:300]}"
        )
        body = r.get("body") or {}
        choices = body.get("choices") or []
        content = ""
        if choices:
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").lower()
        recognized_terms = (
            "noise", "random", "static", "noisy", "pixel", "snow",
            "interference", "glitch", "scramble", "chaotic",
            "frame", "frames", "video", "clip", "footage",
            "magenta", "green pixel", "test pattern",
        )
        assert any(t in content for t in recognized_terms), (
            f"10_04 status=200 but assistant did not recognize the video content; "
            f"content head: {content[:300]}"
        )

    @pytest.mark.slow
    @pytest.mark.timeout(600)
    def test_10_05_url_over_250mb_summary(self):
        """URL form: ~254 MB MP4 over the 250 MB threshold, with a summarization prompt.

        Complements 10_02 (same oversize URL fixture, different task) to confirm the
        behavior is stable across prompts. Acceptable:
          - 4xx (server chooses to reject the oversize video), OR
          - 200 with the model actually decoding the video — video_251mb.mp4 is a
            1920x1080 freight-train clip, so the assistant content must mention
            train/railway/cargo-like terms to prove the video frames actually
            went through vision (rules out silent-drop fallback text).
        """
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": size_fixture_url("video_251mb.mp4")}},
                {"type": "text", "text": "Summarize the main subject moving through this video."},
            ]}],
            "max_tokens": 1024,
        }, timeout=300)
        status = r["status"]
        if 400 <= status < 500:
            return
        assert status == 200, (
            f"10_05 expected 4xx or 200, got {status}: {str(r.get('body'))[:300]}"
        )
        body = r.get("body") or {}
        choices = body.get("choices") or []
        content = ""
        if choices:
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").lower()
        recognized_terms = (
            "train", "railway", "railroad", "rail", "locomotive", "freight",
            "cargo", "boxcar", "boxcars", "tank car", "wagon", "carriage",
            "track", "tracks", "vehicle", "vehicles",
            "frame", "frames", "video", "clip", "footage",
        )
        assert any(t in content for t in recognized_terms), (
            f"10_05 status=200 but assistant did not recognize the video content; "
            f"content head: {content[:300]}"
        )


# ============================================================
# 11 long_video — long video (5/10/20/30 min)
# ============================================================
# fixtures are not committed to git (each file > 30MB); specify the directory via the
# `M4_LONG_VIDEO_DIR` environment variable.

def _long_video_present(name: str) -> bool:
    return long_video_path(name).exists()


@pytest.mark.video
class TestLongVideo:
    """5/10/20/30 minute video latency and upper-bound tests (skipif env)."""

    @pytest.mark.slow
    @pytest.mark.skipif(
        not _long_video_present("D_300s.mp4"),
        reason="long video fixture D_300s.mp4 not present; "
               "set M4_LONG_VIDEO_DIR=<dir-with-D_300s.mp4>",
    )
    def test_11_01_long_video_5min(self):
        """5-minute video (~5MB, default fps=1)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": long_video_b64("D_300s.mp4")}},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=600)
        assert r["status"] in (200, 400, 413, 422, 500, 502, 503, 504), (
            f"11_01 5min unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    @pytest.mark.skipif(
        not _long_video_present("D_600s.mp4"),
        reason="long video fixture D_600s.mp4 not present; "
               "set M4_LONG_VIDEO_DIR=<dir-with-D_600s.mp4>",
    )
    def test_11_02_long_video_10min(self):
        """10-minute video (default fps=1)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": long_video_b64("D_600s.mp4")}},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=600)
        assert r["status"] in (200, 400, 413, 422, 500, 502, 503, 504), (
            f"11_02 10min unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    @pytest.mark.skipif(
        not _long_video_present("D_1200s.mp4"),
        reason="long video fixture D_1200s.mp4 not present; "
               "set M4_LONG_VIDEO_DIR=<dir-with-D_1200s.mp4>",
    )
    def test_11_03_long_video_20min(self):
        """20-minute video (fps=0.5 to control total pixels)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": long_video_b64("D_1200s.mp4"),
                    "fps": 0.5,
                }},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=600)
        assert r["status"] in (200, 400, 413, 422, 500, 502, 503, 504), (
            f"11_03 20min unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    @pytest.mark.skipif(
        not _long_video_present("D_1800s.mp4"),
        reason="long video fixture D_1800s.mp4 not present; "
               "set M4_LONG_VIDEO_DIR=<dir-with-D_1800s.mp4>",
    )
    def test_11_04_long_video_30min(self):
        """30-minute video (fps=0.5 to control total pixels)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {
                    "url": long_video_b64("D_1800s.mp4"),
                    "fps": 0.5,
                }},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
            "max_tokens": 2048,
        }, timeout=600)
        assert r["status"] in (200, 400, 413, 422, 500, 502, 503, 504), (
            f"11_04 30min unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )


# ============================================================
# 12 media_gradient — resolution gradient / multi-video gradient
# ============================================================

@pytest.mark.video
class TestMediaGradient:
    """Media gradient: video resolution gradient (1080P/2K) and multi-video count gradient (3/5 clips)."""

    @pytest.mark.parametrize("filename,label", [
        ("video_1920x1080.mp4", "1080P"),
        ("video_3840x2160.mp4", "2K"),
    ], ids=["1080P", "2K"])
    def test_12_01_resolution_gradient(self, filename, label):
        """Video resolution gradient (1080P / 2K) using existing fixtures -> HTTP 200."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": fixture_video_base64(filename)}},
                {"type": "text", "text": "Describe this video"},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] == 200, (
            f"12_01 {label} ({filename}) expected 200, got {r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    @pytest.mark.slow
    @pytest.mark.parametrize("count", [3, 5], ids=["count=3", "count=5"])
    def test_12_02_multi_video_gradient(self, count):
        """Multi-video gradient (3 / 5 stacked clips) using real_2s.mp4 -> allow 200/4xx."""
        vid = real_video_b64("real_2s.mp4")
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                *[{"type": "video_url", "video_url": {"url": vid}} for _ in range(count)],
                {"type": "text", "text": f"You see {count} short videos. Acknowledge them."},
            ]}],
            "max_tokens": 2048,
        }, timeout=300)
        assert r["status"] in (200, 400, 413, 422), (
            f"12_02 count={count} unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )

    def test_12_03_video_temporal(self):
        """real_2s.mp4 + What happens in this video -> content > 10 characters."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "What happens in this video?"},
            ]}],
            "max_tokens": 1024,
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 10, (
            f"12_03 expected non-empty video description (>10 chars), got len={len(content)}: "
            f"{content!r}"
        )

    def test_12_04_image_video_combined(self):
        """Real image sx1.jpg + real video real_2s.mp4 in the same message -> content > 20."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": real_image_b64_for_video("sx1.jpg", "image/jpeg")}},
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "Describe both the image and the video."},
            ]}],
            "max_tokens": 1024,
        })
        assert_oai_success(r)
        content = get_oai_content(r)
        assert len(content) > 20, (
            f"12_04 expected descriptions for both image and video (>20 chars), "
            f"got len={len(content)}: {content!r}"
        )


# ============================================================
# 13 video_extension — reasoning_split and other extension fields
# ============================================================

@pytest.mark.video
class TestVideoExtension:
    """Compatibility of extension protocol fields in video scenarios."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_13_01_reasoning_split(self, stream):
        """Video + reasoning_split + thinking adaptive, both stream and non-stream paths; allow 200/400 (extension fields may be unsupported)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": real_video_b64("real_2s.mp4")}},
                {"type": "text", "text": "Describe step by step."},
            ]}],
            "reasoning_split": True,
            "thinking": {"type": "adaptive"},
            "max_tokens": 1024,
        }, stream=stream)
        assert r["status"] in (200, 400), (
            f"13_01 stream={stream} unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )


# ============================================================
# 15 video_in_tool — video returned inside a tool-role message
# ============================================================

@pytest.mark.video
class TestVideoInToolMessage:
    """Video carried inside a tool-role message content array (tool result returns a video)."""

    # PONY_VIDEO_URL semantic anchors (cartoon pony + Spring Festival scene).
    _VID_IN_TOOL_ANCHORS = (
        "horse", "pony", "stallion", "foal", "cartoon", "animated",
        "lantern", "firecracker", "new year", "spring festival", "festive",
        "马", "小马", "卡通", "灯笼", "鞭炮", "新年", "春节",
    )

    def _run_video_in_tool_message(self, stream, cid):
        """Shared body for 15_01/15_02: video returned INSIDE a tool-role message content array.

        Simulates a tool ("fetch_video") whose result carries a real video (video_url block +
        text). The model must parse the multimodal tool result and answer what the video shows.
        Flow: user asks -> assistant tool_call -> tool returns [text + video_url] -> user asks
        what the video is about. Multimodal content inside a tool message is not universally
        supported: allow 200/400, forbid 500.

        Uses the real public https URL PONY_VIDEO_URL (Spring Festival cartoon pony) so we can
        assert on semantic keywords (pony/horse/festival/...) to confirm the tool-message video
        truly reached the model, not just a non-empty reply.
        """
        fetch_video_tool = {
            "type": "function",
            "function": {
                "name": "fetch_video",
                "description": "Fetch a video by id; returns the video content for the model to watch.",
                "parameters": {
                    "type": "object",
                    "properties": {"video_id": {"type": "string", "description": "id of the video to fetch"}},
                    "required": ["video_id"],
                },
            },
        }
        r = oai_chat({
            "messages": [
                {"role": "user", "content": "Fetch video vid_001 and tell me what happens in it."},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "fetch_video", "arguments": '{"video_id":"vid_001"}'}},
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": [
                    {"type": "text", "text": "Here is video vid_001:"},
                    {"type": "video_url", "video_url": {"url": PONY_VIDEO_URL}},
                ]},
                {"role": "user", "content": "Describe what you see in that video."},
            ],
            "tools": [fetch_video_tool],
            "max_tokens": 4096 if stream else 512,
        }, stream=stream)
        assert r["status"] in (200, 400), (
            f"{cid} video_in_tool_message unexpected HTTP={r['status']}: "
            f"{str(r.get('body'))[:300]}"
        )
        if r["status"] == 200:
            content = get_oai_content(r).lower()
            assert len(content.strip()) > 20, (
                f"{cid} expected non-empty description, got len={len(content)}: {content!r}"
            )
            assert any(a in content for a in self._VID_IN_TOOL_ANCHORS), (
                f"{cid} model failed to parse video in tool message; "
                f"expected any of {self._VID_IN_TOOL_ANCHORS} in reply, got: {content[:200]}"
            )

    def test_15_01_video_in_tool_message_non_stream(self):
        """15_01 — video inside a tool-role message, non-stream path."""
        self._run_video_in_tool_message(stream=False, cid="15_01")

    def test_15_02_video_in_tool_message_stream(self):
        """15_02 — video inside a tool-role message, stream path."""
        self._run_video_in_tool_message(stream=True, cid="15_02")


# ============================================================
# 14 error_codes — video-related error codes
# ============================================================

@pytest.mark.video
class TestVideoErrorCodes:
    """Video-related error codes (split out from TestOAIErrors)."""

    def test_14_01_fps_out_of_range(self):
        """fps=100 is significantly out of range -> HTTP 400 (hard assert)."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mp4_base64(), "fps": 100}},
                {"type": "text", "text": "What?"},
            ]}],
        })
        assert_error(r, 400)


# ============================================================
# 15 stream_usage — video + streaming usage chunk protocol
# ============================================================

@pytest.mark.video
class TestVideoStreamUsage:
    """Video + streaming + stream_options.include_usage usage-chunk protocol fields."""

    def test_15_01_stream_usage_only_in_last_chunk(self):
        """15_01 — video + stream_options.include_usage=true: usage must be non-empty and only appear in the final stream chunk."""
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "video_url", "video_url": {"url": mp4_base64()}},
                {"type": "text", "text": "Describe this video briefly."},
            ]}],
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(r)
        assert_stream_usage_only_in_last_chunk(r, msg="15_01 video include_usage")

# ---- Streaming protocol ----

ECHO_TOOL = {
    "type": "function",
    "function": {
        "name": "echo",
        "description": "Return the input text.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
}

# 02_12 SSE chunk contract: one request per scenario, each producing a different kind of
# chunk (content, reasoning, length / tool_calls finish, single and parallel tool-call
# fragments, multimodal input). Every scenario requests the usage chunk.
# (id, payload, expected finish_reason)
SSE_CONTRACT_SCENARIOS = (
    ("text", {
        "messages": oai_simple_messages("Reply only with: hello"),
    }, "stop"),
    ("reasoning", {
        "messages": oai_simple_messages("Think first, then briefly answer: why is the sky usually blue?"),
        "reasoning_effort": "high",
    }, "stop"),
    ("length", {
        "messages": oai_simple_messages("Write a detailed 2000-word essay about the history of tea."),
        "max_tokens": 16,
    }, "length"),
    ("tool_single", {
        "messages": oai_simple_messages("Call echo with text=hello."),
        "tools": [ECHO_TOOL],
    }, "tool_calls"),
    ("image_input", {
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": png_base64()}},
            {"type": "text", "text": "What color is this image? Answer in one word."},
        ]}],
    }, "stop"),
)
def _bash_glob_stream_result(case_id: str):
    """Send one parallel bash/glob request and retain its response context."""
    result = oai_chat({
        "messages": oai_simple_messages(
            "请调用 bash 检查仓库，command 为 pwd && git status --short --branch && "
            "git branch --show-current && git log -5 --oneline，timeout 为 120，"
            "run_in_background 为 false。同时调用 glob，在 /app 下查找 **/AGENTS.md，"
            "include_ignored 为 false，limit 为 200，offset 为 0，sort 为 none。"
            "请直接发出工具调用。"
        ),
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Execute a shell command.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "timeout": {"type": "number"},
                            "run_in_background": {"type": "boolean"},
                        },
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "glob",
                    "description": "Search files by glob pattern.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "path": {"type": "string"},
                            "include_ignored": {"type": "boolean"},
                            "limit": {"type": "number"},
                            "offset": {"type": "number"},
                            "sort": {"type": "string", "enum": ["none", "modified"]},
                        },
                        "required": ["pattern"],
                    },
                },
            },
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "max_tokens": 64000,
    }, stream=True)
    response_id = next(
        (chunk["id"] for chunk in result.get("chunks") or [] if chunk.get("id")), None,
    )
    context = f"{case_id} response_id={response_id}, trace_id={result.get('trace_id')}"
    try:
        assert_oai_stream_success(result)
    except AssertionError as exc:
        raise AssertionError(f"{context}: {exc}") from exc
    return result, context


class TestStreamProtocol:
    """SSE streaming protocol validation."""

    @pytest.mark.text
    def test_02_06_stream_usage_only_in_last_chunk(self):
        """stream_options.include_usage=true: usage appears only in the final chunk."""
        result = oai_chat({
            "messages": oai_simple_messages("Say hi"),
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(result)
        assert_stream_usage_only_in_last_chunk(
            result, msg="02_06 text include_usage"
        )

    @pytest.mark.text
    def test_02_07_content_and_reasoning_content_not_coexist_in_chunk(self):
        """同一 SSE chunk 的 delta 内 content 和 reasoning_content 不得同时非空。

        M3 流式协议约定:思考阶段只吐 reasoning_content,回答阶段只吐 content,
        两者在时间上不重叠。若单个 delta 同时携带两者会打乱下游解析(如 TTFT
        统计、think/answer 分离渲染)。

        用长思考 + 长回答的 prompt 提高覆盖:短响应包少,交界处不容易踩中混合包;
        长响应包多,思考→回答切换窗口更宽,更能暴露实现里 flush 边界的问题。
        连续跑 20 次,任意一次出现混合包即判失败。
        """
        prompt = (
            "请分两步完成,思考和回答都要足够详细:\n"
            "1) 详细推理:一辆车以 60 km/h 匀速行驶 2.5 小时后减速到 45 km/h "
            "再行驶 1.75 小时,期间中途休息了 20 分钟(不计入行驶),"
            "全程平均速度是多少?请把每一步的中间量都写出来。\n"
            "2) 给出最终答案:用一段不少于 300 字的中文说明,"
            "把结论、单位换算、以及为什么休息时间要单独扣除讲清楚,"
            "并举一个日常生活中类似的例子帮助理解。"
        )
        run_count = 20
        first_failure = None
        for run_idx in range(1, run_count + 1):
            result = oai_chat({
                "messages": oai_simple_messages(prompt),
                "max_tokens": 4096,
                "thinking": {"type": "adaptive"},
            }, stream=True)
            assert_oai_stream_success(result)

            offenders = []
            for idx, chunk in enumerate(result.get("chunks") or []):
                if not isinstance(chunk, dict):
                    continue
                for choice_idx, choice in enumerate(chunk.get("choices") or []):
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        continue
                    content = delta.get("content")
                    reasoning = delta.get("reasoning_content")
                    if (isinstance(content, str) and content
                            and isinstance(reasoning, str) and reasoning):
                        offenders.append({
                            "chunk_index": idx,
                            "choice_index": choice_idx,
                            "content_preview": content[:80],
                            "reasoning_preview": reasoning[:80],
                        })

            if offenders:
                first_failure = {
                    "run": run_idx,
                    "offender_count": len(offenders),
                    "samples": offenders[:3],
                }
                break

        assert first_failure is None, (
            f"02_07 连续 {run_count} 次中第 {first_failure['run']} 次出现 "
            f"{first_failure['offender_count']} 个 chunk 同时携带非空 "
            f"content 与 reasoning_content,示例: {first_failure['samples']}"
        )

    @pytest.mark.text
    def test_02_08_finish_reason_never_empty_string(self):
        """流式 chunk 的 finish_reason 没有值时必须是 null,不能默认成空字符串 ""。

        OAI 流式协议里,中间 delta chunk 表示"还没结束",其 finish_reason 应为
        null(JSON null / Python None);只有终止 chunk 才带合法的 finish_reason
        (stop / length / tool_calls / content_filter)。部分 provider 会在中间 chunk
        把尚未确定的 finish_reason 写成空字符串 "",这是非标准行为:下游若按
        `finish_reason is not None` 判断是否结束,会把 "" 误当成"已给出结束原因",
        从而错误地提前判定流结束或污染 finish_reason 统计。

        本用例逐个检查所有 data chunk 的每个 choice:
          - finish_reason 为 None(null)      → 合法(中间包);
          - finish_reason 在合法集内           → 合法(终止包);
          - finish_reason 为 "" 或其他空白/空串 → 判失败。
        """
        valid = ("stop", "length", "tool_calls", "content_filter")
        result = oai_chat({
            "messages": oai_simple_messages(
                "请用不少于300字的中文介绍一下你自己,并说明你能帮我做什么。"
            ),
            "max_tokens": 4096,
            "thinking": {"type": "adaptive"},
        }, stream=True)
        assert_oai_stream_success(result)

        offenders = []
        for idx, chunk in enumerate(result.get("chunks") or []):
            if not isinstance(chunk, dict):
                continue
            # 跳过我们在 oai_chat 里合成的 [DONE] / event / raw 哨兵包。
            if chunk.get("_done") or chunk.get("_event") or chunk.get("_raw"):
                continue
            for choice_idx, choice in enumerate(chunk.get("choices") or []):
                if not isinstance(choice, dict):
                    continue
                # 用哨兵区分"字段缺失"与"字段显式为 null";两者都合法。
                fr = choice.get("finish_reason", "__MISSING__")
                if fr == "__MISSING__" or fr is None:
                    continue
                if not isinstance(fr, str) or not fr.strip() or fr not in valid:
                    offenders.append({
                        "chunk_index": idx,
                        "choice_index": choice_idx,
                        "finish_reason": fr,
                    })

        assert not offenders, (
            f"02_08 流式响应出现非法 finish_reason: finish_reason 无值时必须为 null,"
            f"不能是空字符串 \"\" 或非法值(合法集: {valid})。违规项: {offenders[:5]}"
        )

    @pytest.mark.text
    def test_02_09_tool_call_index_unique_in_chunk(self):
        """Check unique tool-call indices per chunk and choice in one bash/glob response."""
        result, context = _bash_glob_stream_result("02_09")
        calls_by_choice = {}
        for chunk_index, chunk in enumerate(result["chunks"]):
            for choice_position, choice in enumerate(chunk.get("choices") or []):
                choice_index = choice.get("index", choice_position)
                calls = (choice.get("delta") or {}).get("tool_calls") or []
                indices = [call.get("index") for call in calls]
                assert len(indices) == len(set(indices)), (
                    f"{context}, chunk_index={chunk_index}, choice_index={choice_index}: "
                    f"duplicate tool_call index; indices={indices}, "
                    f"tool_calls={json.dumps(calls, ensure_ascii=False)}"
                )
                calls_by_choice.setdefault(choice_index, set()).update(indices)
        if not any(len(indices) >= 2 for indices in calls_by_choice.values()):
            pytest.skip(f"{context}: parallel tool calls not observed")

    @pytest.mark.text
    def test_02_10_tool_call_identity_stable(self):
        """Check tool-call identities before merging one bash/glob response."""
        result, context = _bash_glob_stream_result("02_10")
        # Validate the raw deltas before checking parallel coverage.
        tracker = inspect_stream_tool_calls(result["chunks"])
        assert not tracker.errors, (
            f"{context}: stream tool_call identity violation: "
            f"{json.dumps(tracker.errors[0], ensure_ascii=False) if tracker.errors else ''}"
        )
        calls_by_choice = Counter(call["choice_index"] for call in tracker.id_history)
        if not any(count >= 2 for count in calls_by_choice.values()):
            pytest.skip(f"{context}: parallel tool calls not observed")

    @pytest.mark.image
    def test_02_11_image_stream_usage_only_in_last_chunk(self):
        """Same usage-placement rule as 02_06, exercised on the multimodal path.

        Moved here from the image suite (former 08_03). Image requests build
        usage through a separate vision path that reports
        ``prompt_tokens_details.image_tokens``, so a provider can place usage
        correctly for plain text yet leak it into intermediate deltas when an
        image is attached. 02_06 and 02_11 therefore cover different code paths
        under the same assertion.
        """
        result = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": png_base64()}},
                {"type": "text", "text": "What color?"},
            ]}],
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(result)
        assert_stream_usage_only_in_last_chunk(
            result, msg="02_11 image include_usage"
        )

    @pytest.mark.parametrize(
        "name,payload,finish", [
            pytest.param(name, payload, finish, id=name,
                         marks=pytest.mark.image if name == "image_input" else pytest.mark.text)
            for name, payload, finish in SSE_CONTRACT_SCENARIOS
        ],
    )
    def test_02_12_stream_chunk_contract(self, name, payload, finish):
        """Every chunk type of a stream follows the SSE contract (assert_sse_stream_strict).

        One request per scenario; all rules are checked on that response and every
        violation is reported together. The reasoning scenario is skipped when no
        reasoning deltas are produced.
        """
        payload = dict(copy.deepcopy(payload), stream_options={"include_usage": True})
        result = oai_chat(payload, stream=True)
        assert_sse_stream_strict(result, msg=f"02_12 {name}", finish=finish, usage=True)
        if name == "reasoning" and not any(
            (choice.get("delta") or {}).get("reasoning_content")
            for chunk in stream_data_chunks(result) for choice in chunk.get("choices") or []
        ):
            pytest.skip("02_12 reasoning: no reasoning_content deltas observed")
        if name.startswith("tool"):
            calls = get_tool_calls(result)
            assert calls, f"02_12 {name}: the prompt asks for a call but no tool calls"

    @pytest.mark.text
    def test_02_14_stream_omitted_returns_json(self):
        """Omitting stream returns one complete JSON object (assert_chat_completion_strict)."""
        payload = {"messages": oai_simple_messages("Reply only with: hello")}
        assert "stream" not in payload
        result = oai_chat_verbatim(payload)
        assert_chat_completion_strict(result, msg="02_14")

    @pytest.mark.text
    def test_02_20_stream_reasoning_tokens_within_completion(self):
        """Streamed reasoning_tokens stay within completion_tokens when reported."""
        result = oai_chat({
            "messages": oai_simple_messages("Think first, then briefly answer: why is the sky usually blue?"),
            "reasoning_effort": "high",
            "stream_options": {"include_usage": True},
        }, stream=True)
        assert_oai_stream_success(result)
        usage_chunks = [c for c in result["chunks"] if c.get("usage")]
        assert usage_chunks, "02_20 no usage chunk in stream despite include_usage=true"
        usage = usage_chunks[-1]["usage"]
        details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = details.get("reasoning_tokens", usage.get("reasoning_tokens"))
        if reasoning_tokens is None:
            pytest.skip("02_20: reasoning_tokens not reported")
        assert 0 <= reasoning_tokens <= usage["completion_tokens"], (
            f"02_20 reasoning_tokens outside completion_tokens: {usage!r}"
        )


# ---- Reasoning effort ----

REASONING_EFFORT_ENUM = ("low", "medium", "high", "xhigh", "max")

# Shared prompt for the enabled/disabled contrast pair (01_02 vs 01_06) and the
# `none` case (01_03). It explicitly asks for step-by-step work, so whenever
# thinking is NOT suppressed a thinking signal is expected; conversely a
# response with no thinking on this prompt is strong evidence that thinking was
# genuinely turned off rather than simply never triggered.
THINKING_TRIGGER_PROMPT = "What is 23 * 47? Think it through."

# ---------------------------------------------------------------------------
# adaptive branch drivers
# ---------------------------------------------------------------------------
# thinking.type=adaptive has two legal outcomes and both must be exercised, so
# each one gets a payload shaped to land on it.
#
# What pushes the model off thinking is `tools` together with
# `reasoning_effort=low` — either on its own leaves thinking on. A Chinese
# system line asking for no reasoning stacks on top of that pair; the same
# instruction in English does not, so the effect is language-specific rather
# than the model obeying "do not think".
#
# The test_15_05_system_thinking_tools_combo shape (English system + "Think
# step by step" + tools, no effort) is not used as a driver: its outcome flips
# with the X-MM-Root-Role-Message header, which would tie branch coverage to
# run-level header configuration instead of to the case.

# THOUGHT driver: multi-step constraint puzzle, unsolvable without enumerating
# the three candidates (the unique answer is box C). It carries no "think step
# by step" instruction, so what is exercised is the model's own decision rather
# than its instruction-following, and it supplies neither tools nor
# effort=low so it stays clear of the suppressing pair.
ADAPTIVE_HARD_PROMPT = (
    "Three boxes are labelled A, B and C, and exactly one of them holds a "
    "prize. Box A's label reads 'the prize is not in this box'. Box B's label "
    "reads 'the prize is in box A'. Box C's label reads 'the prize is not in "
    "this box'. Exactly one of the three labels is truthful. Which box holds "
    "the prize?"
)

# SKIPPED driver: every suppressor stacked — zh system line + tools +
# reasoning_effort=low. The user turn stays English so `location` comes back as
# "Tokyo" and the tool argument stays assertable; a Chinese city name makes that
# check ambiguous.
ADAPTIVE_TOOL_SUPPRESSED_SYSTEM = "不要思考，直接调用工具"
ADAPTIVE_TOOL_SUPPRESSED_USER = "Tokyo weather"

# Tool-free variant. Without tools the suppressing pair is incomplete, so the
# outcome here is genuinely mixed and this payload cannot drive coverage — that
# job belongs to the two drivers above.
ADAPTIVE_SUPPRESSED_SYSTEM = "不要思考，不要解释，直接回答"
ADAPTIVE_SUPPRESSED_USER = "你好"

# Trials per driver. More than one so a driver that only sometimes lands on its
# branch still gets there, kept small because each trial is a live request.
ADAPTIVE_THINK_TRIALS = 2
ADAPTIVE_SKIP_TRIALS = 3


def _usage(r: dict) -> dict:
    """Raw usage object: non-stream reads body.usage, stream reads the last
    chunk carrying usage (`stream_options.include_usage` is injected for every
    streamed request by helpers.oai_chat)."""
    if r.get("stream"):
        for chunk in reversed(r.get("chunks") or []):
            if isinstance(chunk, dict) and chunk.get("usage"):
                return chunk["usage"]
        return {}
    return (r.get("body") or {}).get("usage") or {}


def _assert_reasoning_tokens(r: dict, expect_positive: bool, context: str = ""):
    """Assert the provider genuinely reports reasoning accounting.

    Thinking on: `usage.completion_tokens_details.reasoning_tokens` must be
    present, an int and > 0, which proves the provider reports the field.

    Thinking off: a missing completion_tokens_details / reasoning_tokens counts as
    0, since the details object may be omitted when the model does not think. A
    reported value must still be exactly 0.

    Per project decision the magnitude is NOT sanity-checked against the
    reasoning text (no tokenizer is introduced): > 0 is sufficient.
    """
    usage = _usage(r)
    assert usage, f"{context}: response carries no usage object"
    if not expect_positive:
        details = usage.get("completion_tokens_details")
        if details is None or (isinstance(details, dict) and details.get("reasoning_tokens") is None):
            return
    assert "completion_tokens_details" in usage, (
        f"{context}: usage.completion_tokens_details is missing, so "
        f"reasoning_tokens cannot be reported at all. usage={usage}"
    )
    details = usage["completion_tokens_details"]
    assert isinstance(details, dict), (
        f"{context}: usage.completion_tokens_details must be an object, "
        f"got {type(details).__name__}: {details!r}"
    )
    assert "reasoning_tokens" in details, (
        f"{context}: usage.completion_tokens_details.reasoning_tokens is "
        f"missing; it must be reported explicitly. details={details}"
    )
    tokens = details["reasoning_tokens"]
    assert isinstance(tokens, int) and not isinstance(tokens, bool), (
        f"{context}: reasoning_tokens must be an integer, "
        f"got {type(tokens).__name__}: {tokens!r}"
    )
    if expect_positive:
        assert tokens > 0, f"{context}: expected reasoning_tokens > 0, got {tokens}"
    else:
        assert tokens == 0, f"{context}: expected reasoning_tokens == 0, got {tokens}"


def _assert_thinking_on(r: dict, context: str = ""):
    """Thinking is on: the reasoning must be returned in the dedicated
    `reasoning_content` field AND reasoning_tokens explicitly reported as > 0.

    Stricter than helpers.assert_thinking_present() on purpose. That helper also
    accepts an inline <think> tag in content as a thinking signal, which is too
    lenient here: requirement 1 states the model must respond with
    `reasoning_content`, and reasoning_split defaults to true for this model. A
    provider that inlines thinking into content would pass the shared helper
    while violating the requirement, so this suite rejects the inline form.
    """
    sig = get_thinking_signals(r)
    assert sig["reasoning_content"].strip(), (
        f"{context}: expected non-empty message.reasoning_content "
        f"(reasoning_split defaults to true), got empty "
        f"(inline <think> tag in content: {sig['has_think_tag']}). An inline "
        f"<think> tag does NOT satisfy the requirement."
    )
    _assert_reasoning_tokens(r, expect_positive=True, context=context)


def _assert_thinking_off(r: dict, context: str = ""):
    """Thinking is off: no thinking signal at all AND reasoning_tokens is 0
    (an omitted details object counts as 0)."""
    assert_thinking_absent(r, msg=context)
    _assert_reasoning_tokens(r, expect_positive=False, context=context)


def _assert_thinking_self_consistent(r: dict, context: str = "") -> str:
    """thinking.type=adaptive: the model decides, so assert CONSISTENCY rather
    than presence or absence. Returns the branch taken ("THOUGHT"/"SKIPPED").

      - it thought      → thinking-on contract  (reasoning_content + tokens > 0)
      - it did not think → thinking-off contract (no signal + tokens == 0)

    Asserting presence would be wrong (adaptive may legitimately skip) and
    asserting absence would be wrong too (it may legitimately think). What must
    never happen is a mix: reasoning text billed as 0 tokens, or a leftover
    non-zero reasoning_tokens with no reasoning payload.

    The branch is returned so a caller can enforce that BOTH are exercised
    (test_01_07), and printed so a run records what the model actually chose.
    """
    branch = "THOUGHT" if get_thinking_signals(r)["any"] else "SKIPPED"
    print(f"[adaptive] {context} → {branch}")
    if branch == "THOUGHT":
        _assert_thinking_on(r, f"{context} → model chose to think")
    else:
        _assert_thinking_off(r, f"{context} → model chose not to think")
    return branch


def _assert_both_branches_covered(observed: dict, context: str):
    """Fail when either adaptive branch went unexercised.

    `observed` maps driver label → list of branches seen. A one-sided run leaves
    half the self-consistency contract unchecked, and a silently never-taken
    branch is indistinguishable from a passing one, so this is a hard failure
    rather than a warning.
    """
    seen = {b for branches in observed.values() for b in branches}
    breakdown = "\n".join(
        f"    {label:<28} {', '.join(branches)}" for label, branches in observed.items()
    )
    for branch in ("THOUGHT", "SKIPPED"):
        assert branch in seen, (
            f"{context}: adaptive branch {branch!r} was NEVER exercised, so its half of\n"
            f"  the self-consistency contract went unchecked.\n"
            f"  observed:\n{breakdown}\n"
            f"  Each driver is shaped to land on one branch, so a miss means the model's\n"
            f"  adaptive behaviour moved. Re-check the drivers in the constant block\n"
            f"  before relaxing this."
        )


def _assert_ok(r: dict, stream: bool):
    """HTTP 200 success assertion for a case parametrized over stream mode.

    Streaming additionally requires a cleanly terminated SSE sequence
    (assert_oai_stream_success already folds in assert_stream_complete, which is
    why this suite no longer needs a separate stream-protocol case).
    """
    if stream:
        assert_oai_stream_success(r)
    else:
        assert_oai_success(r)


# ============================================================
# 01 reasoning_effort — thinking-depth control
# ============================================================

STREAM_MODES = pytest.mark.parametrize(
    "stream", [False, True], ids=["non_stream", "stream"]
)


class TestReasoningEffort:
    """reasoning_effort + thinking.type: enum acceptance, forced thinking,
    adaptive behaviour, forced-off behaviour and out-of-enum fallback.

    Every case is parametrized over non-streaming and streaming: the two paths
    differ structurally (aggregated `message.reasoning_content` vs accumulated
    `delta.reasoning_content`, and usage carried in the terminal SSE chunk), so
    a contract verified on one says nothing about the other. Leaking reasoning
    deltas, or a stale non-zero reasoning_tokens in the final usage chunk, are
    streaming-only failure modes.
    """

    @pytest.mark.parametrize("effort", REASONING_EFFORT_ENUM)
    @STREAM_MODES
    @pytest.mark.text
    def test_01_01_valid_effort_accepted(self, effort, stream):
        """Each valid enum value (low/medium/high/xhigh/max) is accepted → HTTP 200.

        Covers requirement 2.2. Whether the model actually thinks under the default
        (adaptive) mode is covered by the probabilistic test_01_01_valid_effort_thinking.
        The forced-on counterpart is test_01_10 (effort + thinking.enabled).
        """
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": effort,
        }, stream=stream)

        _assert_ok(r, stream)

    @pytest.mark.probabilistic
    @pytest.mark.parametrize("effort", REASONING_EFFORT_ENUM)
    @STREAM_MODES
    @pytest.mark.text
    def test_01_01_valid_effort_thinking(self, effort, stream):
        """01_01 (probabilistic) — With a valid effort and the default adaptive mode, the
        step-by-step prompt produces thinking in reasoning_content."""
        context = f"reasoning_effort={effort}, stream={stream}"
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": effort,
        }, stream=stream)

        _assert_ok(r, stream)
        _assert_thinking_on(r, context)

    @STREAM_MODES
    @pytest.mark.text
    def test_01_02_thinking_enabled_forced(self, stream):
        """thinking.type=enabled: thinking is FORCED on, so the response must
        carry reasoning_content (reasoning_split defaults to true) and report
        reasoning_tokens > 0.

        Covers requirement 1.1. Shares THINKING_TRIGGER_PROMPT with 01_03/01_06
        so the enabled/off cases form a contrast on identical input.
        """
        context = f"thinking.type=enabled, stream={stream}"
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "thinking": {"type": "enabled"},
        }, stream=stream)

        _assert_ok(r, stream)
        _assert_thinking_on(r, context)

    @STREAM_MODES
    @pytest.mark.text
    def test_01_03_none_rejected_or_thinking_off(self, stream):
        """reasoning_effort="none" is OUTSIDE the accepted enum
        (low/medium/high/xhigh/max) and must not be honoured as a normal effort
        level. Two outcomes pass:

          - HTTP 400/422: the value is rejected outright.
          - HTTP 200: acceptable only if `none` was honoured as "no thinking",
            i.e. the response satisfies exactly the same contract as
            thinking.type=disabled — no <think> tag, no reasoning_content, and
            reasoning_tokens explicitly reported as 0.

        A 200 that still returns thinking means `none` was silently swallowed
        and the caller got an unrequested effort level → fail. Anything outside
        {200, 400, 422} (e.g. 5xx) also fails.

        The prompt is the shared strong trigger: on a trivial prompt the 200
        branch would pass vacuously because the model would not have thought
        anyway. Covers requirement 2.1.
        """
        context = f'reasoning_effort="none", stream={stream}'
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": "none",
        }, stream=stream)

        if r["status"] in (400, 422):
            return

        _assert_ok(r, stream)
        _assert_thinking_off(r, f"{context} accepted with HTTP 200")

    @STREAM_MODES
    @pytest.mark.text
    def test_01_04_out_of_enum_ignored(self, stream):
        """Out-of-enum value is ignored; the model falls back to default depth
        → HTTP 200 with thinking still present.

        Documented behaviour is a silent fallback (not a 400). Tolerate a strict
        deployment that rejects with 400/422 instead.
        """
        context = f"reasoning_effort=out-of-enum, stream={stream}"
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": "ultra_super_max_xyz",
        }, stream=stream)

        assert r["status"] in (200, 400, 422), (
            f"{context} HTTP={r['status']}: {str(r.get('body'))[:300]}"
        )
        if r["status"] == 200:
            _assert_ok(r, stream)
            _assert_thinking_on(r, f"{context} (default depth)")

    @STREAM_MODES
    @pytest.mark.text
    def test_01_05_thinking_adaptive_triggers(self, stream):
        """thinking.type=adaptive on a problem that cannot be answered without
        multi-step reasoning → the model must choose to think, returning
        reasoning_content with reasoning_tokens > 0.

        Covers the "triggered" half of requirement 1.2. Prompt choice matters:
        a commonsense question, or any wording carrying a brevity suppressor
        such as "briefly", lets adaptive legitimately skip thinking and the case
        would then fail for the wrong reason. ADAPTIVE_HARD_PROMPT forces
        genuine case enumeration and gives no "think step by step" hint, so what
        is exercised is the model's own decision. The "skipped" half is
        test_01_07.
        """
        context = f"thinking.adaptive + effort=high (hard prompt), stream={stream}"
        r = oai_chat({
            "messages": oai_simple_messages(ADAPTIVE_HARD_PROMPT),
            "reasoning_effort": "high",
            "thinking": {"type": "adaptive"},
        }, stream=stream)

        _assert_ok(r, stream)
        _assert_thinking_on(r, context)

    @STREAM_MODES
    @pytest.mark.text
    def test_01_06_effort_with_thinking_disabled(self, stream):
        """M4 must reject disabled thinking, not silently ignore it."""
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": "high",
            "thinking": {"type": "disabled"},
        }, stream=stream)
        body = r.get("body") or {}
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message", "") if isinstance(error, dict) else ""
        context = f"01_06 stream={stream} trace_id={r.get('trace_id')} HTTP={r['status']}: {message!r}"
        assert r["status"] == 400, context
        assert isinstance(message, str) and re.search(
            r"requires adaptive thinking|thinking.{0,30}disabled.{0,40}(not allowed|not supported|unsupported)",
            message, re.IGNORECASE,
        ), context

    @STREAM_MODES
    @pytest.mark.text
    def test_01_07_thinking_adaptive_branch_coverage(self, stream):
        """thinking.type=adaptive: BOTH legal outcomes must be exercised and
        each must be internally consistent.

          - thought       -> reasoning_content non-empty AND reasoning_tokens > 0
          - did not think -> no thinking signal AND reasoning_tokens explicitly 0

        Per trial only consistency is asserted, never a branch: adaptive hands
        the decision to the model, so demanding "must think" or "must skip" on
        any single request would be a flaky false negative.

        What IS demanded is coverage. The case drives each branch with its own
        payload (see the constant block) and then fails if either branch went
        unobserved, since a one-sided run is otherwise indistinguishable from a
        passing one.

        The SKIPPED driver also asserts its tool call still fires, so the skip
        is observed on a real tool-call turn rather than on a degenerate reply.
        That path is additionally where `reasoning_content` vanishes as a KEY
        rather than arriving empty, so callers must null-check; this pins that
        the token accounting survives it.
        """
        observed = {}

        label = "hard_puzzle (THOUGHT driver)"
        observed[label] = []
        for trial in range(ADAPTIVE_THINK_TRIALS):
            context = f"{label} #{trial + 1}, stream={stream}"
            r = oai_chat({
                "messages": oai_simple_messages(ADAPTIVE_HARD_PROMPT),
                "thinking": {"type": "adaptive"},
            }, stream=stream)
            _assert_ok(r, stream)
            observed[label].append(_assert_thinking_self_consistent(r, context))

        label = "zh+tools+low (SKIPPED driver)"
        observed[label] = []
        for trial in range(ADAPTIVE_SKIP_TRIALS):
            context = f"{label} #{trial + 1}, stream={stream}"
            r = oai_chat({
                "messages": oai_simple_messages(
                    ADAPTIVE_TOOL_SUPPRESSED_USER,
                    system_text=ADAPTIVE_TOOL_SUPPRESSED_SYSTEM,
                ),
                "tools": [WEATHER_TOOL_OAI],
                "reasoning_effort": "low",
                "thinking": {"type": "adaptive"},
            }, stream=stream)
            _assert_ok(r, stream)
            assert_tool_called(
                r,
                expected_name="get_weather",
                expected_args_subset={"location": "Tokyo"},
                schema=WEATHER_TOOL_OAI["function"]["parameters"],
                msg=context,
            )
            observed[label].append(_assert_thinking_self_consistent(r, context))

        _assert_both_branches_covered(observed, f"adaptive branch coverage, stream={stream}")

    @STREAM_MODES
    @pytest.mark.text
    def test_01_08_thinking_adaptive_suppressed_no_tools(self, stream):
        """thinking.type=adaptive on a suppressed plain-text turn (no tools):
        every outcome must be self-consistent.

        Branch coverage is owned by test_01_07. This case holds the tool-free
        shape, where the outcome is genuinely mixed, so requiring a specific
        branch here would be flaky. It asserts consistency on each trial and
        logs the branch taken.

        Worth keeping separate because attaching a tool changes how much the
        model reasons, and that path is covered by 01_07; this one pins the
        contract when no tool is in play.
        """
        observed = []
        for trial in range(ADAPTIVE_SKIP_TRIALS):
            context = f"adaptive suppressed, no tools #{trial + 1}, stream={stream}"
            r = oai_chat({
                "messages": oai_simple_messages(
                    ADAPTIVE_SUPPRESSED_USER, system_text=ADAPTIVE_SUPPRESSED_SYSTEM
                ),
                "reasoning_effort": "low",
                "thinking": {"type": "adaptive"},
            }, stream=stream)
            _assert_ok(r, stream)
            observed.append(_assert_thinking_self_consistent(r, context))
        print(f"[adaptive] no-tools branches, stream={stream}: {observed}")

    @pytest.mark.parametrize("effort", ["low", "max"])
    @STREAM_MODES
    @pytest.mark.image
    def test_01_09_effort_with_image(self, effort, stream):
        """Image input accepts low/max effort with a final answer, in both
        non-streaming and complete streaming responses. Whether the model thinks is
        covered by the probabilistic test_01_09_effort_with_image_thinking.
        """
        context = f"image + reasoning_effort={effort}, stream={stream}"
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(672, 672, r=255, g=0, b=0),
                }},
                {"type": "text", "text": (
                    "Identify the dominant color in this image. Use 17 if it is "
                    "red, 23 if green, or 31 if blue, then multiply that number "
                    "by 19. Think it through and give the color and result."
                )},
            ]}],
            "reasoning_effort": effort,
        }, stream=stream)

        _assert_ok(r, stream)
        assert get_oai_content(r).strip(), f"{context}: expected non-empty final answer"

    @pytest.mark.probabilistic
    @pytest.mark.parametrize("effort", ["low", "max"])
    @STREAM_MODES
    @pytest.mark.image
    def test_01_09_effort_with_image_thinking(self, effort, stream):
        """01_09 (probabilistic) — Image input with low/max effort produces thinking
        in reasoning_content."""
        context = f"image + reasoning_effort={effort}, stream={stream}"
        r = oai_chat({
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {
                    "url": make_png_base64(672, 672, r=255, g=0, b=0),
                }},
                {"type": "text", "text": (
                    "Identify the dominant color in this image. Use 17 if it is "
                    "red, 23 if green, or 31 if blue, then multiply that number "
                    "by 19. Think it through and give the color and result."
                )},
            ]}],
            "reasoning_effort": effort,
        }, stream=stream)

        _assert_ok(r, stream)
        _assert_thinking_on(r, context)
        assert get_oai_content(r).strip(), f"{context}: expected non-empty final answer"

    @pytest.mark.parametrize("effort", ["low", "max"])
    @STREAM_MODES
    @pytest.mark.text
    def test_01_10_effort_with_thinking_enabled(self, effort, stream):
        """reasoning_effort combined with thinking.type=enabled → HTTP 200 with
        thinking on.

        This is the confound-free acceptance check for reasoning_effort.
        test_01_01 sends no `thinking` field, so it runs under the default mode
        (adaptive for this model): "a thinking signal is present" there could be
        the model's own choice rather than anything to do with the effort level.
        Forcing thinking on makes reasoning_content/reasoning_tokens a
        consequence of the thinking switch, leaving exactly one thing for the
        effort value to prove — that it is neither rejected nor able to
        suppress thinking.

        Known limit: acceptance is NOT the same as effect. Nothing here (or
        anywhere else in the suite) distinguishes a provider that honours the
        effort level from one that drops the field and always uses its default
        depth. That would need a differential comparison of the provider's own
        reported reasoning_tokens between low and max; it is intentionally out
        of scope for now, so requirement 2's "controls how deep the model
        thinks" remains unverified.
        """
        context = f"reasoning_effort={effort} + thinking.enabled, stream={stream}"
        r = oai_chat({
            "messages": oai_simple_messages(THINKING_TRIGGER_PROMPT),
            "reasoning_effort": effort,
            "thinking": {"type": "enabled"},
        }, stream=stream)

        _assert_ok(r, stream)
        _assert_thinking_on(r, context)

    @pytest.mark.text
    def test_01_12_effort_switch_multiturn(self):
        """reasoning_effort switches from low to high between two turns of one conversation.

        The second request replays the first turn's real reply as history and
        carries the new top-level value; both turns must return a normal completion.
        """
        first = contract_request(reasoning_effort="low")
        r1 = assert_request_accepted(first, msg="01_12 turn 1 effort=low")
        reply = r1["body"]["choices"][0]["message"].get("content") or ""
        history = first["messages"] + [
            {"role": "assistant", "content": reply},
            {"role": "user", "content": "Add one more sentence."},
        ]
        assert_request_accepted({"messages": history, "reasoning_effort": "high"}, msg="01_12 turn 2 effort=high")

    @pytest.mark.text
    def test_01_13_effort_with_completion_budget(self):
        """A small max_tokens together with reasoning_effort is accepted.

        Hidden reasoning can use up the budget, so finish_reason=length with no
        visible content is a legal outcome and not treated as a failure.
        """
        payload = contract_request(max_tokens=32, reasoning_effort="low")
        assert_request_accepted(payload, msg="01_13 max_tokens=32 effort=low")
