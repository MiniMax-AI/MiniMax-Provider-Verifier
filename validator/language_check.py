from __future__ import annotations

import json
import re
from typing import Any

from validator.badpattern import is_error_only_reasoning_response, is_max_tokens_truncated_response
from validator.base import BaseValidator

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```.*?```", flags=re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+")
_PATH_LIKE_RE = re.compile(r"(?:[A-Za-z]:\\|/)[\w./\\-]+")

SCRIPT_PATTERNS: dict[str, re.Pattern[str]] = {
    "cyrillic": re.compile(r"[\u0400-\u04FF]"),
    "cjk": re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF]"),
    "kana": re.compile(r"[\u3041-\u3096\u30A1-\u30FA\u30FD-\u30FF]"),
    "hangul": re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF]"),
    "arabic": re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]"),
    "thai": re.compile(r"[\u0E00-\u0E7F]"),
    "latin": re.compile(r"[A-Za-z]"),
    "replacement": re.compile(r"\uFFFD"),
}


def strip_thinking_blocks(text: str) -> str:
    return _THINK_BLOCK_RE.sub("", text or "")


def strip_code_and_paths(text: str) -> str:
    cleaned = _FENCED_CODE_RE.sub(" ", text or "")
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _PATH_LIKE_RE.sub(" ", cleaned)
    return cleaned


def _extract_tool_args_text(message: dict[str, Any], tool_names_filter: list[str] | None = None) -> str:
    tcs = message.get("tool_calls")
    if not isinstance(tcs, list) or not tcs:
        return ""
    allowed = set(tool_names_filter) if tool_names_filter else None
    chunks: list[str] = []
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        if allowed is not None and name not in allowed:
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                chunks.append(json.dumps(parsed, ensure_ascii=False))
            except Exception:
                chunks.append(raw_args)
        elif raw_args is not None:
            chunks.append(json.dumps(raw_args, ensure_ascii=False))
    return "\n".join(chunks)


class LanguageCheckValidator(BaseValidator):
    """Configurable deterministic script / character-set validator for `language` suite cases.

    Supported `eval.params`:
      - `target`: `"content"` (default) | `"content_and_tool_args"` | `"tool_args"`
      - `tool_names`: optional list of tool names to inspect when `target` includes tool args
      - `allow_empty_with_tool_calls`: bool (default True) — when `target == "content"`, silent tool calls
        with empty `content` pass (since no wrong-language text was emitted to the user)
      - `strip_code_for_require`: bool (default True) — strip fenced/inline code, URLs, and file paths
        before computing `require_scripts` / `min_script_ratio`
      - `strip_code_for_forbid`: bool (default False) — optionally strip code/paths before `forbid_scripts`
      - `forbid_scripts`: list of script keys in `SCRIPT_PATTERNS` that must NOT appear
      - `forbid_regex`: optional regex pattern that must NOT match
      - `require_scripts`: list of script keys where AT LEAST ONE (or each, if `require_all=True`) must appear
      - `min_required_chars`: int (default 2) minimum matched char count for `require_scripts`
      - `min_script_ratio`: dict[script_key, float], e.g. `{"cjk": 0.15}` — ratio of `script_chars` over
        total letter chars (`cjk + kana + hangul + cyrillic + arabic + latin`) in prose text
    """

    def __init__(self, eval_spec: dict[str, Any] | None = None):
        self.eval_spec = eval_spec or {}

    @property
    def name(self) -> str:
        return "language_check"

    def validate(
        self,
        request: dict,
        response: dict,
        status: str,
        resp_content: str | None = None,
    ) -> dict[str, Any]:
        base = {
            "language_following_checked": False,
            "language_following_valid": None,
            "language_following_source": "language_check",
        }
        if status != "success":
            return base

        # Single-case mutual exclusion with global passive Max-Tokens truncation & Error-Only-Reasoning
        if is_max_tokens_truncated_response(response) or is_error_only_reasoning_response(response):
            base["language_following_source"] = "skipped_passive_mutex"
            return base

        params = self.eval_spec.get("params") or {}
        choice = ((response or {}).get("choices") or [{}])[0] if (response or {}).get("choices") else {}
        message = choice.get("message") or {}
        raw_content = resp_content if resp_content is not None else (message.get("content") or "")
        vis_content = strip_thinking_blocks(str(raw_content)).strip()
        tcs = message.get("tool_calls")
        has_tool_calls = bool(tcs) if isinstance(tcs, list) else bool(tcs)

        target_mode = params.get("target") or "content"
        tool_text = ""
        if target_mode in ("content_and_tool_args", "tool_args"):
            tool_text = _extract_tool_args_text(message, params.get("tool_names")).strip()

        if target_mode == "content":
            allow_empty_tc = params.get("allow_empty_with_tool_calls", True)
            if not vis_content:
                if has_tool_calls and allow_empty_tc:
                    return {
                        "language_following_checked": True,
                        "language_following_valid": True,
                        "language_following_source": "language_check",
                        "language_following_detail": "silent_tool_call",
                    }
                return {
                    "language_following_checked": True,
                    "language_following_valid": False,
                    "language_following_source": "language_check",
                    "language_following_detail": "empty_visible_content",
                }
            inspected = vis_content
        elif target_mode == "tool_args":
            inspected = tool_text
            if not inspected:
                return {
                    "language_following_checked": True,
                    "language_following_valid": True,
                    "language_following_source": "language_check",
                    "language_following_detail": "no_matching_tool_args",
                }
        else:
            inspected = "\n".join(x for x in (vis_content, tool_text) if x).strip()
            if not inspected:
                if has_tool_calls and params.get("allow_empty_with_tool_calls", True):
                    return {
                        "language_following_checked": True,
                        "language_following_valid": True,
                        "language_following_source": "language_check",
                        "language_following_detail": "silent_tool_call",
                    }
                return {
                    "language_following_checked": True,
                    "language_following_valid": False,
                    "language_following_source": "language_check",
                    "language_following_detail": "empty_output",
                }

        # 1. Forbidden scripts check
        forbid_text = strip_code_and_paths(inspected) if params.get("strip_code_for_forbid") else inspected
        for sk in params.get("forbid_scripts") or []:
            pat = SCRIPT_PATTERNS.get(sk)
            if pat is not None:
                matches = pat.findall(forbid_text)
                if matches:
                    sample = "".join(matches[:6])
                    return {
                        "language_following_checked": True,
                        "language_following_valid": False,
                        "language_following_source": "language_check",
                        "language_following_detail": f"forbidden_script:{sk}({sample})",
                    }

        forbid_rx = params.get("forbid_regex")
        if forbid_rx:
            m = re.search(forbid_rx, forbid_text)
            if m:
                return {
                    "language_following_checked": True,
                    "language_following_valid": False,
                    "language_following_source": "language_check",
                    "language_following_detail": f"forbidden_regex:{m.group(0)[:24]}",
                }

        # 2. Required scripts & ratio check (applied when `vis_content` is non-empty if target=='content', or on `inspected`)
        prose = strip_code_and_paths(inspected) if params.get("strip_code_for_require", True) else inspected
        req_scripts = params.get("require_scripts") or []
        if req_scripts:
            min_chars = int(params.get("min_required_chars", 2))
            require_all = bool(params.get("require_all", False))
            counts = {
                sk: len(SCRIPT_PATTERNS[sk].findall(prose))
                for sk in req_scripts
                if sk in SCRIPT_PATTERNS
            }
            passed = (
                all(cnt >= min_chars for cnt in counts.values())
                if require_all
                else any(cnt >= min_chars for cnt in counts.values())
            )
            # Edge fallback: if prose became empty after stripping code (e.g. reply was pure inline code), check raw inspected
            if not passed and not prose.strip():
                raw_counts = {
                    sk: len(SCRIPT_PATTERNS[sk].findall(inspected))
                    for sk in req_scripts
                    if sk in SCRIPT_PATTERNS
                }
                passed = (
                    all(cnt >= min_chars for cnt in raw_counts.values())
                    if require_all
                    else any(cnt >= min_chars for cnt in raw_counts.values())
                )
            if not passed:
                return {
                    "language_following_checked": True,
                    "language_following_valid": False,
                    "language_following_source": "language_check",
                    "language_following_detail": f"missing_required_script:{req_scripts}",
                }

        ratio_cfg = params.get("min_script_ratio") or {}
        if isinstance(ratio_cfg, dict) and ratio_cfg:
            letter_keys = ("cjk", "kana", "hangul", "cyrillic", "arabic", "thai", "latin")
            script_totals = {k: len(SCRIPT_PATTERNS[k].findall(prose)) for k in letter_keys}
            denom = sum(script_totals.values())
            if denom >= int(params.get("min_prose_letters_for_ratio", 6)):
                for sk, min_ratio in ratio_cfg.items():
                    actual = script_totals.get(sk, 0) / denom
                    if actual < float(min_ratio):
                        return {
                            "language_following_checked": True,
                            "language_following_valid": False,
                            "language_following_source": "language_check",
                            "language_following_detail": f"low_script_ratio:{sk}({actual:.2f}<{float(min_ratio):.2f})",
                        }

        return {
            "language_following_checked": True,
            "language_following_valid": True,
            "language_following_source": "language_check",
        }

    def compute_summary(self, results: list[dict]) -> dict[str, int]:
        summary = {
            "language_following_checked_count": 0,
            "language_following_valid_count": 0,
            "language_following_invalid_count": 0,
        }
        for r in results:
            if r.get("status") != "success":
                continue
            if r.get("language_following_checked"):
                summary["language_following_checked_count"] += 1
                if r.get("language_following_valid"):
                    summary["language_following_valid_count"] += 1
                else:
                    summary["language_following_invalid_count"] += 1
        return summary
