"""Nightly summary cost: real token split when saved, old 25/75 estimate otherwise."""

from decimal import Decimal
from types import SimpleNamespace as NS

from app.workers.analytics_aggregation_worker import message_cost

MODEL = NS(input_cost_per_1m=Decimal("1.00"), output_cost_per_1m=Decimal("4.00"))


def test_real_split_with_cache():
    msg = {"inputTokens": 1_000_000, "cachedTokens": 800_000, "outputTokens": 100_000}
    # 200k full input (0.20) + 800k cached at 10% (0.08) + 100k output (0.40)
    assert message_cost(msg, MODEL) == Decimal("0.68")


def test_old_rows_use_the_ratio():
    assert message_cost({"tokenCount": 1_000_000}, MODEL) == Decimal("3.25")


def test_unknown_model_or_no_tokens_costs_nothing():
    assert message_cost({"inputTokens": 10}, None) == 0
    assert message_cost({}, MODEL) == 0
