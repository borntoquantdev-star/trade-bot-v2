"""Order flow from a recorded trade tape: who crossed the spread, bar by bar.

A candle says how much traded.  Only the tape says which side was the aggressor, so
order flow cannot be rebuilt from candles and no venue serves it as history for free.
The trading app records the tape instead, one JSON object per line, one file per UTC
day, at ``<root>/<source>/<SYMBOL>/<YYYY-MM-DD>.jsonl``::

    {"t": 1734770000123, "px": "97000.5", "sz": "0.012", "side": "B", "tid": 123}
    {"k": "live", "t": 1734770005000}

The first is a trade (``side`` ``B`` is a buyer taking the offer, ``A`` a seller
hitting the bid).  The second is a mark the recorder writes every few seconds while
its connection is live.  Both ``t`` are on the exchange's clock: the recorder shifts
its marks by how far its own clock is from the trades it receives, so a fast or slow
machine cannot make a gap appear in the record or hide one.

Why the marks: a minute with no trades and a minute nobody recorded both leave no
trade lines, and they mean opposite things.  So a bar counts only when the record of
it has no silence longer than :data:`MAX_SILENCE` from its first moment to its last;
anything else is left out rather than reported as zero flow.  A strategy built on
zeros the recorder invented would be a strategy built on the recorder's outages.

This module is the one place that turns a tape into bars, for the backtest and the
live loop alike.  A second implementation would be a second set of numbers.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..intervals import interval_delta
from ..money import ZERO
from ..types import FlowBar
from .store import safe_name

log = logging.getLogger(__name__)

#: The longest gap in the record a bar may contain and still count.  The recorder
#: marks every 5 seconds, so a healthy record never comes close.
MAX_SILENCE = timedelta(seconds=15)

#: Live mode keeps this many closed bars in memory; a strategy that wants more
#: should be backtested on stored tape, where nothing is dropped.
KEEP_LIVE_BARS = 500


@dataclass(frozen=True)
class TapeTrade:
    at: datetime
    size: Decimal
    buy: bool


@dataclass(frozen=True)
class TapeMark:
    at: datetime


TapeEvent = TapeTrade | TapeMark


def _utc_ms(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def parse_tape_line(line: str) -> TapeEvent | None:
    """One tape line as an event, or ``None`` for a line that is not one.

    A torn last line (the recorder was killed mid-write) is the expected case for
    ``None``, so it is skipped, not raised.
    """
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    at = _utc_ms(row.get("t"))
    if at is None:
        return None
    if row.get("k") == "live":
        return TapeMark(at=at)
    side = row.get("side")
    if side not in ("B", "A"):
        return None
    try:
        size = Decimal(str(row.get("sz")))
    except (InvalidOperation, ValueError):
        return None
    if not size.is_finite() or size <= ZERO:
        return None
    return TapeTrade(at=at, size=size, buy=side == "B")


def _bar_open(at: datetime, step: timedelta) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return epoch + ((at - epoch) // step) * step


class _Bars:
    """Folds events into bars, and remembers where the record went silent."""

    def __init__(self, interval: str) -> None:
        self.interval = interval
        self.step = interval_delta(interval)
        self.totals: dict[datetime, list[Decimal | int]] = {}
        self.broken: set[datetime] = set()
        self.first: datetime | None = None
        self.last: datetime | None = None

    def add(self, event: TapeEvent) -> None:
        at = event.at
        if self.last is not None and at < self.last:
            # Trades arrive a little out of order; going back never closes or opens a gap.
            at = self.last
        if self.first is None:
            self.first = at
        elif self.last is not None and at - self.last > MAX_SILENCE:
            self._break(self.last, at)
        self.last = at
        if isinstance(event, TapeTrade):
            totals = self.totals.setdefault(_bar_open(event.at, self.step), [ZERO, ZERO, 0])
            totals[0 if event.buy else 1] += event.size
            totals[2] += 1

    def _break(self, start: datetime, end: datetime) -> None:
        opened = _bar_open(start, self.step)
        while opened < end:
            self.broken.add(opened)
            opened += self.step

    def closed(self, until: datetime | None = None) -> list[FlowBar]:
        """Bars the record covers from end to end, oldest first.

        ``until`` is the moment the record is known to reach (now, for a live tape);
        without it, the last event is.
        """
        if self.first is None or self.last is None:
            return []
        reach = until if until is not None and until - self.last <= MAX_SILENCE else self.last
        bars: list[FlowBar] = []
        opened = _bar_open(self.first, self.step)
        if opened < self.first - MAX_SILENCE:
            opened += self.step
        while opened + self.step <= reach:
            if opened not in self.broken:
                buy, sell, trades = self.totals.get(opened, [ZERO, ZERO, 0])
                bars.append(
                    FlowBar(
                        open_time=opened,
                        interval=self.interval,
                        buy_volume=Decimal(buy),
                        sell_volume=Decimal(sell),
                        trades=int(trades),
                    )
                )
            opened += self.step
        return bars


def flow_bars(
    events: Iterable[TapeEvent], interval: str, until: datetime | None = None
) -> list[FlowBar]:
    """Every bar the events cover completely, oldest first."""
    bars = _Bars(interval)
    for event in events:
        bars.add(event)
    return bars.closed(until)


class TapeStore:
    """The recorder's day files, read only."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def day_path(self, source: str, symbol: str, day: date) -> Path:
        return self.root / safe_name(source) / safe_name(symbol) / f"{day.isoformat()}.jsonl"

    def events(
        self, source: str, symbol: str, start: datetime, end: datetime
    ) -> Iterator[TapeEvent]:
        """Events from ``start`` (inclusive) to ``end`` (exclusive), in file order."""
        day = (start - MAX_SILENCE).date()
        while day <= end.date():
            path = self.day_path(source, symbol, day)
            if path.exists():
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        event = parse_tape_line(line)
                        if event is not None and start - MAX_SILENCE <= event.at < end:
                            yield event
            day += timedelta(days=1)

    def load(
        self, source: str, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[FlowBar]:
        """The complete bars that open in ``[start, end)``."""
        # Read a little past the end: only the record after a bar shows it ran to its close.
        bars = flow_bars(self.events(source, symbol, start, end + MAX_SILENCE), interval)
        return [bar for bar in bars if start <= bar.open_time < end]


class TapeFollower:
    """Reads a growing tape a little at a time, for the live loop.

    Each call reads only what the recorder appended since the last one, so a day file
    of tens of megabytes costs one pass per day, not one per tick.
    """

    def __init__(self, store: TapeStore, source: str, symbol: str, interval: str) -> None:
        self.store = store
        self.source = source
        self.symbol = symbol
        self.interval = interval
        self._bars = _Bars(interval)
        self._day: date | None = None
        self._offset = 0
        self._pending = ""

    def bars(self, now: datetime) -> tuple[FlowBar, ...]:
        """Closed, completely recorded bars up to ``now``, oldest first."""
        today = now.astimezone(timezone.utc).date()
        if self._day is None:
            self._day = today - timedelta(days=1)
        while self._day is not None and self._day <= today:
            self._read(self._day)
            if self._day == today:
                break
            self._day += timedelta(days=1)
            self._offset = 0
            self._pending = ""
        bars = self._bars.closed(now)
        self._forget(bars)
        return tuple(bars[-KEEP_LIVE_BARS:])

    def _read(self, day: date) -> None:
        path = self.store.day_path(self.source, self.symbol, day)
        try:
            with path.open("rb") as handle:
                handle.seek(self._offset)
                chunk = handle.read()
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("order flow tape unreadable (%s): %s", path, exc)
            return
        self._offset += len(chunk)
        text = self._pending + chunk.decode("utf-8", errors="replace")
        lines = text.split("\n")
        # The last piece may be a line the recorder has not finished writing.
        self._pending = lines.pop()
        for line in lines:
            event = parse_tape_line(line)
            if event is not None:
                self._bars.add(event)

    def _forget(self, bars: list[FlowBar]) -> None:
        if len(bars) <= KEEP_LIVE_BARS:
            return
        cutoff = bars[-KEEP_LIVE_BARS].open_time
        self._bars.totals = {k: v for k, v in self._bars.totals.items() if k >= cutoff}
        self._bars.broken = {k for k in self._bars.broken if k >= cutoff}
        first = self._bars.first
        if first is not None and first < cutoff:
            self._bars.first = cutoff
