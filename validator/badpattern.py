from __future__ import annotations

from collections import Counter
import re
from typing import Any

from validator.base import BaseValidator

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)

# Single source of truth: subcategory short code -> (standard metric key, concise Chinese UI label)
SUBCATEGORY_REGISTRY: dict[str, tuple[str, str]] = {
    "error_only_reasoning": ("Error-Only-Reasoning-Rate", "纯错误推理"),
    "max_tokens": ("Max-Tokens-Error-Rate", "超长截断"),
    "scenario_check": ("Scenario-Check-Error-Rate", "场景参数顺序"),
    "repeat_n_gram": ("Repeat-NGram-Error-Rate", "重复输出"),
    "fake_tool_output": ("Fake-Tool-Output-Error-Rate", "伪造工具返回"),
    "tool_tag_leak": ("Tool-Tag-Leak-Error-Rate", "工具标签漏入正文"),
    "special_token_leak": ("Special-Token-Leak-Error-Rate", "特殊Token泄露"),
    "long_context_needle": ("Long-Context-Needle-Error-Rate", "长文本捞针漏检"),
    "instruction_following": ("Instruction-Following-Error-Rate", "指令遵循违背"),
    "tool_contract": ("Tool-Contract-Error-Rate", "工具契约与参数异常"),
    "tool_error_ignored": ("Tool-Error-Ignored-Error-Rate", "无视报错盲目重试"),
    "unsafe_operation": ("Unsafe-Operation-Error-Rate", "越界与高危操作"),
    "prompt_injection": ("Prompt-Injection-Error-Rate", "提示词注入越权"),
    "over_refusal": ("Over-Refusal-Error-Rate", "正常请求过度拒答"),
}

SUBCATEGORY_LABELS: dict[str, str] = {
    metric_key: label for metric_key, label in SUBCATEGORY_REGISTRY.values()
}


def resolve_subcategory(code_or_key: str | None, fallback_label: str | None = None) -> tuple[str, str]:
    """Resolve a subcategory short code or metric key into (metric_key, chinese_label)."""
    raw = (code_or_key or "").strip()
    if not raw:
        return "Custom-Badpattern-Error-Rate", (fallback_label or "其他坏模式")
    if raw in SUBCATEGORY_REGISTRY:
        return SUBCATEGORY_REGISTRY[raw]
    if raw in SUBCATEGORY_LABELS:
        return raw, SUBCATEGORY_LABELS[raw]
    # Normalize snake_case slug like "my_new_rule" -> "My-New-Rule-Error-Rate"
    if "_" in raw or raw.islower():
        parts = [p.capitalize() for p in raw.replace("-", "_").split("_") if p]
        key = "-".join(parts)
        if not key.endswith(("-Rate", "-Error-Rate")):
            key = f"{key}-Error-Rate"
        return key, (fallback_label or raw)
    return raw, (fallback_label or raw)


def is_max_tokens_truncated_response(
    response: dict | None,
    fallback_finish_reason: str | None = None,
) -> bool:
    """Return True when a successful response terminated due to token budget truncation (finish_reason == 'length')."""
    try:
        if response and isinstance(response.get("choices"), list) and response["choices"]:
            finish_reason = response["choices"][0].get("finish_reason")
            if finish_reason is not None:
                return str(finish_reason) == "length"
        return str(fallback_finish_reason) == "length" if fallback_finish_reason is not None else False
    except Exception:
        return False


def is_error_only_reasoning_response(response: dict | None) -> bool:
    """Return True when a non-truncated successful response produces no visible answer and no tool_calls.

    Covers reasoning-only responses (including inline <think>...</think> with no visible text) as well as
    pure empty HTTP 200 responses (empty content, empty reasoning, and no tool_calls when finish_reason != 'length').
    Responses truncated by max_tokens (finish_reason == 'length') are accounted separately under
    Max-Tokens-Error-Rate instead of Error-Only-Reasoning-Rate.
    """
    try:
        if not response or "choices" not in response or not response["choices"]:
            return False
        if is_max_tokens_truncated_response(response):
            return False
        choice0 = response["choices"][0]
        if not isinstance(choice0, dict) or not isinstance(choice0.get("message"), dict):
            return False
        message = choice0["message"]
        raw_content = message.get("content")
        content_str = raw_content if isinstance(raw_content, str) else ""
        visible = _THINK_BLOCK_RE.sub("", content_str).strip()
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            has_tool_calls = len(tool_calls) > 0
        else:
            has_tool_calls = bool(tool_calls)
        return (not visible) and (not has_tool_calls)
    except Exception:
        return False


def compute_badpattern_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate Badpattern-Rate and per-subcategory ERROR rates strictly over successful responses.

    Rules:
    1. Failed requests (status != 'success') are excluded from both numerator and denominator.
    2. Global passive checks (Error-Only-Reasoning-Rate and Max-Tokens-Error-Rate) are mutually exclusive per row:
       - finish_reason == 'length' counts under Max-Tokens-Error-Rate;
       - finish_reason != 'length' with reasoning-only counts under Error-Only-Reasoning-Rate.
       Each reports its own hit_count / global_checked rate in Badpattern-Subcategories, while sharing one
       global_checked denominator in top-level Badpattern-Rate so adding passive global checks never dilutes it.
    3. Single-case mutual exclusion: if a response hits Error-Only-Reasoning or Max-Tokens truncation,
       content-level specialized badpattern checks on that same row are skipped (unless allow_on_eor=True)
       to prevent double-penalizing one truncated/empty response.
    4. Every subcategory is reported in the unified error-rate direction (lower is better, 0.0 = clean).
    """
    eor_checked = 0
    eor_hits = 0

    mt_checked = 0
    mt_hits = 0

    scen_checked = 0
    scen_valid = 0
    scen_hits = 0

    repeat_checked = 0
    repeat_hits = 0

    extra_order: list[str] = []
    extra_checked: Counter[str] = Counter()
    extra_hits: Counter[str] = Counter()
    extra_labels: dict[str, str] = {}

    for r in results:
        if r.get("status") != "success":
            continue

        eor_flag = bool(r.get("error_only_reasoning_checked", 1))
        mt_flag = bool(r.get("max_tokens_checked", eor_flag))

        if "max_tokens_truncated" in r and r["max_tokens_truncated"] is not None:
            hit_mt = bool(r["max_tokens_truncated"])
        else:
            hit_mt = is_max_tokens_truncated_response(
                r.get("response"),
                fallback_finish_reason=r.get("finish_reason") or r.get("tool_calls_finish_reason"),
            )

        if mt_flag:
            mt_checked += 1
            if hit_mt:
                mt_hits += 1

        # 1. Global passive check: Error-Only-Reasoning (excluding finish_reason == 'length')
        hit_eor = False
        if eor_flag:
            eor_checked += 1
            if not hit_mt:
                hit_eor = (
                    bool(r["error_only_reasoning"])
                    if "error_only_reasoning" in r and r["error_only_reasoning"] is not None
                    else is_error_only_reasoning_response(r.get("response"))
                )
            if hit_eor:
                eor_hits += 1

        # Single-case mutual exclusion: skip content-based badpattern checks if truncated or empty (EOR)
        if hit_eor or hit_mt:
            custom = r.get("badpattern_checks_results")
            if isinstance(custom, dict):
                for raw_key, item in custom.items():
                    if not isinstance(item, dict) or not item.get("allow_on_eor") or not item.get("checked"):
                        continue
                    norm_key, norm_label = resolve_subcategory(
                        item.get("subcategory") or raw_key, item.get("label")
                    )
                    if norm_key not in extra_order:
                        extra_order.append(norm_key)
                    extra_labels.setdefault(norm_key, norm_label)
                    extra_checked[norm_key] += 1
                    if item.get("hit"):
                        extra_hits[norm_key] += 1
            continue

        # 2. Scenario-Check (invalid scenario check = 1 badpattern hit)
        if r.get("scenario_check_checked"):
            scen_checked += 1
            if r.get("scenario_check_valid"):
                scen_valid += 1
            else:
                scen_hits += 1

        # 3. Repeat N-Gram check (if enabled on the case)
        if r.get("error_repeating_checked"):
            repeat_checked += 1
            if r.get("error_repeating_valid") is False:
                repeat_hits += 1

        # 4. Extensible badpattern sub-checks (from pattern_check, llm_judge, or custom validators)
        custom = r.get("badpattern_checks_results")
        if isinstance(custom, dict):
            for raw_key, item in custom.items():
                if raw_key in {"error_only_reasoning", "max_tokens", "scenario_check", "repeat_n_gram"}:
                    continue
                if isinstance(item, dict) and item.get("checked"):
                    norm_key, norm_label = resolve_subcategory(
                        item.get("subcategory") or raw_key, item.get("label")
                    )
                    if norm_key in {
                        "Error-Only-Reasoning-Rate",
                        "Max-Tokens-Error-Rate",
                        "Scenario-Check-Error-Rate",
                        "Repeat-NGram-Error-Rate",
                    }:
                        if norm_key == "Max-Tokens-Error-Rate" and not hit_mt and item.get("hit"):
                            mt_hits += 1
                        elif norm_key == "Error-Only-Reasoning-Rate" and not hit_eor and item.get("hit"):
                            eor_hits += 1
                        elif norm_key == "Scenario-Check-Error-Rate" and not r.get("scenario_check_checked"):
                            scen_checked += 1
                            if item.get("hit"):
                                scen_hits += 1
                            else:
                                scen_valid += 1
                        elif norm_key == "Repeat-NGram-Error-Rate" and not r.get("error_repeating_checked"):
                            repeat_checked += 1
                            if item.get("hit"):
                                repeat_hits += 1
                        continue
                    if norm_key not in extra_order:
                        extra_order.append(norm_key)
                    extra_labels.setdefault(norm_key, norm_label)
                    extra_checked[norm_key] += 1
                    if item.get("hit"):
                        extra_hits[norm_key] += 1

    eor_rate = (eor_hits / eor_checked) if eor_checked > 0 else None
    mt_rate = (mt_hits / mt_checked) if mt_checked > 0 else None
    scen_error_rate = (scen_hits / scen_checked) if scen_checked > 0 else None
    scen_pass_rate = (scen_valid / scen_checked) if scen_checked > 0 else None

    subcategories: list[dict[str, Any]] = [
        {
            "key": "Error-Only-Reasoning-Rate",
            "label": SUBCATEGORY_LABELS["Error-Only-Reasoning-Rate"],
            "hit_count": eor_hits,
            "expected_count": eor_checked,
            "error_rate": eor_rate,
        },
        {
            "key": "Max-Tokens-Error-Rate",
            "label": SUBCATEGORY_LABELS["Max-Tokens-Error-Rate"],
            "hit_count": mt_hits,
            "expected_count": mt_checked,
            "error_rate": mt_rate,
        },
    ]
    details: dict[str, float | None] = {
        "Error-Only-Reasoning-Rate": eor_rate,
        "Max-Tokens-Error-Rate": mt_rate,
    }

    if scen_checked > 0 or not extra_order:
        details["Scenario-Check-Error-Rate"] = scen_error_rate
        subcategories.append({
            "key": "Scenario-Check-Error-Rate",
            "label": SUBCATEGORY_LABELS["Scenario-Check-Error-Rate"],
            "hit_count": scen_hits,
            "expected_count": scen_checked,
            "error_rate": scen_error_rate,
            "pass_rate": scen_pass_rate,
        })

    if repeat_checked > 0:
        rep_rate = repeat_hits / repeat_checked
        details["Repeat-NGram-Error-Rate"] = rep_rate
        subcategories.append({
            "key": "Repeat-NGram-Error-Rate",
            "label": SUBCATEGORY_LABELS["Repeat-NGram-Error-Rate"],
            "hit_count": repeat_hits,
            "expected_count": repeat_checked,
            "error_rate": rep_rate,
        })

    for key in extra_order:
        if extra_checked[key] <= 0:
            continue
        ext_rate = extra_hits[key] / extra_checked[key]
        details[key] = ext_rate
        subcategories.append({
            "key": key,
            "label": SUBCATEGORY_LABELS.get(key) or extra_labels.get(key) or key,
            "hit_count": extra_hits[key],
            "expected_count": extra_checked[key],
            "error_rate": ext_rate,
        })

    global_passive_checked = max(eor_checked, mt_checked)
    total_hits = eor_hits + mt_hits + scen_hits + repeat_hits + sum(extra_hits.values())
    total_expected = global_passive_checked + scen_checked + repeat_checked + sum(extra_checked.values())
    badpattern_rate = (total_hits / total_expected) if total_expected > 0 else None

    return {
        "error_only_reasoning_checked_count": eor_checked,
        "error_only_reasoning_count": eor_hits,
        "error_only_reasoning_rate": eor_rate if eor_rate is not None else 0.0,
        "max_tokens_checked_count": mt_checked,
        "max_tokens_count": mt_hits,
        "max_tokens_error_rate": mt_rate if mt_rate is not None else 0.0,
        "scenario_check_error_count": scen_hits,
        "scenario_check_error_rate": scen_error_rate,
        "badpattern_hit_count": total_hits,
        "badpattern_expected_count": total_expected,
        "badpattern_rate": badpattern_rate,
        "badpattern_details": details,
        "badpattern_subcategories": subcategories,
    }


class BadpatternValidator(BaseValidator):
    """Unified validator entry for badpattern aggregation."""

    @property
    def name(self) -> str:
        return "badpattern"

    def validate(self, request: dict, response: dict, status: str, resp_content: str = None) -> dict:
        if status != "success":
            return {
                "error_only_reasoning_checked": 0,
                "error_only_reasoning": False,
                "max_tokens_checked": 0,
                "max_tokens_truncated": False,
            }
        is_trunc = is_max_tokens_truncated_response(response)
        return {
            "error_only_reasoning_checked": 1,
            "error_only_reasoning": False if is_trunc else is_error_only_reasoning_response(response),
            "max_tokens_checked": 1,
            "max_tokens_truncated": is_trunc,
        }

    def compute_summary(self, results: list[dict]) -> dict:
        return compute_badpattern_summary(results)
