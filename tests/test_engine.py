"""Engine tests: the loop, the state file, the audit trail, idempotency.

Everything runs against :class:`PaperBroker` with an injected clock, so the
tests are offline and do not sleep.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tradebot.brokers.base import BrokerAuthError, BrokerError
from tradebot.brokers.paper import PaperBroker, fixed_price, price_series, random_walk
from tradebot.cli.main import _state_is_this_accounts
from tradebot.core.config import load_config
from tradebot.core.engine import Engine, EngineState, TickResult, trading_day
from tradebot.money import D
from tradebot.strategies.base import MarketView, Strategy
from tradebot.types import RejectCode, Signal

SYMBOL = "BTC_USDT_Perp"
START = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)


class ScriptedStrategy(Strategy):
    """Returns the same signal every tick (or nothing), for predictable tests."""

    def __init__(self, side: str | None = "buy", stop_pct: Decimal | None = None, raises=False):
        super().__init__()
        self.side = side
        self.stop_pct = D("0.01") if stop_pct is None else stop_pct
        self.raises = raises
        self.rejects: list = []
        self.placed: list = []

    def get_signal(self, market: MarketView) -> Signal | None:
        if self.raises:
            raise RuntimeError("strategy exploded")
        if self.side is None:
            return None
        offset = market.price * self.stop_pct
        stop = market.price - offset if self.side == "buy" else market.price + offset
        return Signal.build(
            symbol=market.symbol,
            side=self.side,
            ref_price=market.price,
            stop_price=stop,
            reason="scripted",
            created_at=market.now,
        )

    def on_reject(self, reject):
        self.rejects.append(reject)

    def on_order_placed(self, receipt):
        self.placed.append(receipt)


def make_engine(
    tmp_path,
    strategy=None,
    price=100_000,
    equity=10_000,
    clock_start=START,
    config_data=None,
    prices=None,
    history=None,
):
    # Warm-up is off by default here so a test's price series is not consumed
    # before the first tick; test_warm_up_* below switch it on deliberately.
    trading = {"symbol": SYMBOL, "loop_interval": 1, "warmup_candles": 0}
    data = {"trading": trading}
    for section, patch in (config_data or {}).items():
        data.setdefault(section, {}).update(patch)
    config = load_config(data=data, env={})
    source = price_series(prices) if prices else fixed_price(price)
    broker = PaperBroker(source, config.instrument, equity=equity, history=history)
    ticks = {"now": clock_start}

    def clock():
        return ticks["now"]

    engine = Engine(
        config=config,
        broker=broker,
        strategy=strategy or ScriptedStrategy(),
        state_path=tmp_path / "state.json",
        audit_path=tmp_path / "audit.jsonl",
        clock=clock,
    )
    engine.start()
    return engine, broker, ticks


# --- the happy path ----------------------------------------------------------


def test_a_signal_becomes_a_paper_fill(tmp_path):
    engine, broker, _ = make_engine(tmp_path)
    result = engine.tick()
    assert result.order is not None
    assert result.receipt is not None
    assert result.receipt.simulated is True
    assert broker.fetch_positions()[SYMBOL].qty == result.order.qty
    assert engine.strategy.placed


def test_doing_nothing_is_a_valid_tick(tmp_path):
    engine, broker, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    result = engine.tick()
    assert result.signal is None and result.decision is None and result.error is None
    assert broker.fetch_positions() == {}


def test_the_engine_never_resizes_what_the_gate_approved(tmp_path):
    engine, broker, _ = make_engine(tmp_path)
    result = engine.tick()
    assert broker.fills[-1].qty == result.order.qty
    assert broker.fills[-1].price == result.order.limit_price


# --- refusals ----------------------------------------------------------------


def test_a_refusal_sends_nothing(tmp_path):
    engine, broker, _ = make_engine(tmp_path)
    engine.halt("manual test")
    result = engine.tick()
    assert result.reject.code is RejectCode.HALTED
    assert result.receipt is None
    assert broker.fetch_positions() == {}
    assert engine.strategy.rejects


def test_the_second_position_on_the_same_symbol_is_refused(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.tick()
    second = engine.tick()
    assert second.reject.code is RejectCode.ALREADY_IN_POSITION


def test_hitting_the_daily_loss_limit_halts_and_persists(tmp_path):
    engine, broker, ticks = make_engine(
        tmp_path, prices=[100_000, 100_000], config_data={"risk": {"max_daily_loss_pct": 1.0}}
    )
    engine.tick()  # opens
    broker.close_position(SYMBOL)
    broker._equity = D("9000")  # a 10% hole, well past the 1% daily stop
    ticks["now"] = START + timedelta(minutes=1)
    result = engine.tick()
    assert result.reject.code in (RejectCode.DAILY_LOSS_LIMIT, RejectCode.MAX_DRAWDOWN)
    assert engine.state.halted is True
    # A fresh engine must still see the halt.
    reloaded = EngineState.load(tmp_path / "state.json")
    assert reloaded.halted is True


def test_resume_clears_a_halt(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.halt("because")
    engine.resume()
    assert EngineState.load(tmp_path / "state.json").halted is False
    assert engine.tick().receipt is not None


# --- idempotency -------------------------------------------------------------


def test_the_same_order_id_is_never_sent_twice(tmp_path):
    engine, broker, _ = make_engine(tmp_path)
    first = engine.tick()
    # Pretend the position vanished but the id was already recorded.
    broker._positions.clear()
    second = engine.tick()
    assert second.order.client_order_id == first.order.client_order_id
    assert second.receipt is None, "an already-sent id must not go out again"


def test_sent_ids_survive_a_restart(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    sent = engine.tick().order.client_order_id
    assert sent in EngineState.load(tmp_path / "state.json").sent_order_ids


# --- failures ----------------------------------------------------------------


def test_a_broken_strategy_does_not_kill_the_bot(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(raises=True))
    result = engine.tick()
    assert "strategy raised" in result.error
    assert result.receipt is None


def test_a_broker_read_failure_is_recorded(tmp_path):
    engine, broker, _ = make_engine(tmp_path)

    def boom(_symbol):
        raise BrokerError("exchange down")

    broker._price = boom
    result = engine.tick()
    assert "broker read failed" in result.error


def test_a_refused_login_halts_on_the_first_one(tmp_path):
    """A read may be flaky; credentials are not.

    The engine must not spend ``max_consecutive_errors`` ticks re-asking an
    exchange that has already said no.  Those retries are what get a key
    rate-limited, and once it is, the same key fails from everywhere - so the
    retries cost the one thing they were meant to protect.
    """
    engine, broker, _ = make_engine(tmp_path)
    engine.max_consecutive_errors = 5

    def refused(_symbol):
        raise BrokerAuthError("no session cookie was issued")

    broker._price = refused
    result = engine.tick()
    assert "authentication refused" in result.error
    assert engine.state.halted is True, "one refusal is enough; do not try four more"
    assert "refused our credentials" in (engine.state.halt_reason or "")


def test_repeated_failures_halt_the_bot(tmp_path):
    engine, broker, _ = make_engine(tmp_path, strategy=ScriptedStrategy(raises=True))
    engine.max_consecutive_errors = 3
    code = engine.run(max_iterations=5, sleeper=lambda _s: None)
    assert engine.state.halted is True
    assert code == 1


def test_an_order_the_broker_rejects_is_not_treated_as_filled(tmp_path):
    engine, broker, _ = make_engine(tmp_path)

    def refuse(_order):
        raise BrokerError("margin")

    broker.place_order = refuse  # type: ignore[method-assign]
    result = engine.tick()
    assert result.order is not None
    assert result.receipt is None
    assert "rejected by broker" in result.error


# --- the loop ----------------------------------------------------------------


def test_run_stops_after_the_requested_iterations(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    slept: list[float] = []
    assert engine.run(max_iterations=3, sleeper=slept.append) == 0
    # Sleeps happen between iterations, not after the last one.
    assert slept == [1, 1]


def test_run_survives_a_keyboard_interrupt(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))

    def interrupt(_seconds):
        raise KeyboardInterrupt

    assert engine.run(max_iterations=5, sleeper=interrupt) == 0


# --- bookkeeping -------------------------------------------------------------


def test_the_audit_trail_records_decisions(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.tick()
    engine.tick()  # refused: already in position
    lines = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert "order" in lines[0] and "receipt" in lines[0]
    assert lines[1]["reject"]["code"] == "already_in_position"
    assert all("at" in row and "price" in row for row in lines)


class ChartingStrategy(ScriptedStrategy):
    """Draws one line, or raises while drawing it."""

    def __init__(self, breaks: bool = False):
        super().__init__(side=None)
        self.breaks = breaks

    def chart(self, market: MarketView):
        if self.breaks:
            raise RuntimeError("the pen ran out")
        return {"average": market.price - 1}


def test_the_audit_row_carries_what_the_strategy_was_looking_at(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ChartingStrategy())
    engine.tick()
    row = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])
    assert row["view"] == {"average": "99999"}


def test_a_strategy_that_cannot_draw_still_trades_and_writes_its_row(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ChartingStrategy(breaks=True))
    result = engine.tick()
    assert result.error is None
    row = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])
    assert "view" not in row


def test_a_strategy_with_nothing_to_draw_adds_no_view(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.tick()
    row = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])
    assert "view" not in row


def test_a_new_day_resets_the_daily_budget(tmp_path):
    engine, broker, ticks = make_engine(tmp_path)
    engine.tick()
    assert engine.state.day == "2026-11-04"
    broker._equity = D("9500")
    ticks["now"] = START + timedelta(days=1)
    result = engine.tick()
    assert engine.state.day == "2026-11-05"
    # What the account is worth at that moment, which is the broker's balance
    # plus the open position it is carrying - see Engine._mark_to_market.
    assert engine.state.day_start_equity == result.equity


def test_the_daily_budget_resets_at_midnight_thai_time_not_utc(tmp_path):
    engine, broker, ticks = make_engine(tmp_path)
    ticks["now"] = datetime(2026, 11, 4, 16, 59, tzinfo=timezone.utc)  # 23:59 in Bangkok
    engine.tick()
    assert engine.state.day == "2026-11-04"
    broker._equity = D("9500")
    ticks["now"] = datetime(2026, 11, 4, 17, 0, tzinfo=timezone.utc)  # 00:00 in Bangkok
    midnight = engine.tick()
    assert engine.state.day == "2026-11-05"
    assert engine.state.day_start_equity == midnight.equity
    broker._equity = D("9400")
    ticks["now"] = datetime(2026, 11, 5, 0, 30, tzinfo=timezone.utc)  # 07:30, old reset time
    engine.tick()
    assert engine.state.day_start_equity == midnight.equity, "07:30 is not a new day"


def test_peak_equity_only_goes_up(tmp_path):
    engine, broker, ticks = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.tick()
    broker._equity = D("12000")
    ticks["now"] = START + timedelta(minutes=1)
    engine.tick()
    broker._equity = D("11000")
    ticks["now"] = START + timedelta(minutes=2)
    engine.tick()
    assert engine.state.peak_equity == D("12000")


def test_state_survives_being_written_and_read(tmp_path):
    path = tmp_path / "state.json"
    state = EngineState(
        day="2026-11-04",
        day_start_equity=D("10000.5"),
        peak_equity=D("12345.67"),
        halted=True,
        halt_reason="test",
        sent_order_ids=["a", "b"],
    )
    state.save(path)
    loaded = EngineState.load(path)
    assert loaded == state
    assert isinstance(loaded.peak_equity, Decimal)


def test_a_corrupt_state_file_does_not_stop_the_bot(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{ not json", encoding="utf-8")
    assert EngineState.load(path) == EngineState()


def test_only_the_last_few_hundred_order_ids_are_kept(tmp_path):
    path = tmp_path / "state.json"
    EngineState(sent_order_ids=[str(i) for i in range(900)]).save(path)
    assert len(EngineState.load(path).sent_order_ids) == 500


# --- paper broker ------------------------------------------------------------


def test_the_paper_broker_tracks_pnl_on_close(tmp_path):
    engine, broker, _ = make_engine(tmp_path, prices=[100_000, 110_000], config_data=None)
    engine.tick()
    qty = broker.fetch_positions()[SYMBOL].qty
    entry = broker.fetch_positions()[SYMBOL].entry_price
    broker.close_position(SYMBOL)
    assert broker.realized_pnl == (D(110_000) - entry) * qty
    assert broker.fetch_positions() == {}


def test_the_paper_broker_refuses_a_second_position():
    config = load_config(env={})
    broker = PaperBroker(fixed_price(100), config.instrument)
    from tradebot.types import Side, SizedOrder

    order = SizedOrder("id", config.trading.symbol, Side.BUY, D(1), D(100), D(99), None, D(1), "x")
    broker.place_order(order)
    with pytest.raises(BrokerError, match="already holds"):
        broker.place_order(order)


def test_the_paper_broker_only_knows_its_own_symbol():
    config = load_config(env={})
    broker = PaperBroker(fixed_price(100), config.instrument)
    with pytest.raises(BrokerError):
        broker.fetch_instrument("DOGE_USDT_Perp")


def test_a_price_series_walks_then_holds():
    source = price_series([1, 2, 3], loop=False)
    assert [source("x") for _ in range(5)] == [D(1), D(2), D(3), D(3), D(3)]


def test_a_looping_price_series_repeats():
    source = price_series([1, 2], loop=True)
    assert [source("x") for _ in range(4)] == [D(1), D(2), D(1), D(2)]


def test_an_empty_price_series_is_a_programming_error():
    with pytest.raises(ValueError):
        price_series([])


def test_closing_nothing_on_paper_is_not_an_error():
    config = load_config(env={})
    broker = PaperBroker(fixed_price(100), config.instrument)
    assert broker.close_position(config.trading.symbol) is None


def test_tick_results_expose_order_or_reject(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    opened = engine.tick()
    refused = engine.tick()
    assert isinstance(opened, TickResult)
    assert opened.reject is None and opened.order is not None
    assert refused.order is None and refused.reject is not None


# --- warm-up -----------------------------------------------------------------


def test_the_window_is_primed_from_candles_before_the_first_decision(tmp_path):
    """A strategy needing history should not have to wait for iterations."""
    engine, _, _ = make_engine(
        tmp_path,
        strategy=ScriptedStrategy(side=None),
        config_data={"trading": {"warmup_candles": 30}},
        history=[100_000 + i for i in range(30)],
    )
    assert len(engine.prices) == 30
    assert engine.prices[-1] == D(100_029)


def test_the_window_holds_everything_the_warm_up_asks_for(tmp_path):
    engine, _, _ = make_engine(
        tmp_path,
        strategy=ScriptedStrategy(side=None),
        config_data={"trading": {"warmup_candles": 400}},
        history=list(range(1, 401)),
    )
    assert engine.prices.maxlen >= 400
    assert len(engine.prices) == 400


def test_warm_up_can_be_switched_off(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    assert len(engine.prices) == 0


def test_a_broker_without_candles_starts_with_an_empty_window(tmp_path):
    engine, broker, _ = make_engine(
        tmp_path,
        strategy=ScriptedStrategy(side=None),
        config_data={"trading": {"warmup_candles": 10}},
    )
    # A broker that simply has no candle feed, as the protocol allows.
    broker.fetch_candles = None  # type: ignore[method-assign]
    engine.prices.clear()
    engine._warm_up()
    assert len(engine.prices) == 0


def test_a_failing_candle_feed_does_not_stop_the_bot(tmp_path):
    engine, broker, _ = make_engine(
        tmp_path,
        strategy=ScriptedStrategy(side=None),
        config_data={"trading": {"warmup_candles": 10}},
    )

    def boom(*_args):
        raise BrokerError("candle feed down")

    broker.fetch_candles = boom  # type: ignore[method-assign]
    engine.prices.clear()
    engine._warm_up()
    assert len(engine.prices) == 0
    assert engine.tick().error is None


def test_the_strategy_sees_the_warmed_up_window(tmp_path):
    seen = {}

    class Watcher(ScriptedStrategy):
        def get_signal(self, market):
            seen["count"] = len(market.recent_prices)
            return None

    engine, _, _ = make_engine(
        tmp_path,
        strategy=Watcher(side=None),
        config_data={"trading": {"warmup_candles": 20}},
        history=list(range(1, 21)),
    )
    engine.tick()
    # Twenty warm-up closes plus the mark read on this tick.
    assert seen["count"] == 21


# --- random walk (ทำให้ dry run ขยับจริง) -----------------------------------


def test_a_seeded_walk_is_reproducible():
    a = random_walk(100_000, "0.5", seed=11)
    b = random_walk(100_000, "0.5", seed=11)
    assert [a("BTC") for _ in range(5)] == [b("BTC") for _ in range(5)]


def test_a_walk_moves_but_stays_positive():
    source = random_walk(100_000, "0.5", seed=3)
    prices = [source("BTC") for _ in range(200)]
    assert len(set(prices)) > 1, "ราคาต้องขยับ ไม่ใช่เส้นตรง"
    assert all(p > 0 for p in prices)


def test_a_walk_step_is_bounded():
    source = random_walk(100_000, "1", seed=5)
    previous = D(100_000)
    for _ in range(50):
        price = source("BTC")
        assert abs(price - previous) <= previous * D("0.01") + D("0.000001")
        previous = price


def test_a_walk_refuses_silly_inputs():
    with pytest.raises(ValueError):
        random_walk(0)
    with pytest.raises(ValueError):
        random_walk(100, "0")


# --- the way out -------------------------------------------------------------


class Exiter(ScriptedStrategy):
    """Opens like the scripted strategy, and leaves when told to."""

    def __init__(self, reason: str | None = "test asked", **kwargs):
        super().__init__(**kwargs)
        self.reason = reason
        self.exits_asked = 0

    def get_exit(self, market: MarketView) -> str | None:
        self.exits_asked += 1
        return self.reason


def test_the_loop_can_close_a_position_not_only_open_one(tmp_path):
    engine, broker, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    assert SYMBOL in broker.fetch_positions()

    engine.strategy.reason = "target reached"
    result = engine.tick()
    assert result.exit_reason == "target reached"
    assert result.exit_receipt is not None
    assert broker.fetch_positions() == {}, "ปิดแล้วต้องไม่มีไม้ค้าง"


def test_closing_is_not_asked_about_when_there_is_nothing_to_close(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=Exiter(side=None))
    engine.tick()
    assert engine.strategy.exits_asked == 0


def test_a_halt_goes_flat_instead_of_leaving_the_position_unguarded(tmp_path):
    # A halt stops the bot taking new risk. If it also trapped the position
    # the halt was meant to protect, the halt would be the danger - and it
    # would, because the stop is enforced by this loop and the loop is what
    # a halt ends. So the halt itself gets out, without being asked.
    engine, broker, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    assert broker.fetch_positions() != {}

    engine.halt("daily loss limit")

    assert broker.fetch_positions() == {}


def test_a_halt_that_cannot_flatten_says_so_and_does_not_trap_the_position(tmp_path, caplog):
    # The reads a halt is often caused by are the same reads a close needs,
    # so the close can fail too. Then the only thing left that can help is a
    # human, and the bot's job is to say so in the loudest line it has - and
    # to still take the exit if a later tick manages one.
    engine, broker, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    working_close = broker.close_position

    def refuse(symbol=None):
        raise BrokerError("exchange unreachable")

    broker.close_position = refuse
    with caplog.at_level(logging.CRITICAL, logger="tradebot.engine"):
        engine.halt("daily loss limit")
    broker.close_position = working_close

    assert broker.fetch_positions() != {}, "the close was refused, so it is still open"
    assert "Close it by hand" in caplog.text

    engine.strategy.reason = "flattening after the halt"
    result = engine.tick()
    assert result.exit_reason == "flattening after the halt"
    assert broker.fetch_positions() == {}


def test_a_run_ending_on_an_unreadable_account_still_asks_for_the_close(tmp_path, caplog):
    # Measured on 4 December 2026: the positions call came back 401, the
    # reader called that a flat account, and the run logged "nothing open"
    # and exited holding 0.058 BTC. A read it cannot trust is not permission
    # to walk away - it asks for the close and lets the exchange answer.
    engine, broker, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    assert broker.fetch_positions() != {}

    def refuse(symbol=None):
        raise BrokerError("401: you need to authenticate prior to using this")

    broker.fetch_positions = refuse
    with caplog.at_level(logging.ERROR, logger="tradebot.engine"):
        assert engine.flatten("run ended") is None
    assert "asking for the close anyway" in caplog.text
    assert broker._positions == {}, "the close was sent even though the read failed"


def test_the_exit_is_written_down_with_its_reason(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    engine.strategy.reason = "price came back"
    engine.tick()

    rows = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    closing = rows[-1]
    assert closing["exit"]["reason"] == "price came back"
    assert closing["exit"]["simulated"] is True
    assert "order" not in closing, "ปิดไม้ไม่ใช่การเปิดไม้ใหม่"


def test_opening_waits_until_the_next_tick_after_a_close(tmp_path):
    # One action per iteration keeps the audit trail readable: a line that
    # both closed and opened would hide which price did which.
    engine, broker, ticks = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    opened = broker.fetch_positions()[SYMBOL]

    engine.strategy.reason = "out"
    ticks["now"] += timedelta(seconds=1)
    engine.tick()
    assert broker.fetch_positions() == {}

    # The clock has to move: a signal identical to one already sent is
    # refused by the idempotency guard, which is the behaviour that stops a
    # restart from doubling a position.
    engine.strategy.reason = None
    ticks["now"] += timedelta(seconds=1)
    engine.tick()
    reopened = broker.fetch_positions()[SYMBOL]
    assert reopened.side == opened.side


def test_a_strategy_that_explodes_on_the_way_out_does_not_trap_the_position(tmp_path):
    class Exploding(Exiter):
        def get_exit(self, market):
            raise RuntimeError("exit exploded")

    engine, broker, _ = make_engine(tmp_path, strategy=Exploding())
    engine.tick()
    # The tick survives, the position is still there, and the bot keeps going.
    result = engine.tick()
    assert result.exit_reason is None
    assert SYMBOL in broker.fetch_positions()


# --- the trip to the exchange --------------------------------------------------


def _rows(tmp_path):
    return [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]


def test_the_trail_says_when_an_order_left_and_how_long_the_answer_took(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    result = engine.tick()
    assert result.sent is not None and result.sent.ms >= 0
    order = _rows(tmp_path)[0]["order"]
    assert datetime.fromisoformat(order["sent_at"]).tzinfo is not None
    assert order["answered_ms"] >= 0


def test_an_order_the_broker_refused_still_says_how_long_the_refusal_took(tmp_path):
    engine, broker, _ = make_engine(tmp_path)

    def refuse(_order):
        raise BrokerError("margin")

    broker.place_order = refuse  # type: ignore[method-assign]
    engine.tick()
    row = _rows(tmp_path)[0]
    assert "receipt" not in row
    assert "answered_ms" in row["order"], "การโดนปฏิเสธก็เป็นการเดินทางไปตลาดหนึ่งรอบ"


def test_an_exit_is_timed_too(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=Exiter(reason=None))
    engine.tick()
    engine.strategy.reason = "target reached"
    engine.tick()
    exit_row = _rows(tmp_path)[1]["exit"]
    assert "sent_at" in exit_row and exit_row["answered_ms"] >= 0


def test_a_tick_that_sends_nothing_carries_no_timing(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.tick()
    row = _rows(tmp_path)[0]
    assert "order" not in row and "exit" not in row


# --- a daily-loss halt lasts one day ------------------------------------------


def _blow_the_daily_budget(tmp_path):
    engine, broker, ticks = make_engine(
        tmp_path,
        prices=[100_000, 100_000, 100_000, 100_000],
        config_data={"risk": {"max_daily_loss_pct": 1.0, "max_drawdown_pct": 50.0}},
    )
    engine.tick()  # opens
    broker.close_position(SYMBOL)
    broker._equity = D("9800")  # 2% down: past the daily stop, nowhere near the drawdown floor
    ticks["now"] = START + timedelta(minutes=1)
    result = engine.tick()
    assert result.reject.code is RejectCode.DAILY_LOSS_LIMIT
    assert engine.state.halted is True
    return engine, broker, ticks


def test_a_daily_loss_halt_names_the_day_it_happened(tmp_path):
    engine, _, _ = _blow_the_daily_budget(tmp_path)
    assert engine.state.halt_day == "2026-11-04"
    assert "loss on 2026-11-04" in engine.state.halt_reason
    assert "today" not in engine.state.halt_reason


def test_a_daily_loss_halt_holds_for_the_rest_of_its_day(tmp_path):
    engine, _, ticks = _blow_the_daily_budget(tmp_path)
    ticks["now"] = datetime(2026, 11, 4, 16, 59, tzinfo=timezone.utc)  # 23:59 in Bangkok
    assert engine.tick().reject.code is RejectCode.HALTED
    assert engine.state.halted is True


def test_a_daily_loss_halt_lifts_itself_at_thai_midnight(tmp_path):
    engine, _, ticks = _blow_the_daily_budget(tmp_path)
    ticks["now"] = datetime(2026, 11, 4, 17, 0, tzinfo=timezone.utc)  # 00:00 in Bangkok
    result = engine.tick()
    assert engine.state.halted is False
    assert result.receipt is not None
    assert EngineState.load(tmp_path / "state.json").halted is False


def test_a_daily_loss_halt_from_yesterday_is_lifted_on_start(tmp_path):
    _blow_the_daily_budget(tmp_path)
    engine, _, _ = make_engine(tmp_path, clock_start=START + timedelta(days=1))
    assert engine.state.halted is False
    assert engine.state.halt_day == ""


def test_a_drawdown_halt_waits_for_a_human_however_many_days_pass(tmp_path):
    engine, _, ticks = make_engine(tmp_path)
    engine.halt("max_drawdown: equity 8000 is at or below the drawdown floor")
    ticks["now"] = START + timedelta(days=3)
    assert engine.tick().reject.code is RejectCode.HALTED
    assert engine.state.halted is True


def test_a_human_halt_waits_for_a_human_too(tmp_path):
    engine, _, ticks = make_engine(tmp_path)
    engine.halt("manual test")
    ticks["now"] = START + timedelta(days=1)
    assert engine.tick().reject.code is RejectCode.HALTED


def test_a_daily_halt_without_its_day_is_left_alone(tmp_path):
    # A state file from before halt_day existed cannot say when it began.
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "day": "2026-11-03",
                "halted": True,
                "halt_reason": "daily_loss_limit: today's realised loss -308",
            }
        ),
        encoding="utf-8",
    )
    engine, _, _ = make_engine(tmp_path)
    assert engine.state.halted is True
    assert engine.tick().reject.code is RejectCode.HALTED


def test_resume_forgets_the_halt_day(tmp_path):
    engine, _, _ = _blow_the_daily_budget(tmp_path)
    engine.resume()
    assert EngineState.load(tmp_path / "state.json").halt_day == ""


def test_the_start_up_hint_names_a_flag_that_exists(tmp_path, caplog):
    engine, _, _ = make_engine(tmp_path)
    engine.halt("manual test")
    with caplog.at_level("ERROR"):
        engine.start()
    assert "--resume" in caplog.text
    assert "`tradebot resume`" not in caplog.text


# --- a polite stop ----------------------------------------------------------


def _engine_with_stop(tmp_path):
    engine, broker, ticks = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.stop_path = tmp_path / "stop.request"
    return engine


def test_a_stop_file_ends_the_loop_before_the_next_tick(tmp_path):
    engine = _engine_with_stop(tmp_path)

    def press_stop(seconds):
        engine.stop_path.write_text("", encoding="utf-8")

    assert engine.run(max_iterations=10, sleeper=press_stop) == 0
    assert engine.ticks == 1
    assert engine.stopped_on_request is True
    assert not engine.stop_path.exists()


def test_a_stop_file_left_from_an_earlier_run_is_ignored(tmp_path):
    engine = _engine_with_stop(tmp_path)
    engine.stop_path.write_text("", encoding="utf-8")
    assert engine.run(max_iterations=2, sleeper=lambda s: None) == 0
    assert engine.ticks == 2
    assert engine.stopped_on_request is False


def test_waiting_for_the_next_tick_wakes_early_on_a_stop(tmp_path):
    engine = _engine_with_stop(tmp_path)
    slept: list[float] = []

    def nap(seconds):
        slept.append(seconds)
        engine.stop_path.write_text("", encoding="utf-8")

    engine._nap(60, nap)
    assert slept == [0.5]


def test_without_a_stop_file_the_wait_is_one_plain_sleep(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    slept: list[float] = []
    engine._nap(60, slept.append)
    assert slept == [60]


def test_asking_to_stop_ends_the_loop_before_the_next_tick(tmp_path):
    engine = _engine_with_stop(tmp_path)

    def ask(_seconds):
        engine.ask_to_stop()

    assert engine.run(max_iterations=10, sleeper=ask) == 0
    assert engine.ticks == 1
    assert engine.stopped_on_request is True


def test_asking_to_stop_needs_no_stop_file(tmp_path):
    # A SIGTERM arrives whether or not the board is watching, and a host
    # that is taking the disk away is the worst moment to need to write to it.
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.stop_path = None

    def ask(_seconds):
        engine.ask_to_stop()

    assert engine.run(max_iterations=10, sleeper=ask) == 0
    assert engine.ticks == 1
    assert engine.stopped_on_request is True


def test_waiting_for_the_next_tick_wakes_early_when_asked_to_stop(tmp_path):
    engine = _engine_with_stop(tmp_path)
    slept: list[float] = []

    def nap(seconds):
        slept.append(seconds)
        engine.ask_to_stop()

    engine._nap(60, nap)
    assert slept == [0.5]


def test_a_stop_asked_for_mid_tick_still_saves_the_state(tmp_path):
    # The point of the polite stop: what the bot knows reaches the disk.
    engine = _engine_with_stop(tmp_path)
    engine.ask_to_stop()
    assert engine.run(max_iterations=10, sleeper=lambda _s: None) == 0
    assert engine.ticks == 0
    assert engine.state_path.exists()


# --- bounded files, and a state file that will not write ---------------------
#
# Both come from the same place: a bot hosted on a volume rather than on the
# machine of the person who wrote it.  The trail grew without end, so the disk
# filled; and the file that carries a halt was written with no guard at all,
# so a full disk turned a halt into a traceback and left the position behind.


def _unwritable(tmp_path):
    """A path that cannot be created, because its parent is a file."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    return blocker / "state.json"


def test_the_audit_trail_rolls_over_once_it_gets_big(tmp_path, monkeypatch):
    monkeypatch.setattr("tradebot.core.engine.AUDIT_ROTATE_BYTES", 200)
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    for _ in range(12):
        engine.tick()
    rolled = tmp_path / "audit.jsonl.1"
    assert rolled.exists(), "the trail should have been rolled over"
    # Two generations and no more.  The oldest rows are dropped, and that is
    # the deal being struck: a trail with a ceiling, instead of a trail that
    # eventually takes the disk the halt has to be written to.
    assert not (tmp_path / "audit.jsonl.2").exists()
    total = engine.audit_path.stat().st_size + rolled.stat().st_size
    assert total < 4 * 200, f"the trail is not bounded: {total} bytes after 12 ticks"
    # The newest row is in the live file, which is where a reader starts.
    last = engine.audit_path.read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(last)["symbol"] == SYMBOL


def test_the_first_audit_row_of_a_run_has_nothing_to_roll(tmp_path, monkeypatch):
    monkeypatch.setattr("tradebot.core.engine.AUDIT_ROTATE_BYTES", 200)
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    engine.tick()
    assert not (tmp_path / "audit.jsonl.1").exists()
    assert engine.audit_path.exists()


def test_it_will_not_trade_when_the_state_file_cannot_be_written(tmp_path):
    # A halt that cannot reach the disk is a kill switch with no teeth
    # tomorrow, so the run ends before an order is ever sent.
    engine, broker, _ = make_engine(tmp_path)
    engine.state_path = _unwritable(tmp_path)
    assert engine.run(max_iterations=5, sleeper=lambda _s: None) == 1
    assert engine.ticks == 0
    assert broker.fetch_positions() == {}


def test_a_state_file_that_stops_being_writable_ends_the_run(tmp_path):
    engine, _, _ = make_engine(tmp_path, strategy=ScriptedStrategy(side=None))
    bad = _unwritable(tmp_path)

    def break_the_disk(_seconds):
        engine.state_path = bad

    # The first tick runs and is saved; the disk goes away while it naps.
    assert engine.run(max_iterations=5, sleeper=break_the_disk) == 1
    assert engine.ticks == 2


def test_halting_does_not_raise_when_the_state_file_cannot_be_written(tmp_path):
    # The halt still happens in memory and still says why.  What it must not
    # do is come out as a traceback on the way to the disk.
    engine, _, _ = make_engine(tmp_path)
    engine.state_path = _unwritable(tmp_path)
    engine.halt("DAILY_LOSS_LIMIT: out of budget")
    assert engine.state.halted is True
    assert engine.state.halt_reason == "DAILY_LOSS_LIMIT: out of budget"


# --- which account the state file belongs to ---------------------------------

GRVT_KEYS = {"grvt": {"api_key": "k", "private_key": "p", "trading_account_id": "acct-1"}}


def test_the_state_file_records_which_account_it_is(tmp_path):
    """Written at start-up, so the next run can tell whether the file is its own."""
    engine, _, _ = make_engine(tmp_path, config_data=GRVT_KEYS)
    saved = EngineState.load(tmp_path / "state.json")
    assert saved.account == engine.config.account_fingerprint() != ""


def test_a_paper_state_file_belongs_to_no_account(tmp_path):
    """No credentials, no account: nothing for the file to be checked against."""
    make_engine(tmp_path)
    assert EngineState.load(tmp_path / "state.json").account == ""


def test_a_state_file_from_another_account_is_refused(tmp_path, caplog):
    """The bug this guard exists for, in miniature.

    A state file carries a peak equity, a daily baseline and any halt, and all
    three belong to one account.  On a real deploy (3 Dec 2026) the trading
    account id was swapped and the bot read the previous account's 29,405 peak
    against the new account's 100 USDT, then halted for a 99.7% drawdown that
    had never happened.  Refusing here is also what stops the reverse trick:
    clearing a drawdown halt by switching accounts and switching back.
    """
    config = load_config(data={**GRVT_KEYS, "trading": {"symbol": SYMBOL}}, env={})
    state = tmp_path / "state.json"
    EngineState(peak_equity=D("29405.76"), account="0123456789ab").save(state)
    engine = Engine(
        config=config,
        broker=PaperBroker(fixed_price(100_000), config.instrument, equity=D(100)),
        strategy=ScriptedStrategy(),
        state_path=state,
    )
    log = logging.getLogger("tradebot")
    with caplog.at_level(logging.ERROR, logger="tradebot"):
        assert _state_is_this_accounts(engine, config, log) == 2
    said = caplog.text
    assert "0123456789ab" in said and config.account_fingerprint() in said
    assert "--resume is not the answer" in said
    # And the peak it refused to use is still in the file, unread and unchanged.
    assert EngineState.load(state).peak_equity == D("29405.76")


def test_its_own_state_file_is_not_refused(tmp_path):
    config = load_config(data={**GRVT_KEYS, "trading": {"symbol": SYMBOL}}, env={})
    state = tmp_path / "state.json"
    EngineState(account=config.account_fingerprint()).save(state)
    engine = Engine(
        config=config,
        broker=PaperBroker(fixed_price(100_000), config.instrument),
        strategy=ScriptedStrategy(),
        state_path=state,
    )
    assert _state_is_this_accounts(engine, config, logging.getLogger("tradebot")) is None


def test_a_state_file_written_before_this_guard_is_adopted_not_refused(tmp_path):
    """Every state file in the field today has no account in it.

    Refusing those would stop every bot already running the moment it is
    upgraded, for a mismatch nobody can confirm.  An unmarked file is taken as
    this account's and stamped at start-up; from then on it is checked.
    """
    config = load_config(data={**GRVT_KEYS, "trading": {"symbol": SYMBOL}}, env={})
    state = tmp_path / "state.json"
    EngineState(peak_equity=D("500")).save(state)
    assert "account" in json.loads(state.read_text(encoding="utf-8"))
    engine = Engine(
        config=config,
        broker=PaperBroker(fixed_price(100_000), config.instrument),
        strategy=ScriptedStrategy(),
        state_path=state,
    )
    assert _state_is_this_accounts(engine, config, logging.getLogger("tradebot")) is None
    engine.start()
    assert EngineState.load(state).account == config.account_fingerprint()


def test_a_deposit_shifts_the_days_baseline_instead_of_passing_as_profit(tmp_path):
    """Money arriving is not a winning day, and must not buy a bigger budget.

    This is the 3 December 2026 run: an account topped up from 100 to 10,000
    with the day's baseline still reading 100.  A 3% daily budget was then 3
    USDT measured against an account holding 10,000, so the gate that should
    have stopped the run at -300 could never fire at all.
    """
    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state.day = trading_day(START)
    engine.state.day_start_equity = D("100")
    engine.state.peak_equity = D("100")
    engine.state.last_equity = D("90")  # the day is 10 down before the top-up

    engine._roll_day(START, D("10090"))

    assert engine.state.day_start_equity == D("10100"), "baseline moved by the 10000"
    assert engine.state.peak_equity == D("10100"), "the drawdown peak moved with it"
    assert D("10090") - engine.state.day_start_equity == D(
        "-10"
    ), "the day is still 10 down: a deposit does not erase the morning's loss"


def test_the_drawdown_floor_keeps_its_distance_across_a_deposit(tmp_path):
    """The kill switch must mean the same thing before and after the money.

    Without the shift the peak stays where it was and the floor sits far
    below the new equity, which turns a 10% kill switch into no kill switch.
    """
    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state.day = trading_day(START)
    engine.state.peak_equity = D("100")
    engine.state.day_start_equity = D("100")
    engine.state.last_equity = D("100")

    engine._roll_day(START, D("10100"))

    floor = engine.state.peak_equity * D("0.9")
    assert floor == D("9090"), "10% below the account as it stands now"


def test_an_ordinary_winning_tick_is_not_mistaken_for_a_deposit(tmp_path):
    """A 10% tick is a good trade, not a transfer, and must not move anything."""
    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.ticks = 5  # a tick in the middle of a run, not the first one
    engine.state.day = trading_day(START)
    engine.state.day_start_equity = D("100")
    engine.state.peak_equity = D("100")
    engine.state.last_equity = D("100")

    engine._roll_day(START, D("110"))

    assert engine.state.day_start_equity == D("100")
    assert engine.state.peak_equity == D("100")


def test_money_leaving_still_counts_as_a_loss(tmp_path):
    """A withdrawal looks exactly like a drawdown, and is left to halt.

    A bot that explains its own losses away has no kill switch.  Only money
    arriving is handled on its own; money leaving waits for a human.
    """
    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state.day = trading_day(START)
    engine.state.day_start_equity = D("10000")
    engine.state.peak_equity = D("10000")
    engine.state.last_equity = D("10000")

    engine._roll_day(START, D("100"))

    assert engine.state.day_start_equity == D("10000"), "the gates still see the fall"
    assert engine.state.peak_equity == D("10000")


def test_a_deposit_made_while_the_bot_was_off_is_still_a_deposit(tmp_path):
    """The equity of the last tick outlives the process, so the first tick
    after a restart can tell a top-up from a night of trading."""
    state = tmp_path / "state.json"
    EngineState(
        day=trading_day(START),
        day_start_equity=D("100"),
        peak_equity=D("100"),
        last_equity=D("100"),
    ).save(state)

    reloaded = EngineState.load(state)
    assert reloaded.last_equity == D("100"), "it survives the restart"

    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state = reloaded
    engine._roll_day(START, D("10100"))

    assert engine.state.day_start_equity == D("10100")


def test_a_top_up_while_the_bot_was_off_is_a_deposit_at_any_size(tmp_path):
    """The bot cannot have earned money in the hours it was not running.

    A 10% overnight top-up is below the jump test that catches a transfer
    mid-run, and this is how it was missed on 3 December 2026: the daily
    budget went on measuring from an account that no longer existed.  On the
    first tick of a process holding no position, more money than last time
    is money somebody put there.
    """
    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state.day = trading_day(START)
    engine.state.day_start_equity = D("9000")
    engine.state.peak_equity = D("9000")
    engine.state.last_equity = D("9000")
    assert engine.ticks == 0, "nothing has run in this process yet"

    engine._roll_day(START, D("10000"), positions=())

    assert engine.state.day_start_equity == D("10000")
    assert engine.state.peak_equity == D("10000")


def test_a_position_left_open_is_not_a_deposit(tmp_path):
    """Holding something, the price can move the account on its own.

    That is a profit the bot has to answer for, not money arriving, so the
    small-jump path is closed whenever the first tick finds a position.
    """
    from tradebot.types import Position, Side

    engine, _broker, _ticks = make_engine(tmp_path, equity=100)
    engine.state.day = trading_day(START)
    engine.state.day_start_equity = D("9000")
    engine.state.peak_equity = D("9000")
    engine.state.last_equity = D("9000")
    held = Position(symbol=SYMBOL, side=Side.BUY, qty=D("1"), entry_price=D("100"))

    engine._roll_day(START, D("10000"), positions=(held,))

    assert engine.state.day_start_equity == D("9000"), "a gain it must answer for"


def test_a_losing_open_position_is_in_the_equity_the_gates_read(tmp_path):
    """Otherwise the kill switch cannot see the trade that is losing money.

    GRVT reports an equity that only moves when a position closes, which on
    3 December 2026 meant a position 250 USDT down left every gate reading
    the same number it had read while that position was 30 up.
    """
    from tradebot.types import Position, Side

    engine, broker, _ticks = make_engine(tmp_path, price=100, equity=D("1000"))
    held = Position(symbol=SYMBOL, side=Side.BUY, qty=D("2"), entry_price=D("120"))
    assert broker.equity_includes_unrealized is False, "the paper balance is realised-only"

    marked = engine._mark_to_market(D("1000"), D("100"), {SYMBOL: held})

    assert marked == D("960"), "1000 held, 40 lost on the open position"


def test_a_short_is_marked_the_other_way(tmp_path):
    from tradebot.types import Position, Side

    engine, _broker, _ticks = make_engine(tmp_path, price=100, equity=D("1000"))
    held = Position(symbol=SYMBOL, side=Side.SELL, qty=D("2"), entry_price=D("120"))

    assert engine._mark_to_market(D("1000"), D("100"), {SYMBOL: held}) == D("1040")


def test_an_exchange_that_already_counts_it_is_not_counted_twice(tmp_path):
    """Most exchanges carry open positions in the equity they report.

    Adding it again there would be worse than not adding it at all: the gates
    would see double the loss and halt a bot that is fine.
    """
    from tradebot.types import Position, Side

    engine, broker, _ticks = make_engine(tmp_path, price=100, equity=D("1000"))
    broker.equity_includes_unrealized = True
    held = Position(symbol=SYMBOL, side=Side.BUY, qty=D("2"), entry_price=D("120"))

    assert engine._mark_to_market(D("1000"), D("100"), {SYMBOL: held}) == D("1000")


def test_only_the_symbol_this_tick_priced_is_marked(tmp_path):
    """A position in another market has no price here, and a guessed one
    would be worse than leaving it out."""
    from tradebot.types import Position, Side

    engine, _broker, _ticks = make_engine(tmp_path, price=100, equity=D("1000"))
    elsewhere = Position(symbol="ETH_USDT_Perp", side=Side.BUY, qty=D("2"), entry_price=D("120"))

    assert engine._mark_to_market(D("1000"), D("100"), {"ETH_USDT_Perp": elsewhere}) == D("1000")


# --- recorded order flow -------------------------------------------------------


class RemembersFlow(ScriptedStrategy):
    def __init__(self):
        super().__init__(side=None)
        self.flow: list = []

    def get_signal(self, market: MarketView) -> Signal | None:
        self.flow = list(market.flow)
        return None


def test_the_live_loop_hands_the_strategy_the_recorded_flow(tmp_path):
    tape = tmp_path / "tape" / "hyperliquid" / "BTC" / f"{START.date().isoformat()}.jsonl"
    tape.parent.mkdir(parents=True)
    t0 = int(START.timestamp() * 1000)
    rows = [{"k": "live", "t": t0 + s * 1000} for s in range(0, 61, 5)]
    rows.insert(1, {"t": t0 + 2000, "px": "100000", "sz": "0.25", "side": "A", "tid": 1})
    tape.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    strategy = RemembersFlow()
    flow = {"source": "hyperliquid", "symbol": "BTC", "dir": str(tmp_path / "tape")}
    engine, _, ticks = make_engine(
        tmp_path, strategy=strategy, config_data={"trading": {"timeframe": "1m"}, "flow": flow}
    )

    ticks["now"] = START + timedelta(seconds=62)
    engine.tick()

    (bar,) = strategy.flow
    assert (bar.open_time, bar.sell_volume, bar.delta) == (START, D("0.25"), D("-0.25"))


def test_a_tape_that_cannot_be_read_is_no_flow_not_a_failed_tick(tmp_path):
    (tmp_path / "tape").write_text("a file where the folder should be", encoding="utf-8")
    strategy = RemembersFlow()
    flow = {"source": "hyperliquid", "symbol": "BTC", "dir": str(tmp_path / "tape")}
    engine, _, _ = make_engine(tmp_path, strategy=strategy, config_data={"flow": flow})

    result = engine.tick()

    assert result.error is None
    assert strategy.flow == []
