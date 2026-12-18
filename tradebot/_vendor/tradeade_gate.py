# Vendored from the trading app, by tools/sync_gate_client.py.  Do not edit:
# change it there, where the gate this talks to lives, and re-run the script.
# Source: trading-ade/plugins/trading-core/client/python/tradeade_gate.py

# SPDX-License-Identifier: MIT
#
# Copyright (c) 2026 borntoquantdev-star
#
# This file alone is MIT, not AGPL like the app around it: it is meant to be
# copied into any bot, whatever that bot's licence.  See NOTICE.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Client for the TradeADE risk gate.

The gate is the one thing that can stop every bot at once, whatever language
the bot is written in. A Python bot asks it for a permit before it places an
order and reports the fill afterwards; an agent running inside the app goes
through the same gate, so one kill switch covers both.

What the gate does NOT do is second-guess a strategy. Position sizing, stop
validity, per-trade risk and exposure stay in the strategy's own risk gate,
where they are pure and a backtest can reuse them. The gate here owns only what
spans bots and outlives a process: paper/testnet mode, the kill switch, the
aggregate daily loss, the order rate, and the audit trail.

There is no real-money mode. An order that names a venue must name one the gate
knows to be a testnet, and `endpoint` is how it names it; an order that names
none is a paper order and may reach no venue at all.

It fails closed. If the app is not running, or the handshake file is missing or
was left behind by an app that has since died, or the protocol is one this
client was not written against, or the answer is not one it understands,
`check()` raises `GateUnavailable` and the order must not be placed.

    from tradeade_gate import RiskGate, GateError

    gate = RiskGate(bot_id="grvt-demo")

    with gate.guard(
        symbol="BTC_USDT_Perp",
        side="buy",
        qty=0.01,
        price=96_000,
        mode="testnet",
        endpoint="https://edge.testnet.grvt.io",
    ) as permit:
        receipt = broker.place_order(...)
        permit.realized_pnl = 0.0
        permit.status = receipt.status

Log forwarding is the other half: `install_log_forwarding(gate)` ships the
bot's log records to the app, so `orca plugin logs` shows the bot and an in-app
agent in one place instead of two files in two formats. That half fails OPEN.

Standard library only, so it drops into any virtualenv.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.request
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

#: The protocol this client speaks. The worker reports its own; a mismatch is
#: refused rather than guessed at, because a changed field could mean a changed
#: meaning, and the thing being guessed at is whether an order may exist.
PROTOCOL = 2

Side = Literal["buy", "sell"]
Mode = Literal["paper", "testnet"]


class GateError(Exception):
    """Base class, so a caller can refuse to trade on any gate problem at all."""


class GateUnavailable(GateError):
    """The app is not running, or is not reachable, or speaks another protocol."""


class GateRefused(GateError):
    """The gate said no. `reason` is stable; `detail` is for a human."""

    def __init__(self, reason: str, detail: Optional[str] = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class Permit:
    """A single-use authorisation. The gate spends it on settle, once."""

    token: str
    mode: Mode
    expires_in_ms: int
    #: Filled in by the caller before the `guard()` block ends.
    status: str = "unknown"
    realized_pnl: float = 0.0
    _spent: bool = field(default=False, repr=False)


def _gate_file() -> Path:
    directory = os.environ.get("TRADEADE_GATE_DIR")
    base = Path(directory) if directory else Path.home() / ".tradeade"
    return base / "gate.json"


def _process_is_alive(pid: int) -> bool:
    """Whether `pid` names a process that has not exited.

    Every doubt answers yes. A yes keeps a stale file looking live, which costs
    a refused order; a wrong no would let a bot decide there is no gate at all.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        process_query_limited_information = 0x1000
        error_invalid_parameter = 87
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            # 87 is the one answer that means no such process; access denied
            # means it exists and belongs to someone else.
            return ctypes.get_last_error() != error_invalid_parameter
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _read_handshake(path: Path) -> dict[str, Any]:
    """The handshake, if it was written by an app that is still running."""
    try:
        handshake = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise GateUnavailable(
            f"no gate at {path}: start TradeADE and enable the Trading Core plugin"
        ) from error
    except (OSError, ValueError) as error:
        raise GateUnavailable(f"unreadable gate file at {path}: {error}") from error
    if not isinstance(handshake, dict):
        raise GateUnavailable(f"unreadable gate file at {path}: not a JSON object")
    if handshake.get("protocol") != PROTOCOL:
        raise GateUnavailable(
            f"gate speaks protocol {handshake.get('protocol')}, this client speaks {PROTOCOL}"
        )
    host, port, token = handshake.get("host"), handshake.get("port"), handshake.get("token")
    if not (isinstance(host, str) and isinstance(port, int) and isinstance(token, str)):
        raise GateUnavailable(f"gate file at {path} is missing its host, port or token")
    pid = handshake.get("pid")
    if isinstance(pid, int) and not _process_is_alive(pid):
        # The app removes the file when it stops cleanly; a kill or a crash
        # leaves it behind, naming a port nothing listens on.
        raise GateUnavailable(
            f"gate file at {path} was left by an app that is no longer running (pid {pid})"
        )
    return handshake


def gate_is_running(gate_file: Optional[Path] = None) -> bool:
    """Whether a running app has published a gate this client can talk to.

    Reads the handshake file only; nothing is sent. A bot uses this to decide
    whether to ask at all. Once it has decided to ask, every failure to get an
    answer is a refusal.
    """
    try:
        _read_handshake(gate_file or _gate_file())
    except GateUnavailable:
        return False
    return True


class RiskGate:
    """Talks to the loopback endpoint the TradeADE app publishes.

    The handshake file is read on each call rather than cached, so restarting
    the app  -  which issues a new port and a new token  -  does not leave a bot
    talking to nothing.
    """

    def __init__(
        self,
        bot_id: str,
        *,
        gate_file: Optional[Path] = None,
        timeout: float = 5.0,
    ) -> None:
        self.bot_id = bot_id
        self._gate_file = gate_file
        self._timeout = timeout

    # -- plumbing ---------------------------------------------------------

    def _handshake(self) -> dict[str, Any]:
        return _read_handshake(self._gate_file or _gate_file())

    def _call(
        self, method: str, path: str, payload: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        handshake = self._handshake()
        url = f"http://{handshake['host']}:{handshake['port']}{path}"
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Authorization", f"Bearer {handshake['token']}")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            # Loopback only: never route this through a proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=self._timeout) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise GateUnavailable(f"gate returned HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GateUnavailable(f"gate did not answer: {error}") from error
        except ValueError as error:
            raise GateUnavailable(f"gate answered with something not JSON: {error}") from error
        if not isinstance(answer, dict):
            raise GateUnavailable("gate answered with JSON that is not an object")
        return answer

    # -- the gate ---------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """`{ok, protocol, mode, halted, testnetHosts}`. Cheap enough to poll."""
        return self._call("GET", "/v1/health")

    def snapshot(self) -> dict[str, Any]:
        """Everything the app's panel shows, including the audit trail."""
        return self._call("GET", "/v1/snapshot")

    def check(
        self,
        *,
        symbol: str,
        side: Side,
        qty: float,
        price: Optional[float] = None,
        mode: Optional[Mode] = None,
        endpoint: Optional[str] = None,
        reduce_only: bool = False,
    ) -> Permit:
        """Ask whether this order may exist. Raises `GateRefused` if not.

        Pass `endpoint`  -  the venue URL this order would be sent to  -  for
        anything that is not a paper order. The gate refuses (`not-testnet`)
        unless its host is one it knows serves test money, so a mainnet key in
        the config cannot turn into a mainnet order here.

        `reduce_only` says this order can only shrink an open position. It is
        still recorded and still has to name a testnet venue, but a halt or a
        spent daily loss will not refuse it: the switch exists to stop a bot
        taking risk, and a bot that cannot close is one nothing is guarding.
        Claim it only for an order that truly cannot open or grow a position.
        """
        payload: dict[str, Any] = {
            "botId": self.bot_id,
            "symbol": symbol,
            "side": side,
            "qty": qty,
        }
        if price is not None:
            payload["price"] = price
        if mode is not None:
            payload["mode"] = mode
        if endpoint is not None:
            payload["endpoint"] = endpoint
        if reduce_only:
            payload["reduceOnly"] = True
        answer = self._call("POST", "/v1/orders/check", payload)
        if not answer.get("allow"):
            raise GateRefused(answer.get("reason", "refused"), answer.get("detail"))
        try:
            return Permit(
                token=answer["token"],
                mode=answer["mode"],
                expires_in_ms=answer["expiresInMs"],
            )
        except KeyError as error:
            # An allow with no token cannot be settled, so it is no permit.
            raise GateUnavailable(f"gate allowed the order without a {error} field") from error

    def settle(self, permit: Permit) -> float:
        """Spend the permit and report the outcome. Returns the day's loss.

        Reporting is not optional: the aggregate daily loss is only as true as
        what the bots report, and it is what trips the switch for everyone.
        """
        if permit._spent:
            raise GateError("permit already settled")
        permit._spent = True
        answer = self._call(
            "POST",
            "/v1/orders/settle",
            {
                "token": permit.token,
                "status": permit.status,
                "realizedPnl": permit.realized_pnl,
            },
        )
        if not answer.get("ok"):
            raise GateError(f"settle refused: {answer.get('reason')}")
        try:
            return float(answer["dayLoss"])
        except (KeyError, TypeError, ValueError) as error:
            raise GateUnavailable(f"gate settled without a usable dayLoss: {error}") from error

    def send_logs(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        """Forward log records. Raises like any other call; `GateLogHandler` is
        what swallows the failure, because losing a log line must not stop a
        bot the way an unauthorised order must."""
        return self._call("POST", "/v1/logs", {"botId": self.bot_id, "records": records})

    def halt(self, reason: str, detail: Optional[str] = None) -> None:
        """Trip the switch for the whole fleet. A bot that finds itself in a
        state it does not understand should call this and stop."""
        self._call("POST", "/v1/halt", {"reason": reason, "detail": detail})

    @contextmanager
    def guard(
        self,
        *,
        symbol: str,
        side: Side,
        qty: float,
        price: Optional[float] = None,
        mode: Optional[Mode] = None,
        endpoint: Optional[str] = None,
        reduce_only: bool = False,
    ) -> Iterator[Permit]:
        """Check, run the body, settle  -  even when the body raises.

        A body that raises settles as `error` with no realized P&L, because an
        order that may not have reached the venue must still release its permit
        and leave a trace in the audit.
        """
        permit = self.check(
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            mode=mode,
            endpoint=endpoint,
            reduce_only=reduce_only,
        )
        try:
            yield permit
        except BaseException:
            permit.status = "error"
            permit.realized_pnl = 0.0
            if not permit._spent:
                try:
                    self.settle(permit)
                except GateError:
                    # The original failure is the one worth raising.
                    pass
            raise
        if not permit._spent:
            self.settle(permit)


class GateLogHandler(logging.Handler):
    """Ships log records to the app, so one command shows the whole fleet.

    It fails OPEN, which is the opposite of `check()` and deliberately so: an
    unauthorised order is worse than no order, while a lost log line is not
    worse than a halted bot. Nothing here can stop trading. A full queue drops
    its oldest lines, a closed app drops all of them, and what was dropped is
    reported once the app answers again, so a gap is never silent.

    Records leave the bot's thread immediately and go out from a daemon thread,
    so a slow or absent gate never blocks a trading loop.
    """

    def __init__(
        self,
        gate: RiskGate,
        *,
        interval: float = 1.0,
        batch: int = 50,
        queue_size: int = 1000,
    ) -> None:
        super().__init__()
        self._gate = gate
        self._interval = interval
        self._batch = batch
        self._queue: deque[dict[str, Any]] = deque(maxlen=queue_size)
        self._lock = threading.Lock()
        self._dropped = 0
        self._stop = threading.Event()
        self._local = threading.local()
        self._thread = threading.Thread(
            target=self._run, name="tradeade-log-forwarder", daemon=True
        )
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        # The sender thread must not log its way back into its own queue.
        if getattr(self._local, "sending", False):
            return
        try:
            payload = {
                "ts": int(record.created * 1000),
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
            }
        except Exception:
            # A broken formatter is the bot's problem to see, not to die of.
            return
        with self._lock:
            if len(self._queue) == self._queue.maxlen:
                self._dropped += 1
            self._queue.append(payload)

    def flush(self) -> None:
        """Send what is queued now. The sender thread calls this on a timer."""
        with self._lock:
            batch = [self._queue.popleft() for _ in range(min(self._batch, len(self._queue)))]
            dropped, self._dropped = self._dropped, 0
        if dropped:
            batch.append(
                {
                    "level": "warning",
                    "logger": "tradeade_gate",
                    "message": f"dropped {dropped} log line(s): the forwarding queue was full",
                }
            )
        if not batch:
            return
        try:
            self._gate.send_logs(batch)
        except Exception:
            # Fails open. The app may simply be closed, and the bot keeps its
            # own handlers, so nothing is lost that was not already written.
            pass

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self._interval + 5.0)
        super().close()

    def _run(self) -> None:
        self._local.sending = True
        while not self._stop.wait(self._interval):
            self.flush()
        self.flush()


def install_log_forwarding(
    gate: RiskGate,
    *,
    level: int = logging.INFO,
    logger: Optional[logging.Logger] = None,
    **kwargs: Any,
) -> GateLogHandler:
    """Attach a `GateLogHandler` to `logger`, the root logger by default.

    One line in a bot's startup, and the bot's existing handlers keep working:

        install_log_forwarding(gate)
    """
    handler = GateLogHandler(gate, **kwargs)
    handler.setLevel(level)
    (logger or logging.getLogger()).addHandler(handler)
    return handler
