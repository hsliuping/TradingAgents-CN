from pathlib import Path
from runpy import run_path

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def indicators():
    root = Path(__file__).resolve().parents[1]
    path = root / "core/tools/implementations/technical/indicators.py"
    return run_path(str(path))


@pytest.mark.parametrize("method", ["ema", "sma", "china"])
def test_rsi_returns_100_when_prices_rise_without_losses(indicators, method):
    closes = pd.Series(range(1, 31), dtype=float)

    result = indicators["rsi"](closes, method=method)

    assert pd.isna(result.iloc[0])
    assert result.iloc[1:].eq(100).all()


@pytest.mark.parametrize("method", ["ema", "sma", "china"])
def test_rsi_distinguishes_losses_flat_prices_and_missing_closes(indicators, method):
    rsi = indicators["rsi"]
    falling = pd.Series(range(30, 0, -1), dtype=float)
    flat = pd.Series([10.0] * 30)
    rising_with_missing_close = pd.Series([*range(1, 31), float("nan")])

    assert rsi(falling, method=method).iloc[1:].eq(0).all()
    assert rsi(flat, method=method).isna().all()
    assert pd.isna(rsi(rising_with_missing_close, method=method).iloc[-1])


def test_compute_many_returns_rsi_for_rising_closes(indicators):
    prices = pd.DataFrame({"close": range(1, 31)})
    spec = indicators["IndicatorSpec"]("rsi", {"n": 14})

    result = indicators["compute_many"](prices, [spec])

    assert result["rsi14"].iloc[-1] == 100
