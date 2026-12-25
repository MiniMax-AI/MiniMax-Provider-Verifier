from __future__ import annotations

from collections import Counter
from typing import Any

from validator.base import BaseValidator

# Single source of truth: subcategory short code -> (standard metric key, concise Chinese UI label)
SUBCATEGORY_REGISTRY: dict[str, tuple[str, str]] = {
    "error_only_reasoning": ("Error-Only-Reasoning-Rate", "纯错误推理"),
    "scenario_check": ("Scenario-Check-Error-Rate", "场景参数顺序"),
    "repeat_n_gram": ("Repeat-NGram-Error-Rate", "重复输出"),
    "fake_tool_output": ("Fake-Tool-Output-Error-Rate", "伪造工具返回"),
    "tool_tag_leak": ("Tool-Tag-Leak-Error-Rate", "工具标签漏入正文"),
    "special_token_leak": ("Special-Token-Leak-Error-Rate", "特殊Token泄露"),
    "long_context_needle": ("Long-Context-Needle-Error-Rate", "长文本捞针漏检"),
    "instruction_following": ("Instruction-Following-Error-Rate", "指令遵循违背"),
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


def is_error_only_reasoning_response(response: dict | None) -> bool:
    """Return True when a successful response has reasoning text but no content and no tool_calls."""
    try:
        if not response or "choices" not in response or not response["choices"]:
            return False
        message = response["choices"][0].get("message") or {}
        reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
        content = message.get("content") or ""
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            has_tool_calls = len(tool_calls) > 0
        else:
            has_tool_calls = bool(tool_calls)
        return bool(reasoning) and (not content) and (not has_tool_calls)
    except Exception:
        return False


def compute_badpattern_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate Badpattern-Rate and per-subcategory ERROR rates strictly over successful responses.

    Rules:
    1. Failed requests (status != 'success') are excluded from both numerator and denominator.
    2. Single-case mutual exclusion: if a response hits Error-Only-Reasoning (empty content & no tool_calls),
       it is counted once under Error-Only-Reasoning-Rate and excluded from content-level subcategory
       denominators/numerators on that same row (unless allow_on_eor=True) to prevent double-penalizing.
    3. Every subcategory is reported in the unified error-rate direction (lower is better, 0.0 = clean).
    """
    eor_checked = 0
    eor_hits = 0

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

        # 1. Global passive check: Error-Only-Reasoning across all successful responses
        hit_eor = False
        if r.get("error_only_reasoning_checked", 1):
            eor_checked += 1
            hit_eor = (
                bool(r["error_only_reasoning"])
                if "error_only_reasoning" in r and r["error_only_reasoning"] is not None
                else is_error_only_reasoning_response(r.get("response"))
            )
            if hit_eor:
                eor_hits += 1

        # Single-case mutual exclusion: skip content-based badpattern checks if output was empty (EOR)
        if hit_eor:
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
                if raw_key in {"error_only_reasoning", "scenario_check", "repeat_n_gram"}:
                    continue
                if isinstance(item, dict) and item.get("checked"):
                    norm_key, norm_label = resolve_subcategory(
                        item.get("subcategory") or raw_key, item.get("label")
                    )
                    if norm_key in {
                        "Error-Only-Reasoning-Rate",
                        "Scenario-Check-Error-Rate",
                        "Repeat-NGram-Error-Rate",
                    }:
                        if norm_key == "Repeat-NGram-Error-Rate" and not r.get("error_repeating_checked"):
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
    ]
    details: dict[str, float | None] = {
        "Error-Only-Reasoning-Rate": eor_rate,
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

    total_hits = eor_hits + scen_hits + repeat_hits + sum(extra_hits.values())
    total_expected = eor_checked + scen_checked + repeat_checked + sum(extra_checked.values())
    badpattern_rate = (total_hits / total_expected) if total_expected > 0 else None

    return {
        "error_only_reasoning_checked_count": eor_checked,
        "error_only_reasoning_count": eor_hits,
        "error_only_reasoning_rate": eor_rate if eor_rate is not None else 0.0,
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
            }
        return {
            "error_only_reasoning_checked": 1,
            "error_only_reasoning": is_error_only_reasoning_response(response),
        }

    def compute_summary(self, results: list[dict]) -> dict:
        return compute_badpattern_summary(results)
