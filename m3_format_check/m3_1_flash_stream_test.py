"""
M3_1_Flash API Test — streaming protocol and packet-size checks.

Add new packet-size scenarios to the content or tool-call scenario list. Each request
records the character length of ``delta.reasoning_content`` and
``delta.content`` for every SSE data packet, then writes an exact length
distribution and a binary packet-quality result to a companion jsonl file.
"""

import copy
import gzip
import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import helpers
from helpers import (
    WEATHER_TOOL_OAI,
    assert_chat_completion_strict,
    assert_oai_stream_success,
    assert_oai_success,
    assert_sse_stream_strict,
    assert_stream_usage_only_in_last_chunk,
    get_tool_calls,
    oai_chat,
    oai_chat_verbatim,
    oai_simple_messages,
    png_base64,
    size_fixture_data_url,
    stream_data_chunks,
)
from stream_protocol import inspect_stream_tool_calls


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

CONTENT_STRING_TOOL = {
    "type": "function",
    "function": {
        "name": "save_content",
        "description": "Save the complete text content.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Complete UTF-8 text to save.",
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
}

FILENAME_CONTENT_JSON_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Write the complete text content to the specified file.",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Destination file name.",
                },
                "content": {
                    "type": "string",
                    "description": "Complete UTF-8 text to write to the file.",
                },
            },
            "required": ["filename", "content"],
            "additionalProperties": False,
        },
    },
}

PATH_CONTENT_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Write the complete text content to the specified file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Destination file path.",
                },
                "content": {
                    "type": "string",
                    "description": "Complete UTF-8 text to write to the file.",
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
}

SAVE_REPORT_TOOL = {
    "type": "function",
    "function": {
        "name": "save_report",
        "description": "Save a structured project report.",
        "parameters": {
            "type": "object",
            "properties": {
                "metadata": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "author": {"type": "string"},
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["title", "author", "tags"],
                    "additionalProperties": False,
                },
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "heading": {"type": "string"},
                            "paragraphs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["heading", "paragraphs"],
                        "additionalProperties": False,
                    },
                },
                "conclusion": {"type": "string"},
            },
            "required": ["metadata", "sections", "conclusion"],
            "additionalProperties": False,
        },
    },
}

PARALLEL_TOOL_NAMES = (
    "save_background",
    "save_risks",
    "save_plan",
    "save_metrics",
    "save_summary",
)

PARALLEL_TOOLS = tuple({
    "type": "function",
    "function": {
        "name": name,
        "description": f"Save the {name.removeprefix('save_')} section.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Complete section content.",
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
} for name in PARALLEL_TOOL_NAMES)

LONG_TOOL_PAYLOAD = "".join(f"{index:04x}" for index in range(2500))
assert len(LONG_TOOL_PAYLOAD) == 10000

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a file from the repository and return its content.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Repository-relative path."}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


@dataclass(frozen=True)
class PacketQualityRule:
    """Packet-size gate applied to the non-empty target fragments.

    Packets are bucketed as tiny (1-4 chars), normal (5-200 chars), and large
    (>200 chars). Serving stacks legitimately differ in how they group tokens:
    some emit one token per packet (many tiny packets), others coalesce tokens
    into larger chunks. Both are acceptable as long as the stream is actually
    incremental, so tiny packets are not limited. A large packet means the
    target text was buffered and flushed in one piece instead of streamed.

    A distribution passes when it has at least ``normal_packet_min_count``
    normal packets and at most ``large_packet_max_count`` large packets.
    """

    normal_packet_min_count: int = 1
    large_packet_max_count: int = 0


PACKET_QUALITY_RULE = PacketQualityRule()


@dataclass(frozen=True)
class StreamScenario:
    """One streaming packet-size scenario.

    Add pure-content cases to ``CONTENT_STREAM_SCENARIOS`` and tool-call cases
    to ``TOOL_CALL_STREAM_SCENARIOS``. ``payload_overrides`` supports
    scenario-specific API fields without changing the shared test body.
    """

    name: str
    prompt: str
    quality_rule: PacketQualityRule
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: dict[str, Any] | None = None
    payload_overrides: dict[str, Any] = field(default_factory=dict)
    validate_each_tool_call: bool = False
    slow: bool = False


CONTENT_STREAM_SCENARIOS = (
    StreamScenario(
        name="01_01_essay_500_chars",
        prompt=(
            "请以《一次难忘的合作》为题，写一篇约500字的中文作文。"
            "直接输出作文正文，不要解释写作过程，不要使用 Markdown 代码块。"
        ),
        quality_rule=PACKET_QUALITY_RULE,
    ),
    StreamScenario(
        name="01_02_structured_json_1k",
        prompt=(
            "请只输出一个合法 JSON 对象，包含 title、summary、sections、metadata。"
            "sections 必须包含 8 个对象，每个对象包含 heading 和不少于100字的 "
            "description；整个 JSON 文本不少于1000个字符。不要使用 Markdown 代码块。"
        ),
        quality_rule=PACKET_QUALITY_RULE,
        payload_overrides={"response_format": {"type": "json_object"}},
    ),
)

TOOL_CALL_STREAM_SCENARIOS = (
    StreamScenario(
        name="01_03_tool_content_string_500_chars",
        prompt=(
            "请以《一次难忘的合作》为题，写一篇约500字的中文作文，并调用 "
            "save_content 工具保存完整作文。content 必须是完整作文正文；不要传入其他"
            "参数，也不要只在普通回复中输出作文。"
        ),
        quality_rule=PACKET_QUALITY_RULE,
        tools=(CONTENT_STRING_TOOL,),
        tool_choice={"type": "function", "function": {"name": "save_content"}},
    ),
    StreamScenario(
        name="01_04_tool_json_filename_content_500_chars",
        prompt=(
            "调用 write_file，把一篇约500字的中文产品说明写入 stream_500.txt。"
            "filename 必须精确为 stream_500.txt，content 必须包含完整正文，不要省略。"
        ),
        quality_rule=PACKET_QUALITY_RULE,
        tools=(FILENAME_CONTENT_JSON_TOOL,),
        tool_choice={"type": "function", "function": {"name": "write_file"}},
    ),
    StreamScenario(
        name="01_05_tool_string_10k_chars",
        prompt=(
            "调用 write_file 写入 stream_10k.txt。请把 <PAYLOAD> 与 </PAYLOAD> 之间的"
            "10000字符 ASCII 内容逐字符原样复制到 content；不能总结、改写、截断，也不能"
            "使用省略号或占位符。path 必须精确为 stream_10k.txt。\n<PAYLOAD>"
            f"{LONG_TOOL_PAYLOAD}</PAYLOAD>"
        ),
        quality_rule=PACKET_QUALITY_RULE,
        tools=(PATH_CONTENT_TOOL,),
        tool_choice={"type": "function", "function": {"name": "write_file"}},
        payload_overrides={"max_tokens": 16384},
        slow=True,
    ),
    StreamScenario(
        name="01_08_reasoning_then_tool_call",
        prompt=(
            "先仔细分析一个跨团队发布计划需要考虑的依赖、风险、回滚、监控和验收标准，"
            "完成推理后调用 write_file，把不少于500字的最终计划写入 reasoning_plan.txt。"
            "path 必须精确为 reasoning_plan.txt，不要只返回普通文本。"
        ),
        quality_rule=PACKET_QUALITY_RULE,
        tools=(PATH_CONTENT_TOOL,),
        payload_overrides={"max_tokens": 8192},
    ),
)

CONTENT_SCENARIO_PARAMS = tuple(
    pytest.param(scenario, id=scenario.name)
    for scenario in CONTENT_STREAM_SCENARIOS
)

TOOL_CALL_SCENARIO_PARAMS = tuple(
    pytest.param(scenario, marks=pytest.mark.slow, id=scenario.name)
    if scenario.slow
    else pytest.param(scenario, id=scenario.name)
    for scenario in TOOL_CALL_STREAM_SCENARIOS
)

CONTENT_SCENARIO_RUNS = int(os.environ.get("M3_STREAM_CONTENT_RUNS", "5"))
if CONTENT_SCENARIO_RUNS < 1:
    raise ValueError("M3_STREAM_CONTENT_RUNS must be at least 1")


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


_FALLBACK_STATS_PATH = (
    Path(__file__).parent
    / "logs"
    / f"stream_stats_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl"
)


def _text_length(value: Any) -> int:
    return len(value) if isinstance(value, str) else 0


def _packet_kind(chunk: dict[str, Any]) -> str:
    if chunk.get("_done"):
        return "done"
    if "_event" in chunk:
        return "event"
    if "_raw" in chunk:
        return "raw"
    if chunk.get("choices"):
        return "data"
    if chunk.get("usage"):
        return "usage"
    return "metadata"


def _collect_packet_lengths(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one length record for every received stream packet."""
    packets = []
    for packet_index, chunk in enumerate(chunks):
        reasoning_content_chars = 0
        content_chars = 0
        tool_call_name_chars = 0
        tool_call_arguments_chars = 0
        tool_call_arguments_chars_by_index: dict[str, int] = {}
        finish_reasons = []

        if isinstance(chunk, dict):
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    delta = {}
                reasoning_content_chars += _text_length(
                    delta.get("reasoning_content")
                )
                content_chars += _text_length(delta.get("content"))
                for tool_call in delta.get("tool_calls") or []:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function") or {}
                    if isinstance(function, dict):
                        tool_call_name_chars += _text_length(function.get("name"))
                        argument_chars = _text_length(function.get("arguments"))
                        tool_call_arguments_chars += argument_chars
                        tool_index = str(tool_call.get("index", 0))
                        tool_call_arguments_chars_by_index[tool_index] = (
                            tool_call_arguments_chars_by_index.get(tool_index, 0)
                            + argument_chars
                        )
                if choice.get("finish_reason") is not None:
                    finish_reasons.append(choice["finish_reason"])

        packets.append({
            "packet_index": packet_index,
            "packet_kind": _packet_kind(chunk) if isinstance(chunk, dict) else "unknown",
            "reasoning_content_chars": reasoning_content_chars,
            "content_chars": content_chars,
            "tool_call_name_chars": tool_call_name_chars,
            "tool_call_arguments_chars": tool_call_arguments_chars,
            "tool_call_arguments_chars_by_index": tool_call_arguments_chars_by_index,
            "finish_reasons": finish_reasons,
        })
    return packets


def _percentile(sorted_values: list[int], quantile: float) -> int:
    if not sorted_values:
        return 0
    index = round((len(sorted_values) - 1) * quantile)
    return sorted_values[index]


def _bucket_hits(lengths: list[int]) -> dict[str, int]:
    """Count non-empty packet lengths in fixed user-facing buckets.

    Boundaries are ``<10``, ``[10,20)``, ``[20,50)``, ``[50,100)``,
    ``[100,200]``, and ``>200`` so every integer length is counted once.
    """
    buckets = {
        "<10": 0,
        "10-20": 0,
        "20-50": 0,
        "50-100": 0,
        "100-200": 0,
        ">200": 0,
    }
    for length in lengths:
        if length <= 0:
            continue
        if length < 10:
            buckets["<10"] += 1
        elif length < 20:
            buckets["10-20"] += 1
        elif length < 50:
            buckets["20-50"] += 1
        elif length < 100:
            buckets["50-100"] += 1
        elif length <= 200:
            buckets["100-200"] += 1
        else:
            buckets[">200"] += 1
    return buckets


def _quality_buckets(lengths: list[int]) -> dict[str, Any]:
    non_empty_lengths = [length for length in lengths if length > 0]
    measured_packet_count = len(non_empty_lengths)
    measured_chars = sum(non_empty_lengths)
    ranges = {
        "tiny_1_4": [length for length in non_empty_lengths if length <= 4],
        "normal_5_200": [
            length for length in non_empty_lengths if 5 <= length <= 200
        ],
        "large_gt_200": [length for length in non_empty_lengths if length > 200],
    }
    buckets = {}
    for name, bucket_lengths in ranges.items():
        packet_count = len(bucket_lengths)
        char_count = sum(bucket_lengths)
        buckets[name] = {
            "packet_count": packet_count,
            "packet_ratio": round(
                packet_count / measured_packet_count, 6
            ) if measured_packet_count else 0,
            "char_count": char_count,
            "char_ratio": round(char_count / measured_chars, 6) if measured_chars else 0,
        }
    return {
        "measured_packet_count": measured_packet_count,
        "measured_chars": measured_chars,
        "buckets": buckets,
    }


def _summarize_values(lengths: list[int]) -> dict[str, Any]:
    sorted_lengths = sorted(lengths)
    non_empty_lengths = [length for length in lengths if length > 0]
    distribution = Counter(lengths)
    total_chars = sum(lengths)
    non_empty_mean = (
        sum(non_empty_lengths) / len(non_empty_lengths)
        if non_empty_lengths
        else 0
    )
    non_empty_variance = (
        sum((length - non_empty_mean) ** 2 for length in non_empty_lengths)
        / len(non_empty_lengths)
        if non_empty_lengths
        else 0
    )
    return {
        "packet_count": len(lengths),
        "non_empty_packet_count": len(non_empty_lengths),
        "total_chars": total_chars,
        "min_chars": min(lengths, default=0),
        "max_chars": max(lengths, default=0),
        "mean_chars": round(total_chars / len(lengths), 2) if lengths else 0,
        "non_empty_mean_chars": round(non_empty_mean, 2),
        "coefficient_of_variation": (
            round(math.sqrt(non_empty_variance) / non_empty_mean, 4)
            if non_empty_mean
            else 0
        ),
        "p50_chars": _percentile(sorted_lengths, 0.50),
        "p90_chars": _percentile(sorted_lengths, 0.90),
        "p99_chars": _percentile(sorted_lengths, 0.99),
        "bucket_hits": _bucket_hits(lengths),
        "quality_buckets": _quality_buckets(lengths),
        "length_distribution": {
            str(length): distribution[length] for length in sorted(distribution)
        },
    }


def _summarize_lengths(
    packets: list[dict[str, Any]], field_name: str
) -> dict[str, Any]:
    return _summarize_values([int(packet[field_name]) for packet in packets])


def _summarize_tool_arguments_by_index(
    packets: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    tool_indices = sorted({
        tool_index
        for packet in packets
        for tool_index in packet["tool_call_arguments_chars_by_index"]
    }, key=lambda value: (0, int(value)) if value.isdigit() else (1, value))
    return {
        tool_index: _summarize_values([
            packet["tool_call_arguments_chars_by_index"].get(tool_index, 0)
            for packet in packets
        ])
        for tool_index in tool_indices
    }


def _quality_rule_dict(rule: PacketQualityRule) -> dict[str, int]:
    return {
        "normal_packet_min_count": rule.normal_packet_min_count,
        "large_packet_max_count": rule.large_packet_max_count,
    }


def _evaluate_distribution(
    distribution: dict[str, Any], rule: PacketQualityRule
) -> dict[str, Any]:
    quality = distribution["quality_buckets"]
    if quality["measured_packet_count"] == 0:
        return {
            "status": "FAIL",
            "reason": "no_non_empty_target_fragments",
            "rule": _quality_rule_dict(rule),
            "checks": {},
        }

    buckets = quality["buckets"]
    normal_count = buckets["normal_5_200"]["packet_count"]
    large_count = buckets["large_gt_200"]["packet_count"]
    checks = {
        "normal_packet_count": {
            "actual": normal_count,
            "operator": ">=",
            "threshold": rule.normal_packet_min_count,
            "passed": normal_count >= rule.normal_packet_min_count,
        },
        "large_packet_count": {
            "actual": large_count,
            "operator": "<=",
            "threshold": rule.large_packet_max_count,
            "passed": large_count <= rule.large_packet_max_count,
        },
    }
    return {
        "status": "PASS" if all(check["passed"] for check in checks.values()) else "FAIL",
        "reason": None,
        "rule": _quality_rule_dict(rule),
        "checks": checks,
        # Ratios are informational only and do not affect the result.
        "ratios": {
            "tiny_packet_ratio": buckets["tiny_1_4"]["packet_ratio"],
            "normal_packet_ratio": buckets["normal_5_200"]["packet_ratio"],
            "large_packet_ratio": buckets["large_gt_200"]["packet_ratio"],
            "max_packet_chars": distribution["max_chars"],
        },
    }


def _stats_log_path() -> Path:
    override = os.environ.get("M3_STREAM_STATS_LOG")
    if override:
        path = Path(override).expanduser().resolve()
        worker_id = os.environ.get("PYTEST_XDIST_WORKER")
        if worker_id and worker_id != "master":
            path = path.with_name(f"{path.stem}_{worker_id}{path.suffix}")
        return path

    if helpers.RUN_LOG_PATH is not None:
        run_log_path = Path(helpers.RUN_LOG_PATH)
        return run_log_path.with_name(
            f"{run_log_path.stem}_stream_stats{run_log_path.suffix}"
        )
    return _FALLBACK_STATS_PATH


def _write_stats_record(record: dict[str, Any]) -> Path:
    path = _stats_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        stream.flush()
    return path


def _build_distributions(packets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "reasoning_content_chars": _summarize_lengths(
            packets, "reasoning_content_chars"
        ),
        "content_chars": _summarize_lengths(packets, "content_chars"),
        "tool_call_name_chars": _summarize_lengths(
            packets, "tool_call_name_chars"
        ),
        "tool_call_arguments_chars": _summarize_lengths(
            packets, "tool_call_arguments_chars"
        ),
    }


def _build_stats_record(
    scenario: StreamScenario, result: dict[str, Any]
) -> dict[str, Any]:
    packets = _collect_packet_lengths(result.get("chunks") or [])
    distributions = _build_distributions(packets)
    by_index = _summarize_tool_arguments_by_index(packets)
    overall_evaluation = _evaluate_distribution(
        distributions["tool_call_arguments_chars"], scenario.quality_rule
    )
    index_evaluations = (
        {
            tool_index: _evaluate_distribution(distribution, scenario.quality_rule)
            for tool_index, distribution in by_index.items()
        }
        if scenario.validate_each_tool_call
        else {}
    )
    quality_statuses = [overall_evaluation["status"]]
    quality_statuses.extend(
        evaluation["status"] for evaluation in index_evaluations.values()
    )
    return {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "category": "tool_call",
        "scenario": scenario.name,
        "run_count": 1,
        "trace_id": result.get("trace_id"),
        "trace_ids": [result.get("trace_id")],
        "packet_count": len(packets),
        "packets": packets,
        "distributions": distributions,
        "tool_call_argument_distributions_by_index": by_index,
        "quality_evaluation": {
            "status": (
                "PASS"
                if all(status == "PASS" for status in quality_statuses)
                else "FAIL"
            ),
            "target_field": "tool_call_arguments_chars",
            "overall": overall_evaluation,
            "by_tool_call_index": index_evaluations,
        },
    }


def _build_content_aggregate_stats_record(
    scenario: StreamScenario,
    results: list[dict[str, Any]],
    requested_run_count: int,
) -> dict[str, Any]:
    aggregate_packets = []
    run_summaries = []
    trace_ids = []
    for run_index, result in enumerate(results, start=1):
        packets = _collect_packet_lengths(result.get("chunks") or [])
        aggregate_packets.extend({
            **packet,
            "run_index": run_index,
        } for packet in packets)
        trace_id = result.get("trace_id")
        trace_ids.append(trace_id)
        run_summaries.append({
            "run_index": run_index,
            "trace_id": trace_id,
            "packet_count": len(packets),
            "distributions": _build_distributions(packets),
        })

    distributions = _build_distributions(aggregate_packets)
    overall_evaluation = _evaluate_distribution(
        distributions["content_chars"], scenario.quality_rule
    )
    return {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "category": "content",
        "scenario": scenario.name,
        "run_count": len(results),
        "requested_run_count": requested_run_count,
        "trace_ids": trace_ids,
        "packet_count": len(aggregate_packets),
        "packets": aggregate_packets,
        "runs": run_summaries,
        "distributions": distributions,
        "tool_call_argument_distributions_by_index": {},
        "quality_evaluation": {
            "status": overall_evaluation["status"],
            "target_field": "content_chars",
            "overall": overall_evaluation,
            "by_tool_call_index": {},
        },
    }


def _print_distribution(record: dict[str, Any], stats_path: Path) -> None:
    output = {
        "category": record["category"],
        "scenario": record["scenario"],
        "run_count": record["run_count"],
        "trace_id": record.get("trace_id"),
        "trace_ids": record.get("trace_ids"),
        "packet_count": record["packet_count"],
        "distributions": record["distributions"],
        "tool_call_argument_distributions_by_index": (
            record["tool_call_argument_distributions_by_index"]
        ),
        "quality_evaluation": record["quality_evaluation"],
        "stats_log": str(stats_path),
    }
    print(f"\n[m3_stream_stats] {json.dumps(output, ensure_ascii=False)}")


def _assert_packet_quality(record: dict[str, Any]) -> None:
    evaluation = record["quality_evaluation"]
    assert evaluation["status"] == "PASS", (
        f"{record['scenario']}: packet quality FAIL; "
        f"target={evaluation['target_field']}; "
        f"overall={evaluation['overall']}; "
        f"by_tool_call_index={evaluation['by_tool_call_index']}"
    )


def _build_payload(scenario: StreamScenario) -> dict[str, Any]:
    payload = {
        "messages": oai_simple_messages(scenario.prompt),
        "max_tokens": 4096,
        "thinking": {"type": "adaptive"},
    }
    if scenario.tools:
        payload["tools"] = list(scenario.tools)
    if scenario.tool_choice is not None:
        payload["tool_choice"] = scenario.tool_choice
    payload.update(scenario.payload_overrides)
    return payload


def _gzip_long_agent_context_payload() -> dict[str, Any]:
    """Agent-style request of ~420 KB: tools plus four read_file tool results."""
    messages = [
        {"role": "system", "content": "You are a coding assistant working inside a repository."},
        {"role": "user", "content": "Read the service modules, then wait for my next instruction."},
    ]
    for n, module in enumerate(("auth", "billing", "search", "storage")):
        source = "\n".join(
            f"def handle_{module}_{i:04d}(request, retries={i % 5}):\n"
            f'    logging.info("{module} handler %d", {i})\n'
            f'    return dispatch(request, route="/{module}/{i}", retries=retries)\n'
            for i in range(650)
        )
        messages += [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call_read_{n}",
                "type": "function",
                "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": f"services/{module}/handlers.py"}),
                },
            }]},
            {"role": "tool", "tool_call_id": f"call_read_{n}", "content": source},
        ]
    messages.append({"role": "user", "content": "All files are read. Reply only with: done"})
    return {"messages": messages, "tools": [READ_FILE_TOOL]}


def _gzip_large_image_payload() -> dict[str, Any]:
    """Multimodal request whose body stays ~9 MB after compression."""
    return {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": size_fixture_data_url("image_9mb.png")}},
        {"type": "text", "text": "What is the dominant color of this image? Answer in one word."},
    ]}]}


def _stream_prompt_tokens(result: dict[str, Any]) -> Any:
    """prompt_tokens of the last usage chunk of a stream, or None without one."""
    usage_chunks = [c for c in result["chunks"] if c.get("usage")]
    return usage_chunks[-1]["usage"].get("prompt_tokens") if usage_chunks else None


def _assert_gzip_matches_plain(case_id: str, payload: dict[str, Any]) -> None:
    """Send the payload uncompressed and then gzip-compressed, and compare the two.

    The gzip request must complete as a normal stream and report the same
    prompt_tokens as the uncompressed one, which shows the server decoded the
    original body. An endpoint served by several backends may count the same body
    differently, so on a mismatch both requests are sent once more and the case
    passes when any gzip count equals any uncompressed count. The full SSE contract is left to
    02_12, so stream-format defects unrelated to request encoding do not fail
    these cases.
    """
    plain = oai_chat(copy.deepcopy(payload), stream=True)
    assert plain["status"] == 200, (
        f"{case_id} uncompressed baseline failed with HTTP {plain['status']}: "
        f"{str(plain.get('body'))[:300]}"
    )
    plain_tokens = [_stream_prompt_tokens(plain)]
    assert plain_tokens[0] is not None, f"{case_id} uncompressed baseline has no usage chunk"
    result = oai_chat(copy.deepcopy(payload), stream=True, gzip_body=True)
    context = f"{case_id} trace_id={result.get('trace_id')}, request_encoding={result.get('request_encoding')}"
    assert result["status"] == 200, (
        f"{context}: gzip request body rejected with HTTP {result['status']} while the "
        f"uncompressed body succeeded: {str(result.get('body'))[:300]}"
    )
    assert_oai_stream_success(result)
    gzip_tokens = [_stream_prompt_tokens(result)]
    assert gzip_tokens[0] is not None, f"{context}: no usage chunk in the gzip stream"
    if gzip_tokens[0] != plain_tokens[0]:
        for tokens, gzip_body in ((plain_tokens, False), (gzip_tokens, True)):
            retry = oai_chat(copy.deepcopy(payload), stream=True, gzip_body=gzip_body)
            if retry["status"] == 200:
                tokens.append(_stream_prompt_tokens(retry))
    assert set(gzip_tokens) & set(plain_tokens), (
        f"{context}: gzip prompt_tokens {gzip_tokens} never match the uncompressed "
        f"requests ({plain_tokens}), so the decoded body is not the original"
    )


class TestSSEStream:
    """SSE streaming protocol validation."""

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
        "name,payload,finish", SSE_CONTRACT_SCENARIOS, ids=[sc[0] for sc in SSE_CONTRACT_SCENARIOS],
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

    def test_02_14_stream_omitted_returns_json(self):
        """Omitting stream returns one complete JSON object (assert_chat_completion_strict)."""
        payload = {"messages": oai_simple_messages("Reply only with: hello")}
        assert "stream" not in payload
        result = oai_chat_verbatim(payload)
        assert_chat_completion_strict(result, msg="02_14")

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

    def test_02_26_reasoning_content_and_tool_calls_not_coexist_in_chunk(self):
        """A delta with tool_calls carries no reasoning_content, checked over 10 runs.

        The prompt asks for reasoning followed directly by a tool call, so the stream
        crosses the reasoning-to-tool-call boundary. A reasoning tail merged into a
        tool-call delta only appears on some responses, so the request is sent 10 times
        and the first violating run fails the case. reasoning_content must be absent or
        null; an empty string counts as present. Skip if no choice emits non-empty
        reasoning followed by a tool call within the same response.
        """
        payload = {
            "messages": oai_simple_messages(
                "Think step by step: which planet in the solar system has the most known moons? "
                "Then call echo with text set to that planet's name. "
                "Do not write any text before or after the tool call."
            ),
            "tools": [ECHO_TOOL],
            "reasoning_effort": "high",
        }
        run_count = 10
        reasoning_runs = tool_runs = transition_runs = 0
        for run_idx in range(1, run_count + 1):
            result = oai_chat(copy.deepcopy(payload), stream=True)
            assert_oai_stream_success(result)

            reasoning_choices = set()
            saw_tool = saw_transition = False
            for idx, chunk in enumerate(stream_data_chunks(result)):
                for choice in chunk.get("choices") or []:
                    index = choice.get("index", 0)
                    delta = choice.get("delta") or {}
                    reasoning = delta.get("reasoning_content")
                    if delta.get("tool_calls"):
                        assert reasoning is None, (
                            f"02_26 run {run_idx} of {run_count} trace_id={result.get('trace_id')} "
                            f"chunk={idx} choice={index}: tool_calls and reasoning_content "
                            f"in the same delta: {delta!r}"
                        )
                        saw_tool = True
                        if index in reasoning_choices:
                            saw_transition = True
                    elif reasoning:
                        reasoning_choices.add(index)

            reasoning_runs += bool(reasoning_choices)
            tool_runs += saw_tool
            transition_runs += saw_transition

        if not transition_runs:
            pytest.skip(
                f"02_26 no reasoning-to-tool transition in {run_count} runs "
                f"(reasoning={reasoning_runs}, tool_calls={tool_runs}, transitions=0)"
            )


class TestGzipRequestBody:
    """Request bodies sent with Content-Encoding: gzip behave like uncompressed ones."""

    def test_02_21_gzip_request_body_stream(self):
        """Short streaming request: the gzip body succeeds with the same prompt_tokens."""
        _assert_gzip_matches_plain("02_21", {"messages": oai_simple_messages("Reply only with: hello")})

    def test_02_22_gzip_request_body_long_agent_context(self):
        """~420 KB agent request that compresses to a small fraction of its size.

        A server that limits the decompression ratio or the decoded size may reject it.
        """
        _assert_gzip_matches_plain("02_22", _gzip_long_agent_context_payload())

    def test_02_23_gzip_request_body_large_image(self):
        """~9 MB image that stays large after compression; exercises request-size limits (HTTP 413)."""
        _assert_gzip_matches_plain("02_23", _gzip_large_image_payload())

    def test_02_24_truncated_gzip_request_body_rejected(self):
        """A truncated gzip body is rejected with a 4xx error, not a 5xx or a 200."""
        payload = {"messages": oai_simple_messages("Reply only with: hello")}
        encoded = gzip.compress(json.dumps({"model": helpers.MODEL, **payload}).encode("utf-8"))
        result = oai_chat_verbatim(
            payload, body=encoded[: len(encoded) // 2], headers={"Content-Encoding": "gzip"},
        )
        assert 400 <= result["status"] < 500, (
            f"02_24 trace_id={result.get('trace_id')}: a truncated gzip body should be rejected "
            f"with a 4xx error, got HTTP {result['status']}: {str(result.get('body'))[:300]}"
        )


MODEL_VERSION_HEADER = "X-Model-Version"
MODEL_VERSION_PATTERN = re.compile(r"^MiniMaxAI/MiniMax-M4-.+$")


def _assert_model_version_header(result: dict[str, Any], case_id: str) -> None:
    """Assert response carries X-Model-Version matching MiniMaxAI/MiniMax-M4-*."""
    headers = {
        str(k).lower(): v
        for k, v in (result.get("response_headers") or {}).items()
    }
    context = f"{case_id} trace_id={result.get('trace_id')}"
    assert MODEL_VERSION_HEADER.lower() in headers, (
        f"{context}: missing required response header {MODEL_VERSION_HEADER!r}; "
        f"received headers={sorted(headers)}"
    )
    raw_value = headers[MODEL_VERSION_HEADER.lower()]
    value = raw_value.strip() if isinstance(raw_value, str) else ""
    assert MODEL_VERSION_PATTERN.fullmatch(value), (
        f"{context}: response header {MODEL_VERSION_HEADER!r} must match "
        f"'MiniMaxAI/MiniMax-M4-*' (non-empty suffix), got {raw_value!r}"
    )


class TestResponseHeaders:
    """Response header checks."""

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_02_25_response_header_model_version(self, stream: bool):
        """Response must carry X-Model-Version matching MiniMaxAI/MiniMax-M4-*."""
        result = oai_chat(
            {"messages": oai_simple_messages("Reply only with: hello")},
            stream=stream,
        )
        if stream:
            assert_oai_stream_success(result)
        else:
            assert_oai_success(result)
        _assert_model_version_header(result, f"02_25 stream={stream}")


class TestContentStreamPacketLengthDistribution:
    """Run pure-content scenarios repeatedly, then aggregate packet statistics."""

    @pytest.mark.parametrize(
        "scenario",
        CONTENT_SCENARIO_PARAMS,
    )
    def test_content_stream_packet_length_distribution(
        self, scenario: StreamScenario
    ):
        results = []
        for _ in range(CONTENT_SCENARIO_RUNS):
            result = oai_chat(_build_payload(scenario), stream=True)
            results.append(result)

        record = _build_content_aggregate_stats_record(
            scenario,
            results,
            requested_run_count=CONTENT_SCENARIO_RUNS,
        )
        stats_path = _write_stats_record(record)
        _print_distribution(record, stats_path)
        _assert_packet_quality(record)


class TestToolCallStreamPacketLengthDistribution:
    """Run tool-call scenarios once and record packet statistics."""

    @pytest.mark.parametrize(
        "scenario",
        TOOL_CALL_SCENARIO_PARAMS,
    )
    def test_tool_call_stream_packet_length_distribution(
        self, scenario: StreamScenario
    ):
        result = oai_chat(_build_payload(scenario), stream=True)
        record = _build_stats_record(scenario, result)
        stats_path = _write_stats_record(record)
        _print_distribution(record, stats_path)
        _assert_packet_quality(record)

