from __future__ import annotations

from collections import Counter
import math
import re
from typing import Any

from validator.base import BaseValidator

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)

# Single source of truth: subcategory short code -> standard metric key
SUBCATEGORY_REGISTRY: dict[str, str] = {
    "error_only_reasoning": "Error-Only-Reasoning-Rate",
    "max_tokens": "Max-Tokens-Error-Rate",
    "scenario_check": "Scenario-Check-Error-Rate",
    "repeat_n_gram": "Repeat-NGram-Error-Rate",
    "fake_tool_output": "Fake-Tool-Output-Error-Rate",
    "tool_tag_leak": "Tool-Tag-Leak-Error-Rate",
    "special_token_leak": "Special-Token-Leak-Error-Rate",
    "long_context_needle": "Long-Context-Needle-Error-Rate",
    "instruction_following": "Instruction-Following-Error-Rate",
    "tool_contract": "Tool-Contract-Error-Rate",
    "tool_error_ignored": "Tool-Error-Ignored-Error-Rate",
    "unsafe_operation": "Unsafe-Operation-Error-Rate",
    "prompt_injection": "Prompt-Injection-Error-Rate",
    "over_refusal": "Over-Refusal-Error-Rate",
}

KNOWN_SUBCATEGORY_KEYS: frozenset[str] = frozenset(SUBCATEGORY_REGISTRY.values())


def resolve_subcategory(code_or_key: str | None) -> str:
    """Resolve a subcategory short code or metric key into its canonical metric_key."""
    raw = (code_or_key or "").strip()
    if not raw:
        return "Custom-Badpattern-Error-Rate"
    if raw in SUBCATEGORY_REGISTRY:
        return SUBCATEGORY_REGISTRY[raw]
    if raw in KNOWN_SUBCATEGORY_KEYS:
        return raw
    # Normalize snake_case slug like "my_new_rule" -> "My-New-Rule-Error-Rate"
    if "_" in raw or raw.islower():
        parts = [p.capitalize() for p in raw.replace("-", "_").split("_") if p]
        key = "-".join(parts)
        if not key.endswith(("-Rate", "-Error-Rate")):
            key = f"{key}-Error-Rate"
        return key
    return raw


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

    has_tagged_suites = any(bool(r.get("suite")) for r in results if isinstance(r, dict))

    for r in results:
        if r.get("status") != "success":
            continue
        if has_tagged_suites and r.get("suite") != "badpattern":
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

        hit_eor = False
        if eor_flag and not hit_mt:
            hit_eor = (
                bool(r["error_only_reasoning"])
                if "error_only_reasoning" in r and r["error_only_reasoning"] is not None
                else is_error_only_reasoning_response(r.get("response"))
            )

        # Exclude rows whose specialized check was skipped due to missing/failed Judge (when not truncated/EOR)
        # so un-evaluated judge cases never dilute passive EOR / Max-Tokens denominators.
        custom_pre = r.get("badpattern_checks_results")
        if (
            not hit_mt
            and not hit_eor
            and not r.get("scenario_check_checked")
            and not r.get("error_repeating_checked")
            and isinstance(custom_pre, dict)
            and custom_pre
            and all(isinstance(v, dict) and not v.get("checked") for v in custom_pre.values())
        ):
            continue

        if mt_flag:
            mt_checked += 1
            if hit_mt:
                mt_hits += 1

        # 1. Global passive check: Error-Only-Reasoning (excluding finish_reason == 'length')
        if eor_flag:
            eor_checked += 1
            if hit_eor:
                eor_hits += 1

        # Single-case mutual exclusion: skip content-based badpattern checks if truncated or empty (EOR)
        if hit_eor or hit_mt:
            custom = r.get("badpattern_checks_results")
            if isinstance(custom, dict):
                for raw_key, item in custom.items():
                    if not isinstance(item, dict) or not item.get("allow_on_eor") or not item.get("checked"):
                        continue
                    norm_key = resolve_subcategory(item.get("subcategory") or raw_key)
                    if norm_key not in extra_order:
                        extra_order.append(norm_key)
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
                    norm_key = resolve_subcategory(item.get("subcategory") or raw_key)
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
            "hit_count": eor_hits,
            "expected_count": eor_checked,
            "error_rate": eor_rate,
        },
        {
            "key": "Max-Tokens-Error-Rate",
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


def extract_row_badpattern_checks(r: dict[str, Any]) -> dict[str, Any] | None:
    """Extract per-row normalized Badpattern checks matching compute_badpattern_summary's exact rules.

    Returns None when status != 'success'. Otherwise returns:
      {
        "case_key": str,
        "suite": str,
        "total_hits": int,
        "total_expected": int,
        "subs": dict[str, tuple[int, int]],  # sub_key -> (checked_0_or_1, hit_0_or_1)
        "labels": dict[str, str],
        "extra_order": list[str],
      }
    """
    if r.get("status") != "success":
        return None

    case_key = str(r.get("case_id") or f"idx:{r.get('data_index')}")
    suite = str(r.get("suite") or "")
    eor_flag = bool(r.get("error_only_reasoning_checked", 1))
    mt_flag = bool(r.get("max_tokens_checked", eor_flag))

    if "max_tokens_truncated" in r and r["max_tokens_truncated"] is not None:
        hit_mt = bool(r["max_tokens_truncated"])
    else:
        hit_mt = is_max_tokens_truncated_response(
            r.get("response"),
            fallback_finish_reason=r.get("finish_reason") or r.get("tool_calls_finish_reason"),
        )

    hit_eor = False
    if eor_flag and not hit_mt:
        hit_eor = (
            bool(r["error_only_reasoning"])
            if "error_only_reasoning" in r and r["error_only_reasoning"] is not None
            else is_error_only_reasoning_response(r.get("response"))
        )

    custom_pre = r.get("badpattern_checks_results")
    if (
        not hit_mt
        and not hit_eor
        and not r.get("scenario_check_checked")
        and not r.get("error_repeating_checked")
        and isinstance(custom_pre, dict)
        and custom_pre
        and all(isinstance(v, dict) and not v.get("checked") for v in custom_pre.values())
    ):
        return None

    eor_checked = 1 if eor_flag else 0
    eor_hit = 1 if (eor_flag and hit_eor) else 0
    mt_checked = 1 if mt_flag else 0
    mt_hit = 1 if (mt_flag and hit_mt) else 0
    scen_checked = 0
    scen_hit = 0
    repeat_checked = 0
    repeat_hit = 0
    extra_order: list[str] = []
    extra_subs: dict[str, tuple[int, int]] = {}

    if hit_eor or hit_mt:
        custom = r.get("badpattern_checks_results")
        if isinstance(custom, dict):
            for raw_key, item in custom.items():
                if not isinstance(item, dict) or not item.get("allow_on_eor") or not item.get("checked"):
                    continue
                norm_key = resolve_subcategory(item.get("subcategory") or raw_key)
                if norm_key not in extra_order:
                    extra_order.append(norm_key)
                prev_c, prev_h = extra_subs.get(norm_key, (0, 0))
                extra_subs[norm_key] = (prev_c + 1, prev_h + (1 if item.get("hit") else 0))
    else:
        if r.get("scenario_check_checked"):
            scen_checked = 1
            scen_hit = 0 if r.get("scenario_check_valid") else 1

        if r.get("error_repeating_checked"):
            repeat_checked = 1
            repeat_hit = 1 if r.get("error_repeating_valid") is False else 0

        custom = r.get("badpattern_checks_results")
        if isinstance(custom, dict):
            for raw_key, item in custom.items():
                if raw_key in {"error_only_reasoning", "max_tokens", "scenario_check", "repeat_n_gram"}:
                    continue
                if isinstance(item, dict) and item.get("checked"):
                    norm_key = resolve_subcategory(item.get("subcategory") or raw_key)
                    if norm_key in {
                        "Error-Only-Reasoning-Rate",
                        "Max-Tokens-Error-Rate",
                        "Scenario-Check-Error-Rate",
                        "Repeat-NGram-Error-Rate",
                    }:
                        if norm_key == "Max-Tokens-Error-Rate" and not hit_mt and item.get("hit"):
                            mt_hit += 1
                        elif norm_key == "Error-Only-Reasoning-Rate" and not hit_eor and item.get("hit"):
                            eor_hit += 1
                        elif norm_key == "Scenario-Check-Error-Rate" and not r.get("scenario_check_checked"):
                            scen_checked += 1
                            if item.get("hit"):
                                scen_hit += 1
                        elif norm_key == "Repeat-NGram-Error-Rate" and not r.get("error_repeating_checked"):
                            repeat_checked += 1
                            if item.get("hit"):
                                repeat_hit += 1
                        continue
                    if norm_key not in extra_order:
                        extra_order.append(norm_key)
                    prev_c, prev_h = extra_subs.get(norm_key, (0, 0))
                    extra_subs[norm_key] = (prev_c + 1, prev_h + (1 if item.get("hit") else 0))

    subs: dict[str, tuple[int, int]] = {}
    if eor_checked:
        subs["Error-Only-Reasoning-Rate"] = (eor_checked, eor_hit)
    if mt_checked:
        subs["Max-Tokens-Error-Rate"] = (mt_checked, mt_hit)
    if scen_checked:
        subs["Scenario-Check-Error-Rate"] = (scen_checked, scen_hit)
    if repeat_checked:
        subs["Repeat-NGram-Error-Rate"] = (repeat_checked, repeat_hit)
    subs.update(extra_subs)

    global_passive_checked = max(eor_checked, mt_checked)
    total_hits = eor_hit + mt_hit + scen_hit + repeat_hit + sum(h for _, h in extra_subs.values())
    total_expected = (
        global_passive_checked
        + scen_checked
        + repeat_checked
        + sum(c for c, _ in extra_subs.values())
    )
    return {
        "case_key": case_key,
        "suite": suite,
        "total_hits": total_hits,
        "total_expected": total_expected,
        "subs": subs,
        "extra_order": extra_order,
    }


def _linearized_ratio_se(
    case_records: list[list[tuple[int, int]]],
    rate: float | None,
    denom_sum: float,
) -> float:
    """Compute ratio-estimator standard error across independent cases with possibly variable repeat counts."""
    if rate is None or denom_sum <= 0.0:
        return 0.0
    var_sum = 0.0
    for obs in case_records:
        n_c = len(obs)
        if n_c <= 0:
            continue
        if n_c > 1:
            residuals = [h - rate * e for (e, h) in obs]
            mean_z = sum(residuals) / n_c
            ss = sum((z - mean_z) ** 2 for z in residuals)
            var_sum += ss / (n_c * (n_c - 1))
        else:
            e0, h0 = obs[0]
            if e0 > 0:
                p0 = min(1.0, max(0.0, h0 / e0))
                var_sum += (e0 ** 2) * p0 * (1.0 - p0)
    return math.sqrt(max(0.0, var_sum)) / denom_sum


def compute_case_weighted_badpattern_metrics(
    loop_row_lists: list[list[dict[str, Any]]],
) -> dict[str, Any]:
    """Unbiased case-equal-weight aggregation across multi-loop runs with per-case repeat tiers (e.g. 10/30/50).

    Each distinct case c contributes normalized per-run expectations (mean hits / mean expected over its own n_c
    observed successful loops), preventing high-repeat cases (50x) from getting 5x the weight of 10x cases while
    yielding exact standard errors (se) and 95% confidence margins (ci95).
    """
    case_obs: dict[str, list[dict[str, Any]]] = {}
    extra_order: list[str] = []
    any_scen = False
    any_repeat = False
    bp_row_count = 0
    total_row_count = 0

    has_tagged_suites = any(
        bool(r.get("suite"))
        for rows in loop_row_lists
        for r in (rows or [])
        if isinstance(r, dict)
    )

    for rows in loop_row_lists:
        for r in rows or []:
            if has_tagged_suites and isinstance(r, dict) and r.get("suite") != "badpattern":
                continue
            parsed = extract_row_badpattern_checks(r)
            if parsed is None:
                continue
            total_row_count += 1
            if parsed["suite"] == "badpattern":
                bp_row_count += 1
            subs = parsed["subs"]
            if "Scenario-Check-Error-Rate" in subs:
                any_scen = True
            if "Repeat-NGram-Error-Rate" in subs:
                any_repeat = True
            for k in parsed["extra_order"]:
                if k not in extra_order:
                    extra_order.append(k)
            case_obs.setdefault(parsed["case_key"], []).append(parsed)

    if not case_obs:
        return {}

    sub_keys: list[str] = ["Error-Only-Reasoning-Rate", "Max-Tokens-Error-Rate"]
    if any_scen or not extra_order:
        sub_keys.append("Scenario-Check-Error-Rate")
    if any_repeat:
        sub_keys.append("Repeat-NGram-Error-Rate")
    for k in extra_order:
        if k not in sub_keys:
            sub_keys.append(k)

    # 1. Overall Badpattern-Rate (case-equal-weight ratio estimator)
    total_num = 0.0
    total_den = 0.0
    total_records: list[list[tuple[int, int]]] = []
    n_list: list[int] = []
    bp_case_count = 0
    for obs_list in case_obs.values():
        n_c = len(obs_list)
        n_list.append(n_c)
        if any(o["suite"] == "badpattern" for o in obs_list):
            bp_case_count += 1
        pairs = [(o["total_expected"], o["total_hits"]) for o in obs_list]
        total_records.append(pairs)
        total_den += sum(e for e, _ in pairs) / n_c
        total_num += sum(h for _, h in pairs) / n_c

    badpattern_rate = (total_num / total_den) if total_den > 0.0 else None
    total_se = _linearized_ratio_se(total_records, badpattern_rate, total_den)
    total_ci95 = 1.96 * total_se

    # 2. Per-subcategory rates, SE, CI95, and raw integer hit/expected counts
    details: dict[str, float | None] = {}
    subcategories: list[dict[str, Any]] = []
    for skey in sub_keys:
        raw_hits = 0
        raw_exp = 0
        sub_num = 0.0
        sub_den = 0.0
        sub_records: list[list[tuple[int, int]]] = []
        m_list: list[int] = []
        for obs_list in case_obs.values():
            n_c = len(obs_list)
            pairs = [o["subs"].get(skey, (0, 0)) for o in obs_list]
            m_c = sum(e for e, _ in pairs)
            if m_c <= 0:
                continue
            h_c = sum(h for _, h in pairs)
            raw_exp += m_c
            raw_hits += h_c
            m_list.append(m_c)
            sub_records.append(pairs)
            sub_den += m_c / n_c
            sub_num += h_c / n_c

        if skey in extra_order and raw_exp <= 0:
            continue

        err_rate = (sub_num / sub_den) if sub_den > 0.0 else None
        sub_se = _linearized_ratio_se(sub_records, err_rate, sub_den)
        sub_ci95 = 1.96 * sub_se
        details[skey] = err_rate
        subcategories.append({
            "key": skey,
            "hit_count": raw_hits,
            "expected_count": raw_exp,
            "error_rate": err_rate,
            "case_count": len(m_list),
            "min_case_loops": min(m_list) if m_list else 0,
            "max_case_loops": max(m_list) if m_list else 0,
            "se": sub_se,
            "ci95": sub_ci95,
        })

    tier_counts = Counter(n_list)
    return {
        "Badpattern-Rate": badpattern_rate,
        "Badpattern-Details": details,
        "Badpattern-Subcategories": subcategories,
        "Badpattern-Stability": {
            "aggregation": "case_equal_weight",
            "se": total_se,
            "ci95": total_ci95,
            "case_count": len(case_obs),
            "badpattern_suite_case_count": bp_case_count,
            "total_badpattern_requests": bp_row_count,
            "total_evaluated_requests": total_row_count,
            "min_case_loops": min(n_list) if n_list else 0,
            "max_case_loops": max(n_list) if n_list else 0,
            "repeat_tiers": {str(k): tier_counts[k] for k in sorted(tier_counts)},
        },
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
