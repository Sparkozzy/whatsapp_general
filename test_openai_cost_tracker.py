import pytest
from services.openai_cost_tracker import (
    calculate_openai_cost_usd,
    resolve_model_pricing,
    merge_usage,
)


def test_cached_tokens_not_double_charged_gpt4o():
    # 1_000_000 prompt_tokens total, 400_000 cached, 100_000 completion
    # uncached = 600_000 * 2.50 / 1M = 1.50
    # cached   = 400_000 * 1.25 / 1M = 0.50
    # output   = 100_000 * 10.00 / 1M = 1.00
    # total = 3.00
    cost = calculate_openai_cost_usd("gpt-4o-2024-08-06", 1_000_000, 100_000, 400_000)
    assert cost == pytest.approx(3.0, abs=1e-8)


def test_snapshot_resolution_gpt41_and_gpt54_nano():
    assert resolve_model_pricing("gpt-4.1-2025-04-14")[0] > 0
    assert resolve_model_pricing("gpt-5.4-nano-2026-03-17")[0] > 0
    cost = calculate_openai_cost_usd("gpt-4.1-2025-04-14", 1_000_000, 0, 500_000)
    # 500k * 2.00 + 500k * 0.50 = 1.00 + 0.25 = 1.25
    assert cost == pytest.approx(1.25, abs=1e-8)


def test_merge_usage_accumulates_turns():
    u1 = {"model": "gpt-4o-2024-08-06", "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 50, "cost_usd": 0.001}
    u2 = {"model": "gpt-4o-2024-08-06", "prompt_tokens": 200, "completion_tokens": 30, "cached_tokens": 100, "cost_usd": 0.002}
    merged = merge_usage(u1, u2)
    assert merged["prompt_tokens"] == 300
    assert merged["completion_tokens"] == 50
    assert merged["cached_tokens"] == 150
    assert merged["cost_usd"] == pytest.approx(0.003, abs=1e-8)
