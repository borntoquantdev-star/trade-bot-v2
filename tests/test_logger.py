"""Redacting credentials that other people's code puts in a log.

The case these cover is real and reproducible: grvt-pysdk logs the login
request body, api_key included, through the root logger when a login is
refused. See `tradebot.utils.logger.SecretRedactor`.
"""

import logging

import pytest

from tradebot.utils.logger import MIN_SECRET_LENGTH, SecretRedactor, hide_secrets

KEY = "abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def no_leftover_redactor():
    """A filter on the root logger outlives the test that added it."""
    yield
    root = logging.getLogger()
    for existing in [f for f in root.filters if isinstance(f, SecretRedactor)]:
        root.removeFilter(existing)


def test_a_key_logged_through_the_root_logger_is_redacted(caplog):
    hide_secrets([KEY])
    with caplog.at_level(logging.WARNING):
        # Shaped like the SDK's own line, which is an f-string: the value is
        # already in the message by the time any filter sees it.
        logging.warning(f"Invalid return_value data={{'api_key': '{KEY}'}}")
    assert KEY not in caplog.text
    assert "***" in caplog.text
    # The line that says the login was refused still gets through.
    assert "Invalid return_value" in caplog.text


def test_a_key_passed_as_an_argument_is_redacted_too(caplog):
    hide_secrets([KEY])
    with caplog.at_level(logging.WARNING):
        logging.warning("login refused for %s", KEY)
    assert KEY not in caplog.text


def test_a_short_value_is_left_alone_because_hiding_it_would_eat_the_log():
    short = "0" * (MIN_SECRET_LENGTH - 1)
    record = logging.LogRecord("x", logging.WARNING, "f", 1, "equity 1000.0", (), None)
    SecretRedactor([short]).filter(record)
    assert record.getMessage() == "equity 1000.0"


def test_a_longer_secret_wins_over_a_shorter_one_inside_it():
    # Replacing the short one first would leave the rest of the long one in
    # the log: "***0123456789abcdef" instead of "***".
    record = logging.LogRecord("x", logging.WARNING, "f", 1, f"key={KEY}", (), None)
    SecretRedactor(["abcdef0123456", KEY]).filter(record)
    assert record.getMessage() == "key=***"


def test_no_secrets_means_the_record_is_untouched():
    record = logging.LogRecord("x", logging.WARNING, "f", 1, "hello %s", ("world",), None)
    assert SecretRedactor([]).filter(record) is True
    assert record.args == ("world",)


def test_installing_redaction_again_replaces_it_rather_than_stacking():
    hide_secrets([KEY])
    hide_secrets([KEY])
    root = logging.getLogger()
    assert len([f for f in root.filters if isinstance(f, SecretRedactor)]) == 1


def test_redaction_reaches_the_handlers_of_this_package(tmp_path):
    log = logging.getLogger("tradebot")
    previous = list(log.handlers)
    records: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    log.handlers = [Collect()]
    try:
        hide_secrets([KEY])
        # A child of tradebot, as the SDK's injected logger is: the record
        # reaches this handler by propagation, which a filter on the logger
        # would never see.
        logging.getLogger("tradebot.grvt_sdk").warning("payload %s", KEY)
    finally:
        log.handlers = previous
    assert records and KEY not in records[0]
