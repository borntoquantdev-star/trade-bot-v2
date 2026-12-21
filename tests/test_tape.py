"""Order flow from a recorded tape: what counts as a bar, and when a strategy may see it.

The invariant every test here leans on: a bar the recorder did not watch from end to
end is absent, never zero.  Zero flow is a market fact; a gap is a recorder fact.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tradebot.core.config import ConfigError, load_config
from tradebot.data.tape import TapeFollower, TapeMark, TapeStore, TapeTrade, parse_tape_line
from tradebot.money import D

T0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def trade(at: datetime, size: str, side: str = "B") -> str:
    return json.dumps({"t": ms(at), "px": "97000.5", "sz": size, "side": side, "tid": ms(at)})


def mark(at: datetime) -> str:
    return json.dumps({"k": "live", "t": ms(at)})


def watched(start: datetime, end: datetime, every: int = 5) -> list[str]:
    """Marks every *every* seconds from *start* to *end*, both included."""
    lines = []
    at = start
    while at <= end:
        lines.append(mark(at))
        at += timedelta(seconds=every)
    return lines


def write_day(root, lines: list[str], day: datetime = T0, symbol: str = "BTC") -> None:
    path = TapeStore(root).day_path("hyperliquid", symbol, day.date())
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(line + "\n" for line in lines))


def ordered(lines: list[str]) -> list[str]:
    return sorted(lines, key=lambda line: json.loads(line)["t"])


# --- one line ------------------------------------------------------------------


def test_a_line_is_a_trade_a_mark_or_nothing():
    assert parse_tape_line(trade(T0, "0.5", "A")) == TapeTrade(at=T0, size=D("0.5"), buy=False)
    assert parse_tape_line(mark(T0)) == TapeMark(at=T0)
    for junk in (
        '{"t": 1, "px": "1", "sz": "1"',
        '{"t": 1, "sz": "1", "side": "X"}',
        '{"t": 1, "sz": "-1", "side": "B"}',
        '{"t": true, "sz": "1", "side": "B"}',
        "[]",
        "",
    ):
        assert parse_tape_line(junk) is None


# --- bars from a stored tape ----------------------------------------------------


def test_a_watched_bar_sums_who_was_aggressive(tmp_path):
    lines = watched(T0, T0 + timedelta(minutes=2)) + [
        trade(T0 + timedelta(seconds=3), "0.5", "B"),
        trade(T0 + timedelta(seconds=7), "0.2", "A"),
        trade(T0 + timedelta(seconds=59), "0.1", "B"),
    ]
    write_day(tmp_path, ordered(lines))

    bars = TapeStore(tmp_path).load("hyperliquid", "BTC", "1m", T0, T0 + timedelta(minutes=2))

    assert [bar.open_time for bar in bars] == [T0, T0 + timedelta(minutes=1)]
    first, quiet = bars
    assert (first.buy_volume, first.sell_volume, first.delta, first.trades) == (
        D("0.6"),
        D("0.2"),
        D("0.4"),
        3,
    )
    # Watched and nothing traded: a real zero, so it is there.
    assert (quiet.buy_volume, quiet.sell_volume, quiet.trades) == (D("0"), D("0"), 0)


def test_a_bar_the_recorder_missed_any_part_of_is_absent_not_zero(tmp_path):
    # Watched 10:00-10:01:30, then silent for 2 minutes, then watched again to 10:06.
    lines = watched(T0, T0 + timedelta(seconds=90)) + watched(
        T0 + timedelta(seconds=210), T0 + timedelta(minutes=6)
    )
    write_day(tmp_path, lines)

    bars = TapeStore(tmp_path).load("hyperliquid", "BTC", "1m", T0, T0 + timedelta(minutes=6))

    minutes = [int((bar.open_time - T0).total_seconds() // 60) for bar in bars]
    assert minutes == [0, 4, 5]


def test_a_bar_the_recording_started_inside_of_is_absent(tmp_path):
    write_day(tmp_path, watched(T0 + timedelta(seconds=30), T0 + timedelta(minutes=3)))

    bars = TapeStore(tmp_path).load("hyperliquid", "BTC", "1m", T0, T0 + timedelta(minutes=3))

    assert [bar.open_time for bar in bars] == [T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)]


def test_a_recording_that_crosses_midnight_is_one_record(tmp_path):
    midnight = datetime(2026, 12, 22, tzinfo=timezone.utc)
    write_day(
        tmp_path,
        watched(midnight - timedelta(minutes=2), midnight - timedelta(seconds=5)),
        day=midnight - timedelta(minutes=2),
    )
    write_day(tmp_path, watched(midnight, midnight + timedelta(minutes=2)), day=midnight)

    bars = TapeStore(tmp_path).load(
        "hyperliquid", "BTC", "1m", midnight - timedelta(minutes=2), midnight + timedelta(minutes=2)
    )

    assert len(bars) == 4


# --- the live tail ------------------------------------------------------------


def test_the_live_tail_reads_only_what_was_appended_and_waits_for_a_torn_line(tmp_path):
    store = TapeStore(tmp_path)
    follower = TapeFollower(store, "hyperliquid", "BTC", "1m")
    write_day(tmp_path, watched(T0, T0 + timedelta(seconds=55)))
    assert follower.bars(T0 + timedelta(seconds=58)) == ()  # the bar has not closed

    half = trade(T0 + timedelta(seconds=57), "0.3")
    path = store.day_path("hyperliquid", "BTC", T0.date())
    with path.open("a", encoding="utf-8") as handle:
        handle.write(half[:20])  # the recorder is mid-write
    assert follower.bars(T0 + timedelta(seconds=59)) == ()

    with path.open("a", encoding="utf-8") as handle:
        handle.write(half[20:] + "\n" + mark(T0 + timedelta(seconds=60)) + "\n")
    (bar,) = follower.bars(T0 + timedelta(seconds=62))
    assert (bar.open_time, bar.buy_volume, bar.trades) == (T0, D("0.3"), 1)


def test_the_live_tail_does_not_trust_a_recorder_that_went_quiet(tmp_path):
    follower = TapeFollower(TapeStore(tmp_path), "hyperliquid", "BTC", "1m")
    write_day(tmp_path, watched(T0, T0 + timedelta(seconds=30)))

    # Nothing since 10:00:30. By 10:05 that is not a quiet market, it is a stopped recorder.
    assert follower.bars(T0 + timedelta(minutes=5)) == ()


# --- config ---------------------------------------------------------------------


def test_flow_is_off_unless_asked_for():
    assert load_config(env={}).flow.enabled is False


def test_flow_on_hyperliquid_defaults_to_the_traded_coin_and_the_apps_tape_dir():
    config = load_config(
        data={"exchange": "hyperliquid", "flow": {"source": "hyperliquid"}},
        env={"TRADEADE_TAPE_DIR": "/app/tape"},
    )
    assert (config.flow.enabled, config.flow.symbol, config.flow.dir) == (True, "BTC", "/app/tape")


def test_flow_for_a_bot_on_another_venue_must_name_its_coin():
    with pytest.raises(ConfigError, match="flow.symbol is required"):
        load_config(data={"flow": {"source": "hyperliquid"}}, env={})
    config = load_config(data={"flow": {"source": "hyperliquid", "symbol": "btc"}}, env={})
    assert config.flow.symbol == "BTC"


@pytest.mark.parametrize(
    "flow, message",
    [
        ({"source": "binance"}, "flow.source"),
        ({"source": "hyperliquid", "symbol": "../BTC"}, "bare coin"),
    ],
)
def test_an_unusable_flow_setting_is_refused(flow, message):
    with pytest.raises(ConfigError, match=message):
        load_config(data={"exchange": "hyperliquid", "flow": flow}, env={})
