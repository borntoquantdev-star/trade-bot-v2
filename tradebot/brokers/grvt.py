"""The GRVT broker.

Shaped like :mod:`tradebot.brokers.hyperliquid`: the SDK is imported lazily
inside :meth:`GrvtBroker.connect`, and every reply is parsed by a pure
``read_*`` function that returns a value or raises - never a guess.

Three things differ from Hyperliquid and are handled here, not in the gate:

* **Client order ids are integers.** The SDK does ``int(params["client_order_id"])``
  and defaults to a random uint32, so the canonical hex id from
  :func:`tradebot.risk.client_order_id` is folded down to a uint32 here.
* **Symbols are pairs** - ``BTC_USDT_Perp``, not ``BTC``.
* **There is a published minimum order size** (``min_size``, in the base
  asset) as well as a minimum value, so :class:`InstrumentSpec` carries
  ``min_qty`` and the gate refuses below it.

Install the SDK with ``pip install -e ".[grvt]"``.
Reference: https://api-docs.grvt.io/ and https://github.com/gravity-technologies/grvt-pysdk
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from ..intervals import INTERVAL_MS
from ..intervals import INTERVALS as SHARED_INTERVALS
from ..money import ZERO, D
from ..types import Candle, InstrumentSpec, Position, Side, SizedOrder
from .base import BrokerAuthError, BrokerError, OrderReceipt, require_positive

#: Default minimum order value when the venue does not publish one.
DEFAULT_MIN_NOTIONAL = D(500)

#: A perpetual price can never reach this. The raw GRVT API returns prices
#: scaled by 1e9, so a value this large means a raw client was injected where
#: a ccxt-style one was expected - better to say so than to size an order from
#: a number a billion times too big.
IMPLAUSIBLE_PRICE = D(10) ** 12

INTERVALS = SHARED_INTERVALS

_INTERVAL_MS = INTERVAL_MS

_PRICE_KEYS = ("mark_price", "markPrice", "last", "last_price", "lastPrice", "index_price")


# --- pure reply readers (unit tested, no network) ---------------------------


def _unwrap(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """GRVT often nests the useful part under ``result``."""
    inner = payload.get("result")
    return inner if isinstance(inner, Mapping) else payload


def raise_for_error(payload: Mapping[str, Any], what: str) -> None:
    """Raise :class:`BrokerError` if *payload* describes a failure.

    Any one of these is enough to count as a failure. The bot this grew out of
    required three conditions at once, so several shapes of error slipped
    through as success.
    """
    if not isinstance(payload, Mapping):
        raise BrokerError(f"{what}: expected a mapping, got {type(payload).__name__}")
    code = payload.get("code")
    if code not in (None, 0, "0", 200):
        raise BrokerError(f"{what} failed with code {code}: {payload.get('message') or payload}")
    for key in ("error", "errors"):
        if payload.get(key):
            raise BrokerError(f"{what} failed: {payload[key]}")
    status = payload.get("status")
    if isinstance(status, int) and status >= 400:
        raise BrokerError(f"{what} failed with HTTP {status}: {payload.get('message') or payload}")


def _check_scale(price: Decimal, symbol: str, key: str) -> Decimal:
    if price >= IMPLAUSIBLE_PRICE:
        raise BrokerError(
            f"{key} for {symbol} came back as {price}, which is far too large to be a "
            "price. The raw GRVT API scales prices by 1e9 - use the ccxt-style client "
            "(GrvtCcxt), or divide before handing the value over."
        )
    return price


def read_price(payload: Mapping[str, Any], symbol: str) -> Decimal:
    """Pull a tradable price out of a ticker reply."""
    raise_for_error(payload, f"ticker for {symbol}")
    body = _unwrap(payload)
    for key in _PRICE_KEYS:
        value = body.get(key)
        if value not in (None, "", 0, "0"):
            return _check_scale(require_positive(D(value), f"{key} for {symbol}"), symbol, key)
    raise BrokerError(f"ticker for {symbol} carried no usable price; keys were {sorted(body)}")


def read_instrument(
    payload: Mapping[str, Any],
    symbol: str,
    fallback: InstrumentSpec,
) -> InstrumentSpec:
    """Build an :class:`InstrumentSpec` from a ``fetch_market`` reply.

    **The size step is ``min_size``, not ``10 ** -base_decimals``.**  GRVT
    publishes both, and they disagree: BTC_USDT_Perp reports
    ``base_decimals: 9`` and ``min_size: "0.001"``, and an order sized to
    nine decimals is refused with ``2065 Order size too granular``.  Measured
    against GRVT testnet on 13 Nov 2026, with a real rejected order.
    ``base_decimals`` describes how the number is *encoded*; ``min_size`` is
    what the matching engine will take.

    ``min_notional`` is published too, and is read: the configured fallback
    is only used when the venue says nothing.
    """
    try:
        raise_for_error(payload, f"instrument {symbol}")
    except BrokerError:
        return fallback
    body = _unwrap(payload)

    tick = body.get("tick_size") or body.get("tickSize")
    min_size = body.get("min_size") or body.get("minSize")
    min_notional = body.get("min_notional") or body.get("minNotional")

    try:
        return InstrumentSpec.build(
            symbol,
            tick_size=tick if tick else fallback.tick_size,
            # The step the engine accepts, which is the minimum size itself.
            lot_step=min_size if min_size else fallback.lot_step,
            min_notional=min_notional if min_notional else fallback.min_notional,
            max_leverage=body.get("max_leverage") or fallback.max_leverage,
            # GRVT prices follow a plain tick; no significant-figure rule.
            price_sig_figs=0,
            min_qty=min_size if min_size else fallback.min_qty,
        )
    except ValueError:
        return fallback


#: How much of a refused login's reply goes into the log and the halt reason.
LOGIN_REPLY_LIMIT = 200


def describe_login_reply(
    status: int, headers: Mapping[str, str], body: str, secret: str = ""
) -> str:
    """What the login endpoint answered, as one line that is safe to log.

    Written after the halt of 7 December 2026.  The SDK logged
    ``<Response [403]>`` and nothing more, and a key that was refused at
    16:53 UTC was accepted from the same machine at 16:59 - so afterwards
    nobody could say whether GRVT had answered "IP is not whitelisted",
    Cloudflare had blocked the address, or something else.  The reply
    itself settles that, and costs nothing to keep.

    Only a failure's body is quoted.  A successful login's body names the
    account, and the board shows this text to everyone who can open it.
    The key is masked in case a reply ever echoes it back.
    """
    parts = [f"HTTP {status}"]
    if status >= 400:
        text = " ".join(body.split())
        if secret:
            text = text.replace(secret, "***")
        text = text[:LOGIN_REPLY_LIMIT]
        parts.append(f"body {text}" if text else "empty body")
    else:
        parts.append("a second login a moment later was accepted")
    ray = next((str(v) for k, v in headers.items() if k.lower() == "cf-ray"), "")
    if ray:
        parts.append(f"cf-ray {ray}")
    return ", ".join(parts)


class SessionRefused(BrokerError):
    """The reply is the shape a refused authenticated call comes back as.

    The ccxt-compatible client does not raise when an authenticated POST
    fails: it logs and hands back the envelope it would have filled in, with
    nothing in it.  Reported as "no equity" that reads like the venue changed
    its format, which sends you to the parsing code - the wrong place.  This
    says what actually happened, so a retry (or a fresh login) is on the table
    instead of a rewrite.
    """


def _is_empty_envelope(body: Mapping[str, Any]) -> bool:
    """True when this is a ccxt envelope with no numbers in it."""
    if not any(key in body for key in ("total", "free", "used")):
        return False
    for key in ("total", "free", "used"):
        section = body.get(key)
        if isinstance(section, Mapping) and any(v not in (None, "") for v in section.values()):
            return False
    return True


def read_equity(payload: Mapping[str, Any], quote: str = "USDT") -> Decimal:
    """Pull account equity out of a balance reply."""
    raise_for_error(payload, "balance")
    body = _unwrap(payload)
    for key in ("total_equity", "totalEquity", "equity", "total_value"):
        if body.get(key) not in (None, ""):
            return D(body[key])
    total = body.get("total")
    if isinstance(total, Mapping):
        for ccy in (quote, "USD", "USDC"):
            if total.get(ccy) not in (None, ""):
                return D(total[ccy])
    if _is_empty_envelope(body):
        raise SessionRefused(
            "the balance call came back as an empty ccxt envelope (keys were "
            f"{sorted(body)}): the authenticated request was refused, so there is "
            "nothing to read. This is not a change of reply format."
        )
    raise BrokerError(f"balance reply carried no equity; keys were {sorted(body)}")


def read_positions(payload: Any) -> dict[str, Position]:
    """Normalise a positions reply.

    ``size`` is signed: negative means short. Zero-size rows are dropped,
    because treating a closed instrument as open would make the risk gate
    refuse every new trade on it forever.
    """
    if isinstance(payload, Mapping):
        raise_for_error(payload, "positions")
        body = _unwrap(payload)
        rows = body.get("positions") if isinstance(body, Mapping) else None
        if rows is None:
            # A flat account still answers with "positions": [].  A reply with
            # no such field at all did not come from a call that worked, and
            # returning {} here would tell the engine it holds nothing - the
            # most expensive lie this file could tell, because the engine would
            # then stop guarding a position that is still open.
            raise SessionRefused(
                "the positions call came back with no positions field at all "
                f"(keys were {sorted(body) if isinstance(body, Mapping) else type(body)}): "
                "the authenticated request was refused. Refusing to report this as "
                "a flat account."
            )
    else:
        rows = payload or []

    out: dict[str, Position] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        symbol = row.get("instrument") or row.get("symbol")
        if not symbol:
            continue
        raw_size = row.get("size", row.get("contracts", row.get("amount", 0)))
        size = D(raw_size or 0)
        if size == ZERO:
            continue
        side_field = row.get("side")
        side = Side.parse(side_field) if side_field else (Side.BUY if size > ZERO else Side.SELL)
        entry = row.get("entry_price", row.get("entryPrice", row.get("avg_entry_price", 0)))
        out[str(symbol)] = Position(
            symbol=str(symbol),
            side=side,
            qty=abs(size),
            entry_price=D(entry or 0),
        )
    return out


def read_candles(payload: Any, symbol: str, interval: str) -> list[Candle]:
    """Normalise an OHLCV reply, oldest first.

    Accepts both the ccxt list-of-lists shape
    ``[[ts, open, high, low, close, volume], ...]`` and a list of mappings.
    """
    if payload is None:
        return []
    rows = payload
    if isinstance(payload, Mapping):
        raise_for_error(payload, f"candles for {symbol}")
        body = _unwrap(payload)
        rows = body.get("result") or body.get("candles") or body.get("klines") or []
    if not isinstance(rows, Sequence):
        raise BrokerError(f"candle reply for {symbol} was not a list")

    out: list[Candle] = []
    for row in rows:
        try:
            if isinstance(row, Mapping):
                stamp = row.get("open_time", row.get("t", row.get("time")))
                values = (
                    row.get("open", row.get("o")),
                    row.get("high", row.get("h")),
                    row.get("low", row.get("l")),
                    row.get("close", row.get("c")),
                )
                volume = row.get("volume", row.get("v")) or 0
            elif isinstance(row, Sequence) and len(row) >= 5:
                stamp, *rest = row
                values = tuple(rest[:4])
                volume = rest[4] if len(rest) > 4 else 0
            else:
                continue
            ms = int(stamp)
            if ms > 10**14:  # nanoseconds, as GRVT reports elsewhere
                ms //= 1_000_000
            out.append(
                Candle(
                    symbol=symbol,
                    interval=interval,
                    open_time=datetime.fromtimestamp(ms / 1000, tz=timezone.utc),
                    open=D(values[0]),
                    high=D(values[1]),
                    low=D(values[2]),
                    close=D(values[3]),
                    volume=D(volume or 0),
                )
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise BrokerError(f"unreadable candle for {symbol}: {row!r} ({exc})") from exc
    out.sort(key=lambda candle: candle.open_time)
    return out


def read_order_id(payload: Mapping[str, Any]) -> str:
    """Pull the exchange order id out of a create-order reply, or raise.

    A reply with no id is an error rather than a success with ``id=None``: the
    bot must not believe it holds a position it cannot name.
    """
    raise_for_error(payload, "order placement")
    body = _unwrap(payload)
    for key in ("order_id", "orderId", "id", "client_order_id"):
        value = body.get(key)
        if value:
            return str(value)
    metadata = body.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("client_order_id"):
        return str(metadata["client_order_id"])
    raise BrokerError(
        f"order reply carried no order id; keys were {sorted(body)}. The order may or "
        "may not have reached the book - reconcile before retrying."
    )


def numeric_client_order_id(client_order_id: str) -> int:
    """Fold our canonical hex id down to the uint32 GRVT expects.

    The SDK does ``int(params["client_order_id"])`` and generates a random
    uint32 when none is given, so the full 128-bit id cannot travel. The first
    eight hex characters are still deterministic for a given signal, which is
    what idempotency needs.

    >>> numeric_client_order_id("89c7ffc74d14687c635c3ab535fbec15")
    2311191495
    """
    digits = client_order_id[2:] if client_order_id.startswith("0x") else client_order_id
    try:
        return int(digits[:8], 16)
    except ValueError as exc:
        raise BrokerError(f"client order id {client_order_id!r} is not hexadecimal") from exc


def read_venue_client_id(payload: Any, fallback: str = "") -> str:
    """The client order id GRVT filed the order under, as text.

    The create-order reply echoes the order back, ``metadata`` and all; for an
    exit the SDK picks the id itself, so the reply is the only place it shows.
    Recording only - a reply without it is not an error.
    """
    if isinstance(payload, Mapping):
        metadata = _unwrap(payload).get("metadata")
        if isinstance(metadata, Mapping) and metadata.get("client_order_id"):
            return str(metadata["client_order_id"])
    return fallback


# --- the broker -------------------------------------------------------------


class GrvtBroker:
    """Talks to GRVT through ``grvt-pysdk``'s ccxt-compatible client.

    A ``client`` can be injected instead, which is how the tests exercise this
    class with no network and no SDK.
    """

    name = "grvt"
    #: Bars GRVT returns per OHLCV call.  Asking for more is not an
    #: error, it is just quietly truncated, which is worse.
    max_candles_per_request = 1000

    def __init__(
        self,
        settings: Any,
        logger: logging.Logger | None = None,
        client: Any = None,
        fallback_instrument: InstrumentSpec | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self.settings = settings
        self.log = logger or logging.getLogger(__name__)
        self.client = client
        self._injected = client is not None
        self._sleep = sleeper or time.sleep
        self._session_opened_at = 0.0
        #: The exchange's own answer to the last refused login, for the log.
        self.last_login_refusal = ""
        self._fallback = fallback_instrument
        self._instruments: dict[str, InstrumentSpec] = {}

    # --- lifecycle -------------------------------------------------------

    def sdk_log(self) -> logging.Logger:
        """The logger handed to the exchange SDK.

        A child of ours, kept at WARNING: the SDK narrates every request and
        every reply at INFO, including the whole order payload, which buries
        the four lines a person actually watches for - the signal, the
        approval, the fill and the exit.  Raise it with
        ``logging.getLogger("tradebot.grvt_sdk").setLevel(logging.INFO)``
        when a connection needs debugging.
        """
        sdk = self.log.getChild("grvt_sdk")
        sdk.setLevel(logging.WARNING)
        return sdk

    def connect(self) -> None:
        if self.client is not None:
            self.log.info("grvt broker using an injected client (%s)", type(self.client).__name__)
            return
        try:
            from pysdk.grvt_ccxt import GrvtCcxt  # noqa: PLC0415  (lazy on purpose)
            from pysdk.grvt_ccxt_env import GrvtEnv
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise BrokerError(
                "the GRVT SDK is not installed. Live trading needs it:\n"
                '    pip install -e ".[grvt]"\n'
                "Paper trading and the test suite do not: use --dry-run."
            ) from exc

        try:
            self.client = GrvtCcxt(
                GrvtEnv(self.settings.env),
                self.sdk_log(),
                parameters={
                    "api_key": self.settings.api_key.reveal(),
                    "trading_account_id": self.settings.trading_account_id.reveal(),
                    "private_key": self.settings.private_key.reveal(),
                },
            )
        except Exception as exc:  # pragma: no cover - needs real credentials
            raise BrokerError(
                f"could not open a GRVT session on {self.settings.env}: {exc}"
            ) from exc
        # The SDK's constructor logs in, but a refused login leaves it with no
        # cookie and raises nothing: public endpoints keep working, so the
        # object looks healthy.  Saying "connected" here without checking is
        # how a bot ends up in its trading loop with no session, re-logging in
        # on every single call - the exact traffic that gets a key throttled.
        if getattr(self.client, "_cookie", None) is None:
            self.client = None
            self.last_login_refusal = self._why_login_was_refused()
            raise BrokerAuthError(
                f"GRVT issued no session cookie for this key on {self.settings.env} "
                f"({self.last_login_refusal}), so the login was refused. The bot stops "
                "here rather than logging in again in a loop, "
                "because repeated logins are what get an account rate-limited - and a "
                "throttled key is then refused even from a machine that worked minutes "
                "earlier. Check in this order: (1) run `tradebot --doctor --live --config "
                "<this same file>` on your own machine; if it reads your equity, the key "
                "itself is fine. (2) See whether the key restricts the IPs it may be used "
                "from, which would exclude a hosted bot. (3) If something has been logging "
                "in in a loop, wait several minutes of complete quiet before trying again."
            )
        self._session_opened_at = time.monotonic()
        self.log.info("connected to GRVT (%s)", self.settings.env)

    def _login_reply(self) -> tuple[int, Mapping[str, str], str]:
        """POST the key to the login endpoint once and hand back the raw reply."""
        import requests  # noqa: PLC0415  (the SDK's own dependency, lazy like it)
        from pysdk.grvt_ccxt_env import GrvtEnv, get_grvt_endpoint  # noqa: PLC0415

        reply = requests.post(
            get_grvt_endpoint(GrvtEnv(self.settings.env), "AUTH"),
            json={"api_key": self.settings.api_key.reveal()},
            timeout=5,
        )
        return reply.status_code, reply.headers, reply.text

    def _why_login_was_refused(self) -> str:
        """Ask the login endpoint once more, only to record what it says.

        One extra login per refusal, which is nothing beside the ten thousand
        GRVT allows; without it the log holds ``<Response [403]>`` and the
        cause has to be guessed.  This never raises: failing to learn the
        reason must not change what the bot does next.
        """
        try:
            status, headers, body = self._login_reply()
        except ImportError:
            return "reason not recorded: the SDK's login endpoint could not be found"
        except Exception as exc:  # noqa: BLE001 - any failure here is only a lost reason
            return f"reason not recorded: asking again failed with {type(exc).__name__}"
        return describe_login_reply(status, headers, body, self.settings.api_key.reveal())

    #: Waits, in seconds, between logins when a session that was working has
    #: to be reopened and the exchange refuses it.  On 7 December 2026 a
    #: re-login was refused with 403 and the bot halted holding a position;
    #: the same key from the same machine was accepted six minutes later.  A
    #: key that worked an hour ago is far more likely to be meeting a bad
    #: minute at the exchange than to have gone bad, so a run gives it about
    #: seven minutes before halting.  Four logins in that time is nowhere
    #: near a rate limit.  Starting up does not wait: there a refusal is
    #: usually a wrong key, and the person is watching for the answer.
    relogin_waits: tuple[float, ...] = (30.0, 120.0, 300.0)

    def _reopen_session(self) -> None:
        """Open a new session in place of a refused one, waiting between tries.

        Blocks the loop while it waits, which costs nothing: with no session
        there is no tick that could run.  A host that stops the container in
        the meantime ends it mid-wait, which is no worse than halting.
        """
        tries = len(self.relogin_waits) + 1
        for attempt in range(1, tries + 1):
            self.client = None
            try:
                self.connect()
            except BrokerAuthError as exc:
                if attempt == tries:
                    minutes = sum(self.relogin_waits) / 60
                    raise BrokerAuthError(
                        f"{tries} logins over {minutes:.1f} minutes were all refused, so "
                        f"this is not one bad minute at the exchange. The last: {exc}"
                    ) from exc
                wait = self.relogin_waits[attempt - 1]
                self.log.warning(
                    "login %s of %s refused (%s); trying again in %.0fs",
                    attempt,
                    tries,
                    self.last_login_refusal,
                    wait,
                )
                self._sleep(wait)
            else:
                if attempt > 1:
                    self.log.warning("GRVT accepted login %s of %s", attempt, tries)
                return

    def _require_client(self) -> Any:
        if self.client is None:
            raise BrokerError("broker is not connected; call connect() first")
        return self.client

    #: How long a session must have been in use before this broker will throw
    #: it away and open another.  The comment in :meth:`connect` is the reason
    #: there is a floor at all: logging in on every refused call is what gets a
    #: key throttled, and a throttled key is refused from everywhere.  One new
    #: session every few minutes is recovery; one per call is a self-inflicted
    #: outage.
    relogin_cooldown_seconds = 180.0

    def _may_relogin(self) -> bool:
        if self._injected:
            return False  # somebody else owns this client; not ours to replace
        age = time.monotonic() - self._session_opened_at
        return age >= self.relogin_cooldown_seconds

    def _retry_after_relogin(self, what: str, call: Any) -> Any:
        """Run *call*, and if the session was refused, open one more and retry.

        Exactly one retry of the call; reopening the session may take a few
        spaced-out logins (:meth:`_reopen_session`), and if none is accepted
        that is a :class:`BrokerAuthError`.  A second refusal of the call
        itself is reported as an ordinary read
        failure so the engine's consecutive-error counter decides what to do,
        rather than this method deciding that a venue having a bad minute is
        the same thing as credentials being wrong.
        """
        try:
            return call()
        except SessionRefused as first:
            if not self._may_relogin():
                raise
            self.log.warning(
                "%s was refused (%s); opening one new GRVT session and retrying once",
                what,
                first,
            )
            self._reopen_session()
            try:
                return call()
            except SessionRefused as again:
                raise BrokerError(
                    f"{what} was refused again straight after a fresh login: {again}"
                ) from again

    # --- reads -----------------------------------------------------------

    def fetch_mark_price(self, symbol: str) -> Decimal:
        return read_price(self._require_client().fetch_ticker(symbol) or {}, symbol)

    def fetch_instrument(self, symbol: str) -> InstrumentSpec:
        if symbol in self._instruments:
            return self._instruments[symbol]
        if self._fallback is None:
            raise BrokerError(
                f"no instrument spec for {symbol}: add an 'instrument:' block to the config"
            )
        spec = self._fallback
        getter = getattr(self._require_client(), "fetch_market", None)
        if callable(getter):
            try:
                spec = read_instrument(getter(symbol) or {}, symbol, self._fallback)
            except (BrokerError, TypeError, ValueError) as exc:
                self.log.warning(
                    "could not read %s metadata from the exchange (%s); using config values",
                    symbol,
                    exc,
                )
        self._instruments[symbol] = spec
        self.log.info(
            "%s: tick %s, lot step %s, min size %s, min value %s",
            symbol,
            spec.tick_size,
            spec.lot_step,
            spec.min_qty,
            spec.min_notional,
        )
        return spec

    #: GRVT's total_equity does not move with an open position - measured,
    #: see :class:`~tradebot.brokers.base.Broker`.
    equity_includes_unrealized = False

    def fetch_equity(self) -> Decimal:
        return self._retry_after_relogin(
            "the balance call",
            lambda: read_equity(self._require_client().fetch_balance() or {}),
        )

    def fetch_positions(self, symbol: str | None = None) -> dict[str, Position]:
        def read() -> dict[str, Position]:
            client = self._require_client()
            return read_positions(client.fetch_positions([symbol] if symbol else []))

        positions = self._retry_after_relogin("the positions call", read)
        if symbol is not None:
            return {k: v for k, v in positions.items() if k == symbol}
        return positions

    def fetch_candles(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        """Real OHLC history, used to warm a strategy up at start-up."""
        if interval not in _INTERVAL_MS:
            raise BrokerError(f"interval must be one of {', '.join(INTERVALS)}, got {interval!r}")
        if limit <= 0:
            return []
        span = _INTERVAL_MS[interval]
        since = int(time.time() * 1000) - span * (limit + 1)
        payload = self._require_client().fetch_ohlcv(symbol, interval, since, limit + 1)
        candles = read_candles(payload, symbol, interval)
        return candles[-limit:] if limit else candles

    def fetch_candles_range(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Candle]:
        """One page of history starting at *start*, for the downloader.

        The venue decides how many bars a page holds, so this returns what it
        gave rather than what was asked for; walking the pages is
        :func:`tradebot.data.fetch.download` job.
        """
        if interval not in _INTERVAL_MS:
            raise BrokerError(f"interval must be one of {', '.join(INTERVALS)}, got {interval!r}")
        if end <= start:
            return []
        since = int(start.timestamp() * 1000)
        payload = self._require_client().fetch_ohlcv(
            symbol, interval, since, self.max_candles_per_request
        )
        candles = read_candles(payload, symbol, interval)
        return [c for c in candles if start <= c.open_time < end]

    # --- writes ----------------------------------------------------------

    def place_order(self, order: SizedOrder) -> OrderReceipt:
        """Send an approved order as a limit order.

        Limit, not market: the limit price the risk gate computed *is* the
        slippage guard, and a market order throws it away.
        """
        payload = self._require_client().create_order(
            symbol=order.symbol,
            order_type="limit",
            side=order.side.value,
            amount=float(order.qty),  # the one float boundary in this package
            price=float(order.limit_price),
            params={
                "client_order_id": numeric_client_order_id(order.client_order_id),
                "time_in_force": "GOOD_TILL_TIME",
                "reduce_only": False,
                "sub_account_id": self.settings.sub_account_id,
            },
        )
        broker_id = read_order_id(payload or {})
        self.log.info(
            "order accepted: %s %s %s @ %s (exchange id %s, our id %s)",
            order.side.value,
            order.qty,
            order.symbol,
            order.limit_price,
            broker_id,
            order.client_order_id,
        )
        return OrderReceipt(
            broker_order_id=broker_id,
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            side=order.side.value,
            qty=order.qty,
            limit_price=order.limit_price,
            simulated=False,
            raw=payload if isinstance(payload, Mapping) else {},
            venue_client_order_id=read_venue_client_id(
                payload, str(numeric_client_order_id(order.client_order_id))
            ),
        )

    def close_position(self, symbol: str) -> OrderReceipt | None:
        """Flatten *symbol* with a reduce-only market order.

        Exits use market orders on purpose: when you want out, a protective
        limit price that never fills is the worst outcome.
        """
        held = self.fetch_positions(symbol).get(symbol)
        if held is None:
            self.log.info("nothing open on %s", symbol)
            return None
        payload = self._require_client().create_order(
            symbol=symbol,
            order_type="market",
            side=held.side.opposite.value,
            amount=float(held.qty),
            params={"reduce_only": True, "sub_account_id": self.settings.sub_account_id},
        )
        broker_id = read_order_id(payload or {})
        self.log.info("closed %s %s on %s (id %s)", held.side.value, held.qty, symbol, broker_id)
        return OrderReceipt(
            broker_order_id=broker_id,
            client_order_id=f"close-{symbol}",
            symbol=symbol,
            side=held.side.opposite.value,
            qty=held.qty,
            limit_price=held.entry_price,
            raw=payload if isinstance(payload, Mapping) else {},
            venue_client_order_id=read_venue_client_id(payload),
        )

    def cancel_order(self, symbol: str, client_order_id: str) -> Any:
        """Cancel by our own client order id."""
        return self._require_client().cancel_order(
            symbol=symbol,
            params={"client_order_id": numeric_client_order_id(client_order_id)},
        )

    def set_leverage(self, symbol: str, leverage: Decimal) -> None:
        """GRVT does not expose leverage through this client.

        The old bot accepted a ``leverage=`` argument on every order and
        silently ignored it, which read as if leverage was being applied.
        Saying so plainly is better than pretending.
        """
        raise BrokerError(
            f"this SDK cannot set leverage; set {leverage}x for {symbol} on the GRVT "
            "web interface before running the bot. The bot caps exposure separately "
            "through risk.max_leverage."
        )
