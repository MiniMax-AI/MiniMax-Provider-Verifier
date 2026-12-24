"""Offline regressions for paired image detail comparisons."""
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def suite(monkeypatch):
    """Avoid external requests and rendering the large test image."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "m3_format_check"))
    monkeypatch.setenv("M3_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("M3_AUTH_TYPE", "none")
    import m3_1_flash_image_test

    monkeypatch.setattr(m3_1_flash_image_test, "make_png_base64", Mock(return_value="image"))
    return m3_1_flash_image_test


def compare(suite, monkeypatch, *counts):
    """Supply one response for each side of each attempt."""
    results = [
        {"status": 200, "trace_id": f"trace-{i}", "body": {
            "choices": [{}], "usage": {} if count is None else {"prompt_tokens": count},
        }}
        for i, count in enumerate(counts)
    ]
    monkeypatch.setattr(suite, "oai_chat", Mock(side_effect=results))
    suite.TestImageResolutionTier().test_10_07_detail_default_when_omitted()


@pytest.mark.parametrize("count", [None, 0, -1, True, 1.0, "1"])
def test_missing_or_invalid_count(suite, monkeypatch, count):
    """Invalid measurements cannot pass as matches or trigger a retry."""
    with pytest.raises(AssertionError, match="prompt_tokens"):
        compare(suite, monkeypatch, count, count)
    with pytest.raises(AssertionError, match="explicit.*prompt_tokens"):
        compare(suite, monkeypatch, 1, count)


def test_cross_attempt_match_fails(suite, monkeypatch):
    """A mismatch must retain both pairs and all four traces."""
    with pytest.raises(pytest.fail.Exception) as failure:
        compare(suite, monkeypatch, 1000, 1200, 1200, 1400)
    for value in ("1000", "1200", "1400", "trace-0", "trace-1", "trace-2", "trace-3"):
        assert value in str(failure.value)


def test_matching_pair_passes(suite, monkeypatch):
    """Either attempt may supply the matching pair."""
    compare(suite, monkeypatch, 1000, 1000)
    compare(suite, monkeypatch, 1000, 1200, 1400, 1400)
