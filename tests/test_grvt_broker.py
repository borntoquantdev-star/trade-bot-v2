"""The GRVT broker, exercised with a stub ccxt-style client.

No network and no SDK. Payload shapes follow the types published in
``grvt-pysdk`` (``Instrument``, ``Ticker``, ``Positions``), so if those change
these tests fail before anything reaches an exchange.
"""

import pytest

from tradebot.brokers.base import BrokerAuthError, BrokerError
from tradebot.brokers.grvt import (
    DEFAULT_MIN_NOTIONAL,
    GrvtBroker,
    SessionRefused,
    describe_login_reply,
    numeric_client_order_id,
    raise_for_error,
    read_candles,
    read_equity,
    read_instrument,
    read_order_id,
    read_positions,
    read_price,
)
from tradebot.core.config import load_config
from tradebot.money import D
from tradebot.risk import risk_gate
from tradebot.types import InstrumentSpec, PortfolioState, Side, Signal

SYMBOL = "BTC_USDT_Perp"
FALLBACK = InstrumentSpec.build(SYMBOL, "0.1", "0.001", "500", price_sig_figs=0, min_qty="0.001")

MARKET = {
    "instrument": SYMBOL,
    "instrument_hash": "0xabc",
    "base": "BTC",
    "quote": "USDT",
    "kind": "PERPETUAL",
    "base_decimals": 4,
    "quote_decimals": 2,
    "tick_size": "0.5",
    "min_size": "0.002",
    "max_position_size": "100",
}

POSITIONS = [
    {"instrument": SYMBOL, "size": "0.25", "entry_price": "99000"},
    {"instrument": "ETH_USDT_Perp", "size": "-2", "entry_price": "3000"},
    {"instrument": "SOL_USDT_Perp", "size": "0"},
]


class StubClient:
    def __init__(self, **payloads):
        self.payloads = payloads
        self.calls: list[tuple] = []

    def _answer(self, name, default=None, **kwargs):
        self.calls.append((name, kwargs))
        value = self.payloads.get(name, default)
        if isinstance(value, Exception):
            raise value
        return value

    def fetch_ticker(self, symbol, params={}):  # noqa: B006
        return self._answer("fetch_ticker", {"mark_price": "100000"}, symbol=symbol)

    def fetch_market(self, symbol):
        return self._answer("fetch_market", MARKET, symbol=symbol)

    def fetch_balance(self, type="sub-account"):  # noqa: A002
        return self._answer("fetch_balance", {"total_equity": "25000"})

    def fetch_positions(self, symbols=[], params={}):  # noqa: B006
        return self._answer("fetch_positions", POSITIONS, symbols=symbols)

    def fetch_ohlcv(self, symbol, timeframe="1m", since=0, limit=10, params={}):  # noqa: B006
        return self._answer(
            "fetch_ohlcv",
            [[1762200000000, "99000", "99500", "98900", "99400", "12"]],
            symbol=symbol,
            timeframe=timeframe,
            since=since,
            limit=limit,
        )

    def create_order(self, **kwargs):
        return self._answer("create_order", {"result": {"order_id": "ex-1"}}, **kwargs)

    def cancel_order(self, id=None, symbol=None, params={}):  # noqa: A002,B006
        return self._answer("cancel_order", True, id=id, symbol=symbol, params=params)


def broker(**payloads) -> GrvtBroker:
    config = load_config(
        data={"grvt": {"api_key": "k", "private_key": "p", "trading_account_id": "a"}}, env={}
    )
    instance = GrvtBroker(config.grvt, client=StubClient(**payloads), fallback_instrument=FALLBACK)
    instance.connect()
    return instance


# --- prices ------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"mark_price": "100000.5"},
        {"last": "100000.5"},
        {"last_price": "100000.5"},
        {"result": {"last_price": "100000.5"}},
    ],
)
def test_reads_a_price_from_every_known_shape(payload):
    assert read_price(payload, SYMBOL) == D("100000.5")


def test_a_price_of_zero_is_refused():
    with pytest.raises(BrokerError):
        read_price({"mark_price": "0"}, SYMBOL)


def test_a_raw_scaled_price_is_caught_instead_of_used():
    """The raw API scales prices by 1e9 - using that would size orders wildly."""
    with pytest.raises(BrokerError, match="1e9"):
        read_price({"mark_price": "100000000000000"}, SYMBOL)


def test_an_unknown_ticker_shape_is_refused():
    with pytest.raises(BrokerError, match="no usable price"):
        read_price({"something": 1}, SYMBOL)


def test_the_broker_fetches_a_price():
    assert broker().fetch_mark_price(SYMBOL) == D("100000")


# --- instruments --------------------------------------------------------------


def test_instrument_precision_comes_from_the_market_reply():
    spec = read_instrument(MARKET, SYMBOL, FALLBACK)
    assert spec.tick_size == D("0.5")
    # Not 10 ** -base_decimals. GRVT publishes base_decimals: 9 for BTC and
    # then refuses a nine-decimal order with "2065 Order size too granular";
    # min_size is the step the matching engine actually takes.
    assert spec.lot_step == D("0.002"), "lot step = min_size"
    assert spec.min_qty == D("0.002"), "GRVT publishes min_size in the base asset"
    assert spec.price_sig_figs == 0, "no significant-figure rule on GRVT"
    assert spec.min_notional == FALLBACK.min_notional, "this reply carries no min_notional"


def test_a_published_minimum_value_is_used_instead_of_the_fallback():
    # The live venue does publish it now: BTC_USDT_Perp says 100.0.
    spec = read_instrument({**MARKET, "min_notional": "100.0"}, SYMBOL, FALLBACK)
    assert spec.min_notional == D("100.0")


def test_a_size_that_is_finer_than_the_step_is_rounded_to_the_step():
    # The rejected order was 0.145451585 on a 0.001 step.
    spec = read_instrument({**MARKET, "min_size": "0.001"}, SYMBOL, FALLBACK)
    assert spec.round_qty(D("0.145451585")) == D("0.145")


def test_missing_instrument_fields_fall_back():
    spec = read_instrument({"tick_size": "0.5"}, SYMBOL, FALLBACK)
    assert spec.tick_size == D("0.5")
    assert spec.lot_step == FALLBACK.lot_step
    assert spec.min_qty == FALLBACK.min_qty


def test_an_error_reply_falls_back_entirely():
    assert read_instrument({"code": 500}, SYMBOL, FALLBACK) == FALLBACK


def test_the_broker_caches_the_instrument():
    b = broker()
    spec = b.fetch_instrument(SYMBOL)
    assert b.fetch_instrument(SYMBOL) is spec
    assert spec.lot_step == D("0.002"), "the step is min_size from the reply"


def test_a_broker_without_any_instrument_source_says_so():
    config = load_config(env={})
    bare = GrvtBroker(config.grvt, client=StubClient())
    with pytest.raises(BrokerError, match="instrument"):
        bare.fetch_instrument(SYMBOL)


def test_the_default_min_notional_is_documented():
    assert D(500) == DEFAULT_MIN_NOTIONAL


# --- account -----------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [{"total_equity": "25000"}, {"result": {"equity": "25000"}}, {"total": {"USDT": "25000"}}],
)
def test_reads_equity(payload):
    assert read_equity(payload) == D(25000)


def test_an_unreadable_balance_is_an_error():
    with pytest.raises(BrokerError):
        read_equity({"nothing": True})


def test_reads_positions_and_drops_flat_rows():
    positions = read_positions(POSITIONS)
    assert set(positions) == {SYMBOL, "ETH_USDT_Perp"}
    assert positions[SYMBOL].side is Side.BUY
    assert positions[SYMBOL].qty == D("0.25")
    assert positions["ETH_USDT_Perp"].side is Side.SELL, "size ติดลบ = short"
    assert positions["ETH_USDT_Perp"].qty == D(2)


def test_the_broker_filters_positions_by_symbol():
    b = broker()
    assert set(b.fetch_positions(SYMBOL)) == {SYMBOL}
    assert set(b.fetch_positions()) == {SYMBOL, "ETH_USDT_Perp"}


# --- candles ------------------------------------------------------------------


def test_reads_ccxt_style_candles():
    rows = [
        [1762200300000, "99400", "99900", "99300", "99800", "9"],
        [1762200000000, "99000", "99500", "98900", "99400", "12"],
    ]
    candles = read_candles(rows, SYMBOL, "5m")
    assert [c.close for c in candles] == [D("99400"), D("99800")], "เรียงเก่าไปใหม่"
    assert candles[0].high == D("99500")


def test_reads_mapping_style_candles():
    rows = [
        {"open_time": 1762200000000, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 3}
    ]
    assert read_candles(rows, SYMBOL, "5m")[0].close == D("1.5")


def test_nanosecond_timestamps_are_handled():
    rows = [[1762200000000000000, "1", "2", "0.5", "1.5", "3"]]
    assert read_candles(rows, SYMBOL, "5m")[0].open_time.year == 2025


def test_an_unreadable_candle_is_an_error():
    with pytest.raises(BrokerError, match="unreadable candle"):
        read_candles([["soon", "1", "2", "3", "4"]], SYMBOL, "5m")


def test_no_candles_is_an_empty_list():
    assert read_candles(None, SYMBOL, "5m") == []
    assert read_candles([], SYMBOL, "5m") == []


def test_the_broker_asks_for_the_window_it_wants():
    b = broker()
    b.fetch_candles(SYMBOL, "5m", 50)
    _, kwargs = next(c for c in b.client.calls if c[0] == "fetch_ohlcv")
    assert kwargs["timeframe"] == "5m"
    assert kwargs["limit"] == 51


def test_an_unknown_interval_is_refused():
    with pytest.raises(BrokerError, match="interval"):
        broker().fetch_candles(SYMBOL, "7m", 10)


# --- client order ids ---------------------------------------------------------


def test_the_hex_id_folds_to_a_stable_uint32():
    assert numeric_client_order_id("89c7ffc74d14687c635c3ab535fbec15") == 0x89C7FFC7
    assert numeric_client_order_id("0x89c7ffc74d14687c635c3ab535fbec15") == 0x89C7FFC7


def test_the_same_signal_keeps_the_same_numeric_id():
    a = numeric_client_order_id("a" * 32)
    b = numeric_client_order_id("a" * 32)
    assert a == b
    assert 0 <= a <= 0xFFFFFFFF


def test_a_non_hex_id_is_an_error():
    with pytest.raises(BrokerError, match="hexadecimal"):
        numeric_client_order_id("not-hex!")


# --- placing orders -----------------------------------------------------------


def approved_order():
    config = load_config(env={})
    spec = read_instrument(MARKET, SYMBOL, FALLBACK)
    signal = Signal.build(SYMBOL, "buy", "100000", "99000", reason="unit test")
    state = PortfolioState(equity=D("50000"), peak_equity=D("50000"))
    from tradebot.core.engine import utc_now

    decision = risk_gate(signal, state, config.risk, spec, D("100000"), utc_now())
    assert not hasattr(decision, "code"), decision
    return decision


def test_orders_go_out_as_limit_orders_with_a_numeric_client_id():
    order = approved_order()
    b = broker()
    receipt = b.place_order(order)
    _, kwargs = b.client.calls[-1]
    assert kwargs["order_type"] == "limit"
    assert kwargs["side"] == "buy"
    assert kwargs["params"]["client_order_id"] == numeric_client_order_id(order.client_order_id)
    assert kwargs["params"]["reduce_only"] is False
    assert receipt.broker_order_id == "ex-1"
    assert receipt.simulated is False


@pytest.mark.parametrize(
    "payload",
    [
        {"result": {"order_id": "abc"}},
        {"order_id": "abc"},
        {"metadata": {"client_order_id": "abc"}},
    ],
)
def test_reads_an_order_id(payload):
    assert read_order_id(payload) == "abc"


def test_a_reply_without_an_id_says_to_reconcile():
    with pytest.raises(BrokerError, match="reconcile"):
        read_order_id({"result": {}})


def test_an_error_code_is_not_swallowed():
    with pytest.raises(BrokerError, match="3001"):
        read_order_id({"code": 3001, "message": "rejected", "result": {"order_id": "x"}})


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 3001, "message": "insufficient margin"},
        {"error": "bad signature"},
        {"status": 400, "message": "bad request"},
    ],
)
def test_every_shape_of_failure_is_an_error(payload):
    with pytest.raises(BrokerError):
        raise_for_error(payload, "thing")


def test_a_rejected_order_raises():
    with pytest.raises(BrokerError, match="insufficient"):
        broker(create_order={"code": 3001, "message": "insufficient margin"}).place_order(
            approved_order()
        )


# --- closing, cancelling, leverage --------------------------------------------


def test_closing_uses_a_reduce_only_market_order():
    b = broker()
    receipt = b.close_position(SYMBOL)  # held long 0.25
    _, kwargs = b.client.calls[-1]
    assert kwargs["order_type"] == "market"
    assert kwargs["side"] == "sell"
    assert kwargs["params"]["reduce_only"] is True
    assert receipt.qty == D("0.25")


def test_closing_a_short_buys_back():
    b = broker()
    b.close_position("ETH_USDT_Perp")
    assert b.client.calls[-1][1]["side"] == "buy"


def test_closing_nothing_is_not_an_error():
    assert broker(fetch_positions=[]).close_position(SYMBOL) is None


def test_cancelling_sends_the_numeric_id():
    b = broker()
    b.cancel_order(SYMBOL, "89c7ffc74d14687c635c3ab535fbec15")
    _, kwargs = b.client.calls[-1]
    assert kwargs["params"]["client_order_id"] == 0x89C7FFC7


def test_set_leverage_says_it_cannot_and_why():
    with pytest.raises(BrokerError, match="web interface"):
        broker().set_leverage(SYMBOL, D(5))


def test_an_unconnected_broker_refuses_to_work():
    config = load_config(env={})
    b = GrvtBroker(config.grvt, fallback_instrument=FALLBACK)
    with pytest.raises(BrokerError, match="not connected"):
        b.fetch_equity()


# --- the factory ---------------------------------------------------------------


def test_the_factory_picks_the_broker_for_the_configured_exchange():
    from tradebot.brokers import build_live_broker

    grvt = build_live_broker(load_config(env={}))
    assert grvt.name == "grvt"

    hl = build_live_broker(load_config(data={"exchange": "hyperliquid"}, env={}))
    assert hl.name == "hyperliquid"


# --- finding the order again on the exchange ----------------------------------


def test_an_entry_remembers_the_id_the_exchange_files_it_under():
    # GRVT answers a create with order id "0x00" - the real id comes later -
    # so the only handle on the order in the exchange's history is the
    # uint32 client id it was sent with.
    order = approved_order()
    receipt = broker().place_order(order)
    assert receipt.venue_client_order_id == str(numeric_client_order_id(order.client_order_id))


def test_an_exit_remembers_the_id_the_sdk_chose_for_it():
    answer = {"result": {"order_id": "0x00", "metadata": {"client_order_id": "4087321"}}}
    receipt = broker(create_order=answer).close_position(SYMBOL)
    assert receipt is not None
    assert receipt.venue_client_order_id == "4087321"


def test_a_reply_without_the_echo_leaves_the_exit_id_empty_rather_than_failing():
    receipt = broker().close_position(SYMBOL)
    assert receipt is not None
    assert receipt.venue_client_order_id == ""


def _sdk_that_returns(monkeypatch, cookie):
    """Stand in for ``grvt-pysdk``, installed or not.

    ``connect()`` imports the SDK lazily, so the test replaces the modules in
    ``sys.modules`` rather than patching an attribute on a real one.  That
    keeps these two tests runnable in the offline CI job, which installs the
    package without its ``[grvt]`` extra on purpose - the whole file is
    written to need no network and no SDK, and importing one here was my
    mistake.
    """
    import sys
    import types

    client_module = types.ModuleType("pysdk.grvt_ccxt")

    class FakeClient:
        _cookie = cookie

        def __init__(self, *_args, **_kwargs):
            self.markets = {}

    client_module.GrvtCcxt = FakeClient
    env_module = types.ModuleType("pysdk.grvt_ccxt_env")
    env_module.GrvtEnv = lambda value: value
    package = types.ModuleType("pysdk")
    package.grvt_ccxt = client_module
    package.grvt_ccxt_env = env_module
    monkeypatch.setitem(sys.modules, "pysdk", package)
    monkeypatch.setitem(sys.modules, "pysdk.grvt_ccxt", client_module)
    monkeypatch.setitem(sys.modules, "pysdk.grvt_ccxt_env", env_module)


def _broker_without_a_client() -> GrvtBroker:
    config = load_config(
        data={"grvt": {"api_key": "k", "private_key": "p", "trading_account_id": "a"}}, env={}
    )
    return GrvtBroker(config.grvt, fallback_instrument=FALLBACK)


def test_connect_refuses_a_session_the_exchange_never_granted(monkeypatch):
    """The SDK logs in during construction and says nothing when it fails.

    A refused login leaves its ``_cookie`` as ``None`` and raises nothing;
    public endpoints keep answering, so the object looks healthy.  Trusting
    that is how a bot reaches its trading loop with no session and logs in
    again on every single call - the traffic that gets a key throttled.
    """
    _sdk_that_returns(monkeypatch, None)
    instance = _broker_without_a_client()
    with pytest.raises(BrokerAuthError) as caught:
        instance.connect()
    assert "no session cookie" in str(caught.value)
    assert "--doctor --live" in str(caught.value), "the message must say how to check the key"
    assert instance.client is None, "a broker with no session must not look connected"


def test_connect_accepts_a_session_the_exchange_granted(monkeypatch):
    _sdk_that_returns(monkeypatch, {"gravity": "x", "expires": 9e9, "X-Grvt-Account-Id": "1"})
    instance = _broker_without_a_client()
    instance.connect()
    assert instance.client is not None


# --- a refused call must not read like a change of format ---------------

#: What the ccxt client hands back when an authenticated POST is refused: the
#: envelope it meant to fill in, with nothing in it.  Taken from a real halt
#: on 4 December 2026, where it was reported as "carried no equity" and sent
#: the reader to the parsing code for an hour.
REFUSED_BALANCE = {
    "info": {},
    "timestamp": None,
    "datetime": None,
    "free": {},
    "used": {},
    "total": {},
}


def test_an_empty_envelope_is_reported_as_a_refusal_not_a_missing_field():
    with pytest.raises(SessionRefused) as refused:
        read_equity(REFUSED_BALANCE)
    assert "refused" in str(refused.value)
    assert "not a change of reply format" in str(refused.value)


def test_a_balance_that_really_has_no_equity_is_still_a_plain_error():
    # Keeps the two apart: an unknown shape is a parsing problem and should
    # not make the broker throw a working session away.
    with pytest.raises(BrokerError) as exc:
        read_equity({"nothing": True})
    assert not isinstance(exc.value, SessionRefused)


def test_a_positions_reply_with_no_positions_field_is_never_read_as_flat():
    # The dangerous one. A flat account answers "positions": []; a reply with
    # no such field did not come from a call that worked, and calling that
    # flat would stop the engine guarding a position that is still open.
    with pytest.raises(SessionRefused):
        read_positions({"info": {}, "timestamp": None})
    assert read_positions({"positions": []}) == {}


def test_a_refused_balance_opens_one_new_session_and_retries(monkeypatch):
    _sdk_that_returns(monkeypatch, cookie="c")
    instance = _broker_without_a_client()
    instance.connect()
    instance._session_opened_at -= instance.relogin_cooldown_seconds  # session is old enough

    answers = [REFUSED_BALANCE, {"total_equity": "25000"}]
    logins = []

    class Flaky:
        _cookie = "c"

        def __init__(self, *_a, **_k):
            logins.append(1)
            self.markets = {}

        def fetch_balance(self, type="sub-account"):  # noqa: A002
            return answers.pop(0)

    instance.client = Flaky()
    monkeypatch.setattr("pysdk.grvt_ccxt.GrvtCcxt", Flaky)
    logins.clear()  # the line above built one by hand; count only re-logins

    assert instance.fetch_equity() == D(25000)
    assert logins == [1], "exactly one fresh session, not one per call"


def test_a_second_refusal_is_handed_to_the_engine_not_retried_again(monkeypatch):
    _sdk_that_returns(monkeypatch, cookie="c")
    instance = _broker_without_a_client()
    instance.connect()
    instance._session_opened_at -= instance.relogin_cooldown_seconds

    class AlwaysRefused:
        _cookie = "c"

        def __init__(self, *_a, **_k):
            self.markets = {}

        def fetch_balance(self, type="sub-account"):  # noqa: A002
            return REFUSED_BALANCE

    instance.client = AlwaysRefused()
    monkeypatch.setattr("pysdk.grvt_ccxt.GrvtCcxt", AlwaysRefused)

    with pytest.raises(BrokerError) as exc:
        instance.fetch_equity()
    # Not SessionRefused any more: the counter in the engine decides from here,
    # so one bad minute at the venue cannot be mistaken for bad credentials.
    assert not isinstance(exc.value, SessionRefused)
    assert "straight after a fresh login" in str(exc.value)


def test_a_fresh_session_is_not_thrown_away_on_the_first_refusal(monkeypatch):
    # The floor that keeps a refused call from turning into a login loop,
    # which is what gets a key throttled.
    _sdk_that_returns(monkeypatch, cookie="c")
    instance = _broker_without_a_client()
    instance.connect()  # opened just now, so under the cooldown

    instance.client = type("C", (), {"fetch_balance": lambda self, type=None: REFUSED_BALANCE})()
    with pytest.raises(SessionRefused):
        instance.fetch_equity()


def test_an_injected_client_is_never_replaced():
    # The tests inject a stub, and so does the board. Replacing somebody
    # else's client would be this broker reaching outside what it owns.
    instance = broker(fetch_balance=REFUSED_BALANCE)
    assert instance._may_relogin() is False
    with pytest.raises(SessionRefused):
        instance.fetch_equity()


# --- a refused login says why, and a working key gets a few minutes ------

#: GRVT's answer to a key used from an address it does not allow, measured
#: from the VPS on 18 December 2026 with ``curl -6``.
NOT_WHITELISTED = '{"status":"failure","error":"IP is not whitelisted"}'


def test_a_refused_login_is_described_with_the_exchanges_own_words():
    line = describe_login_reply(403, {"CF-Ray": "a6bd-SIN"}, NOT_WHITELISTED)
    assert "HTTP 403" in line
    assert "IP is not whitelisted" in line
    assert "cf-ray a6bd-SIN" in line


def test_a_login_reply_never_carries_the_key_or_a_successful_body():
    echoed = describe_login_reply(403, {}, '{"error":"bad key sekrit-123"}', "sekrit-123")
    assert "sekrit-123" not in echoed
    # A successful body names the account, and the board shows this text.
    accepted = describe_login_reply(200, {}, '{"funding_account_address":"0xabc"}', "k")
    assert "0xabc" not in accepted
    assert "accepted" in accepted


def test_a_long_refusal_is_cut_short():
    line = describe_login_reply(403, {}, "<html>" + "x" * 5000 + "</html>")
    assert len(line) < 300


def _sdk_whose_logins_go(monkeypatch, cookies, balances=()):
    """A fake SDK whose successive logins get these cookies (None = refused).

    Every session it opens answers the balance call from *balances*, in
    order, whichever session asks.
    """
    _sdk_that_returns(monkeypatch, None)
    logins = []
    answers = list(balances)

    class Client:
        def __init__(self, *_a, **_k):
            logins.append(1)
            self._cookie = cookies.pop(0)
            self.markets = {}

        def fetch_balance(self, type="sub-account"):  # noqa: A002
            return answers.pop(0)

    monkeypatch.setattr("pysdk.grvt_ccxt.GrvtCcxt", Client)
    return logins


def _broker_that_sleeps_into(naps):
    instance = _broker_without_a_client()
    instance._sleep = naps.append
    # Never the network, whatever is installed: this is what GRVT said.
    instance._login_reply = lambda: (403, {"cf-ray": "r1"}, NOT_WHITELISTED)
    return instance


def test_a_refused_login_at_start_up_says_what_the_exchange_answered(monkeypatch):
    _sdk_whose_logins_go(monkeypatch, [None])
    naps = []
    instance = _broker_that_sleeps_into(naps)
    with pytest.raises(BrokerAuthError) as caught:
        instance.connect()
    assert "IP is not whitelisted" in str(caught.value)
    assert naps == [], "starting up must answer at once: there a refusal is usually a wrong key"


def test_a_session_refused_mid_run_waits_and_logs_in_again(monkeypatch):
    # 7 December 2026: one refused re-login halted the bot with a position
    # open, and the same key was accepted from the same machine minutes later.
    logins = _sdk_whose_logins_go(
        monkeypatch,
        ["c", None, None, "c"],
        balances=[REFUSED_BALANCE, {"total_equity": "25000"}],
    )
    naps = []
    instance = _broker_that_sleeps_into(naps)
    instance.connect()
    instance._session_opened_at -= instance.relogin_cooldown_seconds

    assert instance.fetch_equity() == D(25000)
    assert len(logins) == 4, "the start-up login, two refused, one accepted"
    assert naps == list(instance.relogin_waits[:2])


def test_a_key_refused_for_every_wait_still_halts_and_says_so(monkeypatch):
    tries = len(GrvtBroker.relogin_waits) + 1
    logins = _sdk_whose_logins_go(monkeypatch, ["c"] + [None] * tries, [REFUSED_BALANCE])
    naps = []
    instance = _broker_that_sleeps_into(naps)
    instance.connect()
    instance._session_opened_at -= instance.relogin_cooldown_seconds

    with pytest.raises(BrokerAuthError) as caught:
        instance.fetch_equity()
    assert f"{tries} logins" in str(caught.value)
    assert "IP is not whitelisted" in str(caught.value)
    assert naps == list(instance.relogin_waits)
    assert len(logins) == 1 + tries, "no login beyond the schedule"
    assert instance.client is None


def test_failing_to_learn_why_never_changes_what_happens(monkeypatch):
    _sdk_whose_logins_go(monkeypatch, [None])
    instance = _broker_without_a_client()

    def broken():
        raise ConnectionError("no route")

    instance._login_reply = broken
    with pytest.raises(BrokerAuthError) as caught:
        instance.connect()
    assert "reason not recorded" in str(caught.value)
