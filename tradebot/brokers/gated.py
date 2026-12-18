"""The trading app's risk gate, in front of this bot's broker.

A bot the app started must not be able to send an order the app never saw.
That is what makes the app's stop button a stop button: it can refuse the
next order of every bot at once, including this one, and it can say
afterwards exactly which orders existed.

Only the two calls that put an order on a venue are wrapped.  Everything that
reads - prices, equity, positions, candles - passes straight through, so a
bot the gate has stopped can still watch the market and explain itself.

The wrapper is opt-in and absent by default: with no app running there is no
live handshake file, :func:`gate_is_configured` is false, and this module is
never reached.  A bot run from a terminal behaves exactly as it did before.
"""

from __future__ import annotations

import logging
import os
from decimal import Decimal
from typing import Any, cast

from .._vendor.tradeade_gate import (
    GateRefused,
    GateUnavailable,
    Mode,
    Permit,
    RiskGate,
    gate_is_running,
)
from .._vendor.tradeade_gate import Side as GateSide
from ..types import SizedOrder
from .base import BrokerError, OrderReceipt
from .public_price import REST_ROOTS


class GateRefusedOrder(BrokerError):
    """The gate refused the order.  Nothing was sent to the venue.

    A :class:`BrokerError` on purpose: the engine already knows how to record
    one, count it, and halt the run once they stop being occasional.  A gate
    that is refusing is refusing every order, so that count fills up fast and
    the bot stops on its own, with the gate's own reason in every line.
    """


def gate_is_configured(gate_file: Any = None) -> bool:
    """Is there an app to ask?

    A bot the app started always asks.  The app names it in TRADEADE_BOT_ID,
    and if the gate is gone by the time it trades, every order is refused
    rather than sent with nobody watching.

    Started from a terminal, it asks only when a running app has published a
    gate.  The app removes its handshake file when it stops, but a kill or a
    crash leaves one behind; a file whose app has died is no gate, and reading
    it as one would refuse every order of a run that never had one.
    """
    if os.environ.get("TRADEADE_BOT_ID", "").strip():
        return True
    return gate_is_running(gate_file)


def bot_id(config_path: str | None = None) -> str:
    """What this bot is called in the app's audit.

    The app names the bot when it starts one, which is what makes a line in
    the audit point at something a person can find again.  Started by hand,
    the config file's name is the next most useful thing.
    """
    named = os.environ.get("TRADEADE_BOT_ID", "").strip()
    if named:
        return named
    if config_path:
        return os.path.splitext(os.path.basename(config_path))[0]
    return "tradebot"


def venue_endpoint(exchange: str, env: str, inner: object) -> str | None:
    """The URL the gate is told an order would be sent to.

    Taken from the broker when it knows its own, otherwise from the table the
    public price feed already keeps, so there is no second list of venue URLs
    to drift.  The gate refuses an order whose endpoint is not a testnet it
    recognises, which is why a wrong answer here costs a refusal rather than
    an order somewhere unexpected.
    """
    known = getattr(inner, "base_url", None)
    if isinstance(known, str) and known:
        return known
    return REST_ROOTS.get((exchange.lower(), env.lower()))


class GatedBroker:
    """Wraps any broker so no order leaves without the app's permission."""

    def __init__(
        self,
        inner: Any,
        gate: RiskGate,
        *,
        mode: Mode = "paper",
        endpoint: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._inner = inner
        self._gate = gate
        self._mode = mode
        self._endpoint = endpoint
        self._log = logger or logging.getLogger("tradebot.gated")
        self._pnl_baseline: Decimal | None = None
        self._said_it_cannot_measure = False

    def __getattr__(self, name: str) -> Any:
        # Runs only for attributes the wrapper does not define, which during
        # __init__ includes _inner itself.  Ask the object, not ourselves, or
        # that lookup recurses until the stack ends.
        inner = object.__getattribute__(self, "_inner")
        return getattr(inner, name)

    def connect(self) -> None:
        self._inner.connect()
        if self._can_measure():
            self._pnl_baseline = self._cumulative_pnl()

    def place_order(self, order: SizedOrder) -> OrderReceipt:
        """Ask, send, report.  A refusal means nothing reached the venue."""
        permit = self._ask(
            symbol=order.symbol,
            # Side is a str enum here and a plain string on the wire.
            side=cast(GateSide, str(getattr(order.side, "value", order.side))),
            qty=float(order.qty),
            price=float(order.limit_price),
            reduce_only=False,
        )
        return self._send(permit, lambda: self._inner.place_order(order))

    def close_position(self, symbol: str) -> OrderReceipt | None:
        """Flatten, with the gate told but never obeyed.

        A close only sheds risk, so no rule of the fleet's stands in its way -
        and when the gate cannot be reached at all, the close still happens.
        The engine calls this where the loop is ending and nothing will be
        watching the position afterwards; an unreachable app is not a reason
        to leave one open, it is a reason to say so loudly.
        """
        permit = None
        try:
            permit = self._ask(symbol=symbol, side=None, qty=0.0, price=None, reduce_only=True)
        except Exception as problem:
            self._log.critical(
                "closing %s with no permit (%s). Closing only reduces risk, so this is "
                "not held back, but the app has no record of this order.",
                symbol,
                problem,
            )
        return self._send(permit, lambda: self._inner.close_position(symbol))

    # -- the gate ---------------------------------------------------------

    def _ask(
        self,
        *,
        symbol: str,
        side: GateSide | None,
        qty: float,
        price: float | None,
        reduce_only: bool,
    ) -> Permit:
        try:
            return self._gate.check(
                symbol=symbol,
                side=side or "buy",
                qty=qty,
                price=price,
                mode=self._mode,
                endpoint=self._endpoint,
                reduce_only=reduce_only,
            )
        except GateRefused as refusal:
            raise GateRefusedOrder(
                f"the app's risk gate refused this order: {refusal}"
            ) from refusal
        except GateUnavailable as outage:
            # Fail closed.  A kill switch that stops working when the app
            # closes is not a kill switch.
            raise GateRefusedOrder(f"the app's risk gate could not be asked: {outage}") from outage
        except Exception as surprise:
            # The engine handles BrokerError and nothing else; anything that
            # escapes as another type skips its accounting and its warnings.
            raise GateRefusedOrder(
                f"the app's risk gate gave an answer this bot does not understand: {surprise!r}"
            ) from surprise

    def _send(self, permit: Permit | None, send: Any) -> Any:
        try:
            receipt = send()
        except BaseException:
            if permit is not None:
                permit.status = "error"
                permit.realized_pnl = 0.0
                self._settle(permit)
            raise
        if permit is not None:
            permit.status = "sent" if receipt is not None else "nothing-open"
            permit.realized_pnl = self._realized_since_last_order()
            self._settle(permit)
        return receipt

    def _settle(self, permit: Permit) -> None:
        """Report the outcome.  A failure here must not lose the order.

        By the time this runs the venue already has the order, so raising
        would hand the engine an exception for something that worked and lose
        the receipt with it.  The fleet's daily loss goes stale instead, which
        is a number on a panel, and the line below says so.
        """
        try:
            self._gate.settle(permit)
        except Exception as problem:
            self._log.error(
                "the order went through but the app was not told how it went (%s). "
                "The fleet's daily loss is now missing this one.",
                problem,
            )

    # -- what this bot has lost -------------------------------------------

    def _can_measure(self) -> bool:
        """Does the broker have a running total whose movement is realized money?

        Three kinds do.  One keeps a realized total of its own, as an
        attribute or as a read of the venue's own ledger.  The other moves its
        equity only when a position closes - which is what
        ``equity_includes_unrealized = False`` means - so its equity is such a
        total under another name.  A broker whose equity already carries open
        profit, and has no ledger to read, cannot separate the two.
        """
        inner = self._inner
        if isinstance(getattr(inner, "realized_pnl", None), Decimal):
            return True
        if callable(getattr(inner, "fetch_realized_pnl", None)):
            return True
        return not getattr(inner, "equity_includes_unrealized", True)

    def _cumulative_pnl(self) -> Decimal | None:
        """The running total now, or None when this read failed."""
        realized = getattr(self._inner, "realized_pnl", None)
        if isinstance(realized, Decimal):
            return realized
        try:
            reader = getattr(self._inner, "fetch_realized_pnl", None)
            return reader() if callable(reader) else self._inner.fetch_equity()
        except Exception as problem:
            # This runs after the venue has the order, so it must not raise.
            # A read that failed is not a loss either: the baseline stays put
            # and the next order reports whatever moved in between.
            self._log.warning(
                "could not read what %s has realized (%s); the next order reports it",
                getattr(self._inner, "name", "this broker"),
                problem,
            )
            return None

    def _realized_since_last_order(self) -> float:
        if not self._can_measure():
            if not self._said_it_cannot_measure:
                self._said_it_cannot_measure = True
                self._log.warning(
                    "%s cannot say what it realized without counting open positions, so "
                    "this bot reports no profit or loss to the app. The fleet's daily "
                    "loss limit cannot see this bot; the venue's own limits still can.",
                    getattr(self._inner, "name", "this broker"),
                )
            return 0.0
        current = self._cumulative_pnl()
        if current is None:
            return 0.0
        if self._pnl_baseline is None:
            self._pnl_baseline = current
            return 0.0
        moved = current - self._pnl_baseline
        self._pnl_baseline = current
        # Decimal to float at the wire, where JSON is all there is.
        return float(moved)
