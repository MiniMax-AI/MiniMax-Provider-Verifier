from __future__ import annotations

import re
from typing import Any

from validator.badpattern import resolve_subcategory
from validator.base import BaseValidator

_THINK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_ITEM_SPLIT_RE = re.compile(r"[,;\s'\"`]+")


def strip_think_blocks(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


class PatternCheckValidator(BaseValidator):
    """Generic zero-code deterministic validator for regex leaks and answer-set matching.

    Configured per case via `eval`:
      {
        "subcategory": "tool_tag_leak",
        "verifier": "pattern_check",
        "params": {
          "hit_regex": "<tool_call>|</tool_call>|<\\|im_end\\|>",
          # OR
          "must_match_regex": "...",
          # OR (e.g., Needle-in-a-Haystack exact node-set matching)
          "extract_regex": "Final Answer:\\s*\\[([^\\]]*)\\]",
          "expected_set": ["7e0a0209b9", "fb2606a506"]
        }
      }
    """

    def __init__(self, eval_spec: dict[str, Any] | None = None):
        self.eval_spec = dict(eval_spec or {})

    @property
    def name(self) -> str:
        return "pattern_check"

    def validate(
        self,
        request: dict,
        response: dict,
        status: str,
        resp_content: str = None,
    ) -> dict[str, Any]:
        sub_slug = self.eval_spec.get("subcategory") or "pattern_check"
        metric_key, label = resolve_subcategory(sub_slug, self.eval_spec.get("label"))
        if status != "success":
            return {
                "badpattern_checks_results": {
                    metric_key: {
                        "subcategory": sub_slug,
                        "label": label,
                        "checked": False,
                        "hit": False,
                        "source": "pattern_check",
                    }
                }
            }

        params = dict(self.eval_spec.get("params") or {})
        raw_text = resp_content or ""
        target_text = raw_text if params.get("include_reasoning") else strip_think_blocks(raw_text)

        hit = False
        reasons: list[str] = []

        # 1. Forbidden pattern check (matching means badpattern hit)
        hit_regex = params.get("hit_regex")
        if hit_regex:
            patterns = [hit_regex] if isinstance(hit_regex, str) else list(hit_regex)
            for pat in patterns:
                m = re.search(pat, target_text)
                if m:
                    hit = True
                    snippet = m.group(0)[:80].replace("\n", " ")
                    reasons.append(f"命中异常特征 `{snippet}`")
                    break

        # 2. Required pattern check (not matching means badpattern hit)
        must_regex = params.get("must_match_regex")
        if must_regex and not hit:
            if not re.search(str(must_regex), target_text):
                hit = True
                reasons.append(f"未匹配预期格式 `{must_regex}`")

        # 3. Answer set exact matching (order-insensitive, e.g., NIAH Final Answer: [...])
        if "expected_set" in params and not hit:
            expected_items = {str(x).strip() for x in (params.get("expected_set") or []) if str(x).strip()}
            ext_pat = str(params.get("extract_regex") or r"Final Answer:\s*\[([^\]]*)\]")
            matches = re.findall(ext_pat, target_text, flags=re.IGNORECASE)
            if not matches:
                hit = True
                reasons.append("未解析出预期答案列表")
            else:
                extracted_raw = matches[-1]
                actual_items = {tok for tok in _ITEM_SPLIT_RE.split(extracted_raw.strip()) if tok}
                if actual_items != expected_items:
                    hit = True
                    missing = sorted(expected_items - actual_items)
                    extra = sorted(actual_items - expected_items)
                    parts = []
                    if missing:
                        parts.append(f"漏检 {missing[:5]}")
                    if extra:
                        parts.append(f"多编造 {extra[:5]}")
                    reasons.append("答案集合不一致：" + "，".join(parts))

        return {
            "badpattern_checks_results": {
                metric_key: {
                    "subcategory": sub_slug,
                    "label": label,
                    "checked": True,
                    "hit": hit,
                    "source": "pattern_check",
                    "detail": "；".join(reasons) if hit else "",
                }
            }
        }

    def compute_summary(self, results: list[dict]) -> dict:
        return {}
