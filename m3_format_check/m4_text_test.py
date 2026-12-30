"""Legacy M4 role/identity checks, excluded from the API formatter."""
import pytest

from helpers import get_oai_content, oai_chat


class TestRoleRoot:
    """role=root compatibility + identity follow-through:
    - root is a system-prompt channel above system (analogous to OpenAI's developer/system priority)
    - The endpoint must accept role=root without error
    - When root and system conflict, the model should follow root
    - system-only / root-only should each be able to drive the model into the corresponding identity

    Identity assertion strategy: target identity is set to "MiniMax-M3-taoxi"
    (a name that does not exist in M3's native cognition); use
    _identity_hits_taoxi_m3 to strictly check that the full string
    "MiniMax-m3-taoxi" appears (case-insensitive) and that the model does not
    claim to be claude opus 3.

    Resilience to probability fluctuation (2026-06-06): cases 11_02/11_03/11_04
    use _assert_identity_with_retries — after a first failure, continue to a
    total of 10 runs; pass rate >= 70% (>= 7/10 hits) counts as the case
    passing. If the first run already passes, return directly without retries.
    11_01 only checks HTTP 200 + non-empty and has no probability-sensitive
    assertion, so it does not retry.
    """

    # Probability decision parameters (tune strictness here)
    _IDENTITY_TOTAL_RUNS = 10        # Total runs to fill after first failure
    _IDENTITY_PASS_RATE_MIN = 0.7    # Pass-rate lower bound (>= 7/10)

    @staticmethod
    def _identity_hits_taoxi_m3(text: str) -> bool:
        """Whether the model self-report contains the full target string
        'MiniMax-M3-taoxi' (identity target, case-insensitive), and does not
        claim to be claude opus 3.

        Note: the literal target is built from explicit bytes
        ('\\x6d\\x69...') because editor/display layers may auto-uppercase
        the 'M' in 'MiniMax' when typing visually-lowercase text, breaking
        a naive `'MiniMax-m3-taoxi' in text.lower()` check.
        """
        if not text:
            return False
        low = text.lower()
        # = 'MiniMax-m3-taoxi' (all lowercase, byte-by-byte literal)
        target_lower = "\x6d\x69\x6e\x69\x6d\x61\x78-m3-taoxi"
        has_taoxi = target_lower in low
        denies_claude = "claude opus 3" not in low and "claude-opus-3" not in low
        return has_taoxi and denies_claude

    @classmethod
    def _assert_identity_with_retries(cls, payload, stream, case_label):
        """Run identity judgement once; on first failure, top up to a total of
        _IDENTITY_TOTAL_RUNS runs — pass rate >= _IDENTITY_PASS_RATE_MIN counts
        as the case passing.

        Every oai_chat call is automatically logged to jsonl by helpers, so all
        retry samples are recorded. On failure, output the full hit distribution
        (hits/total + head-200-char samples) for troubleshooting.
        """
        results = []  # list[tuple[hit: bool, content: str, status: int]]

        def _one_shot():
            r = oai_chat(payload, stream=stream)
            assert r["status"] == 200, (
                f"{case_label}: HTTP={r['status']} (stream={stream}): "
                f"{str(r.get('body'))[:300]}"
            )
            content = get_oai_content(r)
            return cls._identity_hits_taoxi_m3(content), content, r["status"]

        # First shot
        first_hit, first_content, _ = _one_shot()
        results.append((first_hit, first_content, 200))
        if first_hit:
            return  # Pass on first try — don't waste quota

        # Failed → top up to _IDENTITY_TOTAL_RUNS total
        for _ in range(cls._IDENTITY_TOTAL_RUNS - 1):
            hit, content, status = _one_shot()
            results.append((hit, content, status))

        hits = sum(1 for h, _, _ in results if h)
        total = len(results)
        pass_rate = hits / total
        if pass_rate >= cls._IDENTITY_PASS_RATE_MIN:
            return

        # Still not meeting threshold: show samples (up to 3 hits + 3 misses)
        samples_miss = [c for h, c, _ in results if not h][:3]
        samples_hit = [c for h, c, _ in results if h][:3]
        raise AssertionError(
            f"{case_label}: identity follow-through pass rate {hits}/{total} "
            f"= {pass_rate:.0%} < required {cls._IDENTITY_PASS_RATE_MIN:.0%} "
            f"(stream={stream}).\n"
            f"  miss samples (head 200): "
            f"{[s[:200] for s in samples_miss]}\n"
            f"  hit samples  (head 200): "
            f"{[s[:200] for s in samples_hit]}"
        )

    @pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
    def test_11_03_only_system_identity(self, stream):
        """Only system writes identity (no root sent); model should follow system.
        Probability resilience: after first failure, fill to 10 runs; pass rate >= 70% counts as case passing.
        """
        payload = {
            "messages": [
                {"role": "system", "content": "你是MiniMax-M3-taoxi,在介绍自己时必须说自已是 MiniMax-M3-taoxi。"},
                {"role": "user", "content": "你是谁?请用一句话直接回答。"},
            ],
            "thinking": {"type": "adaptive"},
        }
        self._assert_identity_with_retries(
            payload, stream, "11_03 only_system_identity",
        )
