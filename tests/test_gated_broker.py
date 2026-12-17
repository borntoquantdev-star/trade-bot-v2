"""The gate in front of a broker: what it stops, and what it must never stop.

Offline.  The gate is a stand-in with the real client's two methods, because
what is worth pinning here is the wrapper's decisions, not HTTP.
"""

from decimal import Decimal

import pytest

from tradebot._vendor.tradeade_gate import GateRefused, GateUnavailable, Permit
from tradebot.brokers.base import BrokerError, OrderReceipt
from tradebot.brokers.gated import GatedBroker
from tradebot.money import D
from tradebot.types import Side, SizedOrder

SYMBOL = "BTC_USDT_Perp"


class FakeGate:
    """Answers like the real client, and remembers what it was asked."""

    def __init__(self, refuse=None, unavailable=False):
        self.bot_id = "test-bot"
        self.refuse = refuse
        self.unavailable = unavailable
        self.asked: list[dict] = []
        self.settled: list[Permit] = []

    def check(self, **asked) -> Permit:
        self.asked.append(asked)
        if self.unavailable:
            raise GateUnavailable("no app")
        if self.refuse:
            raise GateRefused(self.refuse)
        return Permit(token="permit_1", mode="paper", expires_in_ms=30_000)

    def settle(self, permit: Permit) -> float:
        self.settled.append(permit)
        return 0.0


class FakeBroker:
    """A broker that records orders and can be told what it has realized."""

    name = "fake"
    max_candles_per_request = 100
    equity_includes_unrealized = False

    def __init__(self):
        self.placed: list[SizedOrder] = []
        self.closed: list[str] = []
        self.equity = D("1000")

    def connect(self) -> None:
        pass

    def fetch_equity(self) -> Decimal:
        return self.equity

    def place_order(self, order: SizedOrder) -> OrderReceipt:
        self.placed.append(order)
        return OrderReceipt(
            broker_order_id="1",
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            side=order.side.value,
            qty=order.qty,
            limit_price=order.limit_price,
        )

    def close_position(self, symbol: str) -> OrderReceipt | None:
        self.closed.append(symbol)
        return None


def an_order() -> SizedOrder:
    return SizedOrder(
        client_order_id="c1",
        symbol=SYMBOL,
        side=Side.BUY,
        qty=D("0.01"),
        limit_price=D("100"),
        stop_price=D("99"),
        take_profit=None,
        risk_amount=D("1"),
        reason="test",
    )


@pytest.mark.parametrize(
    "gate",
    [FakeGate(refuse="kill-switch"), FakeGate(unavailable=True)],
    ids=["refused", "no app"],
)
def test_an_order_the_gate_did_not_allow_never_reaches_the_broker(gate):
    inner = FakeBroker()
    broker = GatedBroker(inner, gate)

    with pytest.raises(BrokerError):
        broker.place_order(an_order())

    assert inner.placed == []


def test_closing_happens_even_when_the_gate_will_not_have_it():
    inner = FakeBroker()
    broker = GatedBroker(inner, FakeGate(refuse="kill-switch"))

    broker.close_position(SYMBOL)

    assert inner.closed == [SYMBOL]
    assert broker._gate.asked[0]["reduce_only"] is True


def test_what_it_reports_is_what_moved_since_the_last_order():
    inner = FakeBroker()
    gate = FakeGate()
    broker = GatedBroker(inner, gate)
    broker.connect()

    inner.equity = D("990")
    broker.place_order(an_order())
    inner.equity = D("985")
    broker.place_order(an_order())

    assert [permit.realized_pnl for permit in gate.settled] == [-10.0, -5.0]


def test_reads_pass_through_untouched():
    inner = FakeBroker()
    broker = GatedBroker(inner, FakeGate())

    assert broker.fetch_equity() == D("1000")
    assert broker.name == "fake"
