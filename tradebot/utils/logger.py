"""Logging setup.

Calling :func:`setup_logger` twice with the same name is safe: handlers are
replaced rather than stacked, so log lines never appear three times after a
reload in a notebook or a test.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logger(
    name: str = "tradebot",
    log_file: str | Path | None = "logs/tradebot.log",
    level: int = logging.INFO,
    *,
    console: bool = True,
    max_bytes: int = 5_000_000,
    backups: int = 3,
) -> logging.Logger:
    """Return a configured logger writing to the console and a rotating file."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(FORMAT, DATE_FORMAT)

    if console:
        _write_console_as_utf8()
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(formatter)
        stream.setLevel(level)
        logger.addHandler(stream)

    if log_file:
        path = Path(log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            file_handler.setLevel(level)
            logger.addHandler(file_handler)
        except OSError as exc:
            logger.warning("logging to %s is not possible (%s); console only", path, exc)

    return logger


def _write_console_as_utf8() -> None:
    """Stop the console's own code page from eating characters.

    A Windows console is usually not UTF-8, and a path holding a name written
    in another script is a path every log line about it renders as question
    marks.  That is not cosmetic: the line a person needs when something goes
    wrong is the line naming the file.  Replacement rather than failure on the
    way out, because a log line must never be the thing that ends a run.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # A stream that will not take it - one already wrapped, a closed
            # handle - keeps what it had.  Nothing here is worth a traceback.
            pass


__all__ = ["setup_logger"]


# --- credentials that other people's code logs ------------------------------
# The shortest value worth hiding. An exchange's account id can be a handful
# of digits, and replacing every "0" or "1234" in every log line would make
# the log useless while hiding nothing a reader could not guess. Credentials
# worth the name are long.
MIN_SECRET_LENGTH = 12


class SecretRedactor(logging.Filter):
    """Replace known credentials with *** anywhere in a log record.

    This repository's own rule is that a credential is a `Secret`, which
    prints as `***` and is revealed only at the point of use. That rule
    cannot reach the exchange SDKs. grvt-pysdk logs the login request body -
    api_key included - through the *root* logger whenever a login is refused,
    which is exactly what happens when a key is wrong or has expired. On a
    host that keeps its logs on a web page, that is the key on a web page.

    Silencing the root logger instead would also throw away the line saying
    the login was refused, which is the one line worth having. So this
    replaces the exact strings known to be secret and nothing else: there is
    no pattern here to guess wrong, and the next SDK version is covered
    without anybody having to notice that it needed to be.

    What it cannot do: hide a secret it was never told about (a session cookie
    the SDK received, say), or one logged in a transformed form.
    """

    def __init__(self, values: Iterable[str]) -> None:
        super().__init__()
        # Longest first, so a value that contains a shorter one does not
        # leave the shorter one's tail behind.
        self._values = sorted(
            {v for v in values if len(v) >= MIN_SECRET_LENGTH}, key=len, reverse=True
        )

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._values:
            return True
        text = record.getMessage()
        clean = text
        for value in self._values:
            clean = clean.replace(value, "***")
        if clean != text:
            # The message is replaced already formatted, and the arguments
            # dropped: they are where the secret came from, and formatting a
            # redacted template against them again would put it straight back.
            record.msg = clean
            record.args = ()
        return True


def hide_secrets(values: Iterable[str], name: str = "tradebot") -> SecretRedactor:
    """Install redaction on the root logger and on *name*'s handlers.

    Two places, because records arrive by two routes. A library that calls
    `logging.warning(...)` logs through the root logger, and a filter on that
    logger sees it. Records from `tradebot.*` children reach this package's
    handlers by propagation, and a filter on a *logger* is never consulted
    for a record propagated to it - only a filter on the handler is.

    Safe to call again: the old redactor is replaced rather than stacked.
    """
    redactor = SecretRedactor(values)
    targets: list[logging.Logger | logging.Handler] = [logging.getLogger()]
    targets += logging.getLogger(name).handlers
    for target in targets:
        for existing in [f for f in target.filters if isinstance(f, SecretRedactor)]:
            target.removeFilter(existing)
        target.addFilter(redactor)
    return redactor
