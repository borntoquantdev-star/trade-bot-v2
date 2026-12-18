"""The gate in front of a broker: what it stops, and what it must never stop.

Offline.  The gate is a stand-in with the real client's two methods, because
what is worth pinning here is the wrapper's decisions, not HTTP.
"""

import json
import os
import subprocess
import sys
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tradebot._vendor.tradeade_gate import (
    PROTOCOL,
    GateRefused,
    GateUnavailable,
    Permit,
    RiskGate,
)
from tradebot.brokers.base import BrokerError, OrderReceipt
from tradebot.brokers.gated import GatedBroker, gate_is_configured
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


def a_pid_that_has_exited() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def write_handshake(directory, pid: int, port: int = 1) -> object:
    path = directory / "gate.json"
    handshake = {"protocol": PROTOCOL, "host": "127.0.0.1", "port": port, "token": "t", "pid": pid}
    path.write_text(json.dumps(handshake), encoding="utf-8")
    return path


def test_a_handshake_left_behind_by_an_app_that_died_is_no_gate(tmp_path):
    assert gate_is_configured(write_handshake(tmp_path, a_pid_that_has_exited())) is False
    assert gate_is_configured(write_handshake(tmp_path, os.getpid())) is True


def test_a_bot_the_app_started_asks_even_when_no_app_is_left(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADEADE_BOT_ID", "grvt-demo")

    assert gate_is_configured(tmp_path / "gate.json") is True


@pytest.fixture
def a_gate_that_answers(tmp_path):
    """A loopback gate that answers every request with one fixed body."""
    answers: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the name http.server calls
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answers[0])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = write_handshake(tmp_path, os.getpid(), port=server.server_address[1])

    def gate(body: bytes) -> RiskGate:
        answers[:] = [body]
        return RiskGate(bot_id="test-bot", gate_file=path, timeout=2.0)

    yield gate
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "body",
    [b'{"allow": true}', b"<html>not the gate</html>", b"[]"],
    ids=["allow with no token", "not JSON", "not an object"],
)
def test_an_answer_nobody_can_read_refuses_entries_and_never_blocks_a_close(
    a_gate_that_answers, body
):
    inner = FakeBroker()
    broker = GatedBroker(inner, a_gate_that_answers(body))

    with pytest.raises(BrokerError):
        broker.place_order(an_order())
    broker.close_position(SYMBOL)

    assert inner.placed == []
    assert inner.closed == [SYMBOL]


class LedgerBroker(FakeBroker):
    """A venue whose equity carries open profit, but which keeps a ledger."""

    equity_includes_unrealized = True

    def __init__(self):
        super().__init__()
        self.realized = D("0")
        self.ledger_down = False

    def fetch_realized_pnl(self) -> Decimal:
        if self.ledger_down:
            raise BrokerError("info endpoint timed out")
        return self.realized


def test_a_broker_with_a_ledger_is_seen_by_the_daily_loss_and_a_missed_read_is_not_lost():
    inner = LedgerBroker()
    gate = FakeGate()
    broker = GatedBroker(inner, gate)
    broker.connect()

    inner.realized = D("-10")
    inner.ledger_down = True
    broker.place_order(an_order())
    inner.ledger_down = False
    inner.realized = D("-15")
    broker.place_order(an_order())

    assert [permit.realized_pnl for permit in gate.settled] == [0.0, -15.0]
    assert len(inner.placed) == 2
