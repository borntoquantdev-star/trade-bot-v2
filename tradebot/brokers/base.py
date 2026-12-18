"""The broker boundary.

A broker is the **only** part of this package allowed to touch the network.
Strategies and the risk gate deal in :mod:`tradebot.types` values; brokers
translate those to and from whatever an exchange happens to speak.

Two implementations ship with the bot:

* :class:`~tradebot.brokers.paper.PaperBroker` - offline, deterministic, needs
  no credentials.  Powers ``--dry-run`` and the test suite.
* :class:`~tradebot.brokers.hyperliquid.HyperliquidBroker` - the real exchange.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from ..types import Candle, InstrumentSpec, Position, SizedOrder


class BrokerError(RuntimeError):
    """The exchange refused, or answered in a way we refuse to guess about."""


class BrokerAuthError(BrokerError):
    """The exchange would not accept our credentials.

    Kept apart from ``BrokerError`` because the two deserve opposite
    treatment.  A failed read is worth retrying: the next tick may well
    succeed.  A refused login is not, and retrying it is actively harmful -
    repeated logins are what get an account rate-limited, after which the
    same key is refused even from a machine that worked a minute earlier.
    So the engine halts on this one instead of counting it towards
    ``max_consecutive_errors``.  A broker reopening a session that was
    working may try a few spaced-out logins before raising it (see
    ``GrvtBroker.relogin_waits``); by the time it reaches the engine, waiting
    has already been tried.
    """


@dataclass(frozen=True)
class OrderReceipt:
    """Proof that an order reached (or did not reach) the exchange.

    ``broker_order_id`` is never invented.  If the exchange did not give us an
    id, placing the order is treated as a failure rather than logged as a
    success with ``id=None`` - the bot must not believe it is in a position it
    cannot point to.
    """

    broker_order_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    limit_price: Decimal
    simulated: bool = False
    raw: Mapping[str, Any] = field(default_factory=dict)
    #: The id the exchange itself files this order under, when that is not
    #: ``client_order_id`` (GRVT only carries a uint32).  It is what lets
    #: someone find this order again in the exchange's own order history.
    venue_client_order_id: str = ""


@runtime_checkable
class Broker(Protocol):
    #: Does :meth:`fetch_equity` already include the profit and loss of open
    #: positions?  Most exchanges answer yes, so that is the default: adding
    #: it again would count it twice.  A broker whose balance only moves when
    #: a position closes says no, and the engine marks the account to market
    #: itself - without which every risk gate is blind to a position that is
    #: bleeding right now.  Measured on GRVT testnet, 3 December 2026: equity
    #: read 10025.991964 with a position 250 USDT down, and 10025.991964 with
    #: the same position 30 USDT up.
    equity_includes_unrealized: bool = True

    """What the engine needs from an exchange."""

    name: str
    #: Bars this venue returns in one history call.
    max_candles_per_request: int

    def connect(self) -> None:
        """Open the session.  Called once before the loop starts."""

    def fetch_mark_price(self, symbol: str) -> Decimal:
        """Current price.  Must raise :class:`BrokerError` rather than return 0."""

    def fetch_instrument(self, symbol: str) -> InstrumentSpec:
        """Tick size, lot step and minimum order value for *symbol*."""

    def fetch_equity(self) -> Decimal:
        """Account equity in quote currency."""

    def fetch_positions(self, symbol: str | None = None) -> dict[str, Position]:
        """Open positions, keyed by symbol."""

    def fetch_candles(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        """The most recent *limit* closed bars, oldest first.

        The engine calls this once at start-up to fill the strategy's price
        window, so an indicator needing 50 points does not have to wait 50
        iterations.  A broker with no candle feed may return an empty list.
        """

    def fetch_candles_range(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Candle]:
        """One page of closed bars with open times in [start, end), oldest first.

        This is the downloader's primitive, not the engine's.  A venue decides
        how many bars a page holds, so an implementation returns what the venue
        gave rather than everything that was asked for, and
        :func:`tradebot.data.fetch.download` walks forward until the span is
        covered.  Advertise the page size as ``max_candles_per_request`` so the
        walker can tell a short page from the end of history.
        """

    def place_order(self, order: SizedOrder) -> OrderReceipt:
        """Send an approved order.  Raise :class:`BrokerError` on failure."""

    def close_position(self, symbol: str) -> OrderReceipt | None:
        """Flatten *symbol*, if anything is open."""


def require_positive(value: Decimal, what: str) -> Decimal:
    """Guard against the exchange handing back zero or nonsense prices."""
    if value <= 0:
        raise BrokerError(f"{what} came back as {value}, which cannot be traded on")
    return value
