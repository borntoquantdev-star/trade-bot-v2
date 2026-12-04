"""Strategies are pure, so they are tested directly on synthetic prices."""

import random
from datetime import datetime, timezone

import pytest

from tradebot.money import D
from tradebot.strategies import STRATEGIES, UnknownStrategy, build_strategy, describe_strategies
from tradebot.strategies.base import MarketView
from tradebot.strategies.ma_cross import MaCrossStrategy, sma
from tradebot.strategies.random_strategy import RandomStrategy
from tradebot.types import Position, Side

SYMBOL = "BTC_USDT_Perp"
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)


def view(price, prices=(), position=None) -> MarketView:
    return MarketView(
        symbol=SYMBOL,
        price=D(price),
        now=NOW,
        equity=D("10000"),
        position=position,
        recent_prices=tuple(D(p) for p in prices),
    )


# --- registry ----------------------------------------------------------------


def test_the_registry_builds_every_listed_strategy():
    for name in STRATEGIES:
        assert build_strategy(name).name


def test_an_unknown_name_lists_the_real_ones():
    with pytest.raises(UnknownStrategy, match="ma_cross"):
        build_strategy("telepathy")


def test_descriptions_are_printable():
    text = describe_strategies()
    assert "random" in text and "ma_cross" in text


# --- sma ---------------------------------------------------------------------


def test_sma_needs_a_full_window():
    assert sma([D(1), D(2)], 3) is None
    assert sma([D(1), D(2), D(3)], 3) == D(2)


def test_sma_uses_only_the_last_window():
    assert sma([D(100), D(1), D(2), D(3)], 3) == D(2)


def test_sma_window_must_be_positive():
    with pytest.raises(ValueError):
        sma([D(1)], 0)


# --- ma cross ----------------------------------------------------------------


def test_fast_must_be_shorter_than_slow():
    with pytest.raises(ValueError, match="shorter"):
        MaCrossStrategy(fast=30, slow=10)


def test_says_nothing_until_it_has_enough_history():
    strategy = MaCrossStrategy(fast=2, slow=4)
    assert strategy.get_signal(view(100, prices=[100, 101, 102])) is None


def test_goes_long_on_a_cross_up():
    strategy = MaCrossStrategy(fast=2, slow=4, stop_pct="1")
    # Flat, then a jump: the fast average crosses above the slow one here
    # and nowhere earlier, which is what "a cross" has to mean.
    prices = [100] * 7 + [130]
    signal = strategy.get_signal(view(130, prices=prices))
    assert signal is not None
    assert signal.side is Side.BUY
    assert signal.stop_price == D(130) * D("0.99")
    assert "crossed above" in signal.reason


def test_goes_short_on_a_cross_down():
    strategy = MaCrossStrategy(fast=2, slow=4, stop_pct="1")
    prices = [100] * 7 + [70]
    signal = strategy.get_signal(view(70, prices=prices))
    assert signal is not None
    assert signal.side is Side.SELL
    assert signal.stop_price == D(70) * D("1.01")


def test_a_long_only_ma_cross_skips_the_short():
    strategy = MaCrossStrategy(fast=2, slow=4, allow_short=False)
    prices = [100] * 7 + [70]
    assert strategy.get_signal(view(70, prices=prices)) is None


def test_no_cross_means_no_signal():
    strategy = MaCrossStrategy(fast=2, slow=4)
    prices = [100, 101, 102, 103, 104, 105, 106, 107]
    assert strategy.get_signal(view(107, prices=prices)) is None


def test_never_signals_while_a_position_is_open():
    strategy = MaCrossStrategy(fast=2, slow=4)
    prices = [100] * 7 + [130]
    held = Position(SYMBOL, Side.BUY, D("0.01"), D(100))
    assert strategy.get_signal(view(130, prices=prices, position=held)) is None


def test_the_stop_is_always_on_the_losing_side_of_entry():
    strategy = MaCrossStrategy(fast=2, slow=4, stop_pct="2.5")
    long_signal = strategy.get_signal(view(130, prices=[100] * 7 + [130]))
    short_signal = strategy.get_signal(view(70, prices=[100] * 7 + [70]))
    assert long_signal.stop_price < long_signal.ref_price
    assert short_signal.stop_price > short_signal.ref_price


# --- what the board draws ----------------------------------------------------
# The card may only draw lines the strategy itself reported, so these pin the
# values to the ones get_signal and get_exit actually compare.


def test_the_lines_it_draws_are_the_two_averages_it_compares():
    strategy = MaCrossStrategy(fast=2, slow=4)
    prices = [100, 101, 102, 103, 130]
    drawn = strategy.chart(view(130, prices=prices))
    assert drawn is not None
    assert drawn["fast"] == sma([D(p) for p in prices], 2)
    assert drawn["slow"] == sma([D(p) for p in prices], 4)
    assert drawn["fast_window"] == D(2)
    assert drawn["slow_window"] == D(4)


def test_it_draws_no_line_before_it_has_an_opinion():
    strategy = MaCrossStrategy(fast=2, slow=4)
    assert strategy.chart(view(100, prices=[100, 101])) is None


def test_no_stop_is_drawn_while_it_holds_nothing():
    strategy = MaCrossStrategy(fast=2, slow=4)
    drawn = strategy.chart(view(130, prices=[100, 101, 102, 103, 130]))
    assert "stop" not in drawn


def test_the_stop_it_draws_is_the_stop_it_closes_on():
    strategy = MaCrossStrategy(fast=2, slow=4, stop_pct="1")
    held = Position(SYMBOL, Side.BUY, D("0.01"), D(100))
    prices = [100, 100, 100, 100]
    drawn = strategy.chart(view(100, prices=prices, position=held))
    stop = drawn["stop"]
    assert stop == D(100) * D("0.99")
    # A card drawing a line the bot would not act on teaches the wrong rule.
    assert strategy.get_exit(view(stop, prices=prices, position=held)) is not None


# --- random ------------------------------------------------------------------


def test_the_random_strategy_is_reproducible_when_seeded():
    first = RandomStrategy(rng=random.Random(7)).get_signal(view(100))
    second = RandomStrategy(rng=random.Random(7)).get_signal(view(100))
    assert (first is None) == (second is None)
    if first is not None:
        assert first.side == second.side


def test_the_random_strategy_always_attaches_a_stop():
    strategy = RandomStrategy(rng=random.Random(1), signal_chance=0.5, stop_pct="2")
    seen = 0
    for _ in range(50):
        signal = strategy.get_signal(view(100))
        if signal is None:
            continue
        seen += 1
        if signal.side is Side.BUY:
            assert signal.stop_price == D(100) * D("0.98")
        else:
            assert signal.stop_price == D(100) * D("1.02")
    assert seen > 0


def test_a_silly_stop_percentage_is_refused():
    with pytest.raises(ValueError):
        RandomStrategy(stop_pct="0")
    with pytest.raises(ValueError):
        RandomStrategy(stop_pct="150")


def test_the_random_strategy_holds_off_while_in_position():
    strategy = RandomStrategy(rng=random.Random(1), signal_chance=1.0)
    held = Position(SYMBOL, Side.BUY, D("0.01"), D(100))
    assert strategy.get_signal(view(100, position=held)) is None


def test_the_throttle_blocks_a_second_signal_in_the_same_window():
    strategy = RandomStrategy(
        rng=random.Random(1), signal_chance=1.0, min_seconds_between_signals=300
    )
    assert strategy.get_signal(view(100)) is not None
    assert strategy.get_signal(view(100)) is None


# --- the stop, in the live loop ----------------------------------------------------
#
# The live loop does not stop a position out by itself; these two did not
# either, until tradebot --check caught it.


@pytest.mark.parametrize("make", [lambda: MaCrossStrategy(stop_pct="1"), lambda: RandomStrategy()])
def test_a_long_is_closed_once_the_price_crosses_its_stop(make):
    strategy = make()
    held = Position(SYMBOL, Side.BUY, D("1"), D("100"))
    assert strategy.get_exit(view(99.5, position=held)) is None
    assert "stop" in strategy.get_exit(view(98.9, position=held))


@pytest.mark.parametrize("make", [lambda: MaCrossStrategy(stop_pct="1"), lambda: RandomStrategy()])
def test_a_short_is_closed_once_the_price_crosses_its_stop(make):
    strategy = make()
    held = Position(SYMBOL, Side.SELL, D("1"), D("100"))
    assert strategy.get_exit(view(100.5, position=held)) is None
    assert "stop" in strategy.get_exit(view(101.1, position=held))


def test_nothing_to_close_without_a_position():
    assert MaCrossStrategy().get_exit(view(100)) is None
