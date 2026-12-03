"""``tradebot --check``: it must pass what is sound and catch what is not.

The strategies that ship have to pass, or the check is a wall nobody gets
over. And each way a student's strategy goes wrong once it trades has to be
caught by name, or the check is a rubber stamp.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tradebot.cli.check import (
    FAIL,
    PASS,
    SKIP,
    Report,
    check_contract,
    find_tests,
    run_check,
)
from tradebot.cli.main import main
from tradebot.core.config import load_config
from tradebot.data.store import CandleStore
from tradebot.money import ONE, D
from tradebot.strategies import STRATEGIES, build_strategy
from tradebot.strategies.base import MarketView, Strategy
from tradebot.types import Candle, Signal

SYMBOL = "BTC_USDT_Perp"
ROOT = Path(__file__).resolve().parents[1]


def config():
    return CONFIG


CONFIG = None


def _load():
    return load_config(
        data={
            "exchange": "grvt",
            "trading": {"symbol": SYMBOL, "timeframe": "1m", "strategy": "ping_pong"},
        },
        env={},
    )


CONFIG = _load()


def contract(make) -> dict[str, str]:
    report = Report(strategy="x", class_name="X", source="x.py", fingerprint="0")
    check_contract(report, make, SYMBOL, D("60000"))
    return {finding.name: finding.status for finding in report.findings}


# --- what ships has to pass ---------------------------------------------------


@pytest.mark.parametrize("name", sorted(STRATEGIES))
def test_every_shipped_strategy_keeps_the_contract(name):
    found = contract(lambda: build_strategy(name, config()))
    assert FAIL not in found.values(), found
    assert found["watches its stop"] == PASS


# --- and each way of going wrong is caught by name --------------------------------


class EveryTenth(Strategy):
    """Buys on every tenth price with a 1% stop - unless a subclass breaks it."""

    def signal(self, market: MarketView, **changes) -> Signal:
        fields = dict(
            symbol=market.symbol,
            side="buy",
            ref_price=market.price,
            stop_price=market.price * (ONE - D("0.01")),
            reason="tenth price",
            created_at=market.now,
        )
        fields.update(changes)
        return Signal.build(**fields)

    def fires(self, market: MarketView) -> bool:
        return not market.in_position and len(market.recent_prices) % 10 == 0

    def get_signal(self, market):
        return self.signal(market) if self.fires(market) else None

    def get_exit(self, market):
        held = market.position
        if held and self.stop_hit(market, held.entry_price * (ONE - D("0.01"))):
            return "stop hit"
        return None


class StopOnTheWrongSide(EveryTenth):
    def get_signal(self, market):
        if self.fires(market):
            return self.signal(market, stop_price=market.price * D("1.01"))
        return None


class ReadsTheWallClock(EveryTenth):
    def get_signal(self, market):
        if self.fires(market):
            return self.signal(market, created_at=datetime.now(timezone.utc))
        return None


class ReadsAFile(EveryTenth):
    def get_signal(self, market):
        with open("prices.csv", encoding="utf-8") as handle:
            handle.read()
        return None


class NeverLeaves(EveryTenth):
    def get_exit(self, market):
        return None


class FallsOver(EveryTenth):
    def get_signal(self, market):
        if len(market.recent_prices) == 50:
            raise ZeroDivisionError("average of nothing")
        return super().get_signal(market)


@pytest.mark.parametrize(
    "cls, rule",
    [
        (EveryTenth, None),
        (StopOnTheWrongSide, "stop on the losing side"),
        (ReadsTheWallClock, "dated with market.now"),
        (ReadsAFile, "no network, no files"),
        (NeverLeaves, "watches its stop"),
        (FallsOver, "never crashes"),
    ],
)
def test_each_way_of_going_wrong_is_caught_by_name(cls, rule):
    found = contract(cls)
    failed = {name for name, status in found.items() if status == FAIL}
    assert failed == ({rule} if rule else set()), found


def test_a_strategy_that_never_fires_cannot_pass_the_rules_it_never_used():
    class Silent(EveryTenth):
        def get_signal(self, market):
            return None

    found = contract(Silent)
    assert found["fires on test prices"] == SKIP
    assert found["watches its stop"] == SKIP


# --- the strategy's own tests --------------------------------------------------


def test_the_strategys_own_tests_are_found_by_what_they_name():
    cls = type(build_strategy("ping_pong"))
    names = [path.name for path in find_tests(ROOT, cls)]
    assert "test_ping_pong.py" in names
    assert not any(name.startswith("test_check") for name in names), "ห้ามเรียกตัวเองซ้ำ"


# --- the whole thing --------------------------------------------------------------


def store_candles(folder: Path, bars: int = 400) -> CandleStore:
    store = CandleStore(folder)
    start = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(
        minutes=bars + 5
    )
    candles = []
    for i in range(bars):
        price = D(f"{60000 * (1 + 0.004 * math.sin(i / 3)):.1f}")
        candles.append(
            Candle(SYMBOL, "1m", start + timedelta(minutes=i), price, price, price, price, D(1))
        )
    store.merge("grvt", candles)
    return store


def window():
    end = datetime.now(timezone.utc)
    return end - timedelta(days=2), end


def test_a_sound_strategy_with_real_candles_passes(tmp_path):
    store_candles(tmp_path)
    report = run_check(
        "ping_pong",
        lambda: build_strategy("ping_pong", config()),
        config(),
        data_dir=tmp_path,
        window=window(),
        fetch="tradebot --live --fetch-candles",
        run_tests=False,
    )
    assert report.passed, report.text()
    assert "PASS - fit for testnet" in report.text()
    assert len(report.fingerprint) == 16


def test_without_candles_the_verdict_waits_and_says_how_to_get_them(tmp_path):
    report = run_check(
        "ping_pong",
        lambda: build_strategy("ping_pong", config()),
        config(),
        data_dir=tmp_path,
        window=window(),
        fetch="tradebot --live --fetch-candles --days 1",
        run_tests=False,
    )
    assert not report.passed
    replay = [f for f in report.findings if f.layer == "replay"]
    assert replay[0].status == SKIP
    assert "tradebot --live --fetch-candles --days 1" in replay[0].detail
    assert "NOT YET" in report.text()


def test_the_command_prints_the_verdict_and_keeps_a_report(tmp_path, capsys):
    store_candles(tmp_path / "candles")
    path = tmp_path / "config.yaml"
    path.write_text(
        "exchange: grvt\ngrvt:\n  env: testnet\n"
        "trading:\n  symbol: BTC_USDT_Perp\n  timeframe: 1m\n  strategy: ping_pong\n",
        encoding="utf-8",
    )
    code = main(
        [
            "--config",
            str(path),
            "--check",
            "--days",
            "2",
            "--data-dir",
            str(tmp_path / "candles"),
            "--log-file",
            str(tmp_path / "logs" / "bot.log"),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "VERDICT  PASS" in out
    saved = json.loads((tmp_path / "logs" / "check-ping_pong.json").read_text(encoding="utf-8"))
    assert saved["passed"] is True
    assert saved["fingerprint"] in out


# --- the bot itself refuses --live without a pass ---------------------------------

LIVE_CONFIG = (
    "exchange: grvt\ngrvt:\n  env: testnet\n"
    "trading:\n  symbol: BTC_USDT_Perp\n  timeframe: 1m\n  strategy: ping_pong\n"
)


def checked(tmp_path, config_text=LIVE_CONFIG):
    """A config file, real candles, and the arguments a run in tmp_path needs."""
    store_candles(tmp_path / "candles")
    path = tmp_path / "config.yaml"
    path.write_text(config_text, encoding="utf-8")
    return [
        "--config",
        str(path),
        "--days",
        "2",
        "--data-dir",
        str(tmp_path / "candles"),
        "--log-file",
        str(tmp_path / "logs" / "bot.log"),
        "--state-file",
        str(tmp_path / "state.json"),
        "--audit-file",
        str(tmp_path / "audit.jsonl"),
        "--runs-file",
        str(tmp_path / "runs.jsonl"),
        "--trace-file",
        str(tmp_path / "trace.jsonl"),
    ]


def test_live_is_refused_before_anything_connects_when_the_strategy_was_never_checked(
    tmp_path, capsys
):
    args = checked(tmp_path)
    assert main([*args, "--live", "--iterations", "1"]) == 2
    out = capsys.readouterr().out
    assert "'ping_pong' has never passed --check" in out
    assert f"tradebot --config {args[1]} --check" in out
    # Refused by the gate, not by the missing keys further on.
    assert "api_key" not in out
    assert not (tmp_path / "runs.jsonl").exists(), "no run was started"


def test_after_a_pass_the_same_live_command_gets_past_the_gate(tmp_path, capsys):
    args = checked(tmp_path)
    assert main([*args, "--check"]) == 0
    capsys.readouterr()
    # No keys in this config, so it stops at the credentials - one step later.
    assert main([*args, "--live", "--iterations", "1"]) == 2
    out = capsys.readouterr().out
    assert "passed on this file and this market" in out
    assert "never passed" not in out


def test_paper_and_the_read_only_live_actions_are_not_gated(tmp_path, capsys):
    args = checked(tmp_path)
    assert main([*args, "--dry-run", "--iterations", "1"]) == 0
    assert "never passed --check" not in capsys.readouterr().out
    # These stop at the missing keys, which is the point: the gate let them by.
    for action in ("--doctor", "--fetch-candles", "--resume"):
        main([*args, "--live", action])
        out = capsys.readouterr().out
        assert "never passed --check" not in out, action
        assert "api_key" in out, action


def write_report(folder: Path, **fields) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    cls = type(build_strategy("ping_pong", config()))
    from tradebot.cli.check import fingerprint

    report = {
        "strategy": "ping_pong",
        "passed": True,
        "fingerprint": fingerprint(cls)[1],
        "market": "grvt BTC_USDT_Perp 1m",
    }
    report.update(fields)
    (folder / "check-ping_pong.json").write_text(json.dumps(report), encoding="utf-8")


@pytest.mark.parametrize(
    "fields, why",
    [
        ({}, None),
        ({"passed": False}, "did not pass"),
        ({"fingerprint": "0123456789abcdef"}, "changed since it passed"),
        ({"market": "grvt ETH_USDT_Perp 1m"}, "not on grvt BTC_USDT_Perp 1m"),
        ({"market": None}, "did not record"),
    ],
)
def test_a_pass_counts_only_for_that_file_on_that_market(tmp_path, fields, why):
    from tradebot.cli.check import clearance

    write_report(tmp_path, **fields)
    cls = type(build_strategy("ping_pong", config()))
    answer = clearance("ping_pong", cls, config(), tmp_path)
    if why is None:
        assert answer is None
    else:
        assert answer is not None and why in answer


def test_a_damaged_report_is_a_refusal_not_a_crash(tmp_path):
    from tradebot.cli.check import clearance

    (tmp_path / "check-ping_pong.json").write_text("{not json", encoding="utf-8")
    cls = type(build_strategy("ping_pong", config()))
    assert "cannot read" in clearance("ping_pong", cls, config(), tmp_path)


def test_the_image_pins_utc():
    """A container that inherits the host's timezone reads cookie expiry wrong.

    The GRVT SDK parses the session cookie's expiry with ``%Z``, which leaves
    the value naive, then takes ``.timestamp()`` of it - so the expiry is read
    in the machine's own timezone.  Measured against the real exchange on
    2026-12-02: the cookie lasts 24 hours.  A host west of UTC therefore makes
    it look good for about 31 hours, so the SDK stops refreshing it and the bot
    collects 401s until it halts.  On a VPS the host's timezone is whatever
    somebody picked, so the image states UTC instead of hoping.
    """
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    assert "TZ=UTC" in dockerfile.read_text(
        encoding="utf-8"
    ), "the image must pin UTC; see the comment above its ENV block"


def _compose(service: str = "bot"):
    import yaml

    path = Path(__file__).resolve().parents[1] / "docker-compose.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"][service]


def test_compose_runs_the_same_command_railway_is_told_to_run():
    """Two files describe one deploy, and they drift apart silently.

    railway.toml carries the start command for Railway; docker-compose.yml
    carries it for a VPS.  Nothing but this test stops somebody from fixing a
    flag in one of them - a log path, a state path - and leaving the other
    pointing somewhere else.  The paths are the part that matters: --log-file
    has to land in the folder the build baked the clearance into, or a live
    run refuses to start, and everything else has to land on the mount or a
    halt does not survive a rebuild.
    """
    railway = Path(__file__).resolve().parents[1] / "railway.toml"
    line = [
        ln
        for ln in railway.read_text(encoding="utf-8").splitlines()
        if ln.startswith("startCommand")
    ]
    assert len(line) == 1, "railway.toml should state exactly one startCommand"
    expected = line[0].split("=", 1)[1].strip().strip('"')
    assert " ".join(_compose()["command"]) == expected


def test_compose_does_not_let_the_host_restart_a_halted_bot():
    """`no`, and quoted, because YAML reads the bare word as false.

    Exit code 1 from this bot means it halted itself.  A host that restarts it
    overrules the kill switch, which is the one thing the policy exists to
    prevent - and `restart: no` without quotes is a boolean, which compose
    rejects, so the quoting is load-bearing rather than tidy.
    """
    assert _compose()["restart"] == "no"


def test_compose_keeps_the_keys_out_of_the_build():
    """`docker compose build` must work on a machine that has no keys.

    The build runs --check, which trades nothing and needs no credentials; CI
    builds this image with no secret at all.  Written as ${GRVT_API_KEY:?...}
    the variables would fail the build too, sending whoever ran it to debug
    credentials that were never the problem.  env_file defers them to run time,
    where a missing one is reported by the component that can name it: the bot.
    """
    service = _compose()
    assert "env_file" in service
    assert all(not str(value).startswith("${") for value in service.get("environment", {}).values())


def test_compose_mounts_the_folder_the_state_file_is_written_to():
    """A state file off the mount is a halt that a rebuild forgets."""
    service = _compose()
    command = service["command"]
    state = command[command.index("--state-file") + 1]
    targets = [entry.split(":")[1] for entry in service["volumes"]]
    assert any(state.startswith(target.rstrip("/") + "/") for target in targets)


# --- the dashboard service -------------------------------------------------
#
# This one is public. Everything below is about the difference between "a page
# the owner opens on their laptop" and "a page on the internet showing what is
# in a trading account", because the second one is what these labels create.


def test_the_dashboard_never_comes_up_unless_it_is_asked_for():
    """It carries traefik labels, so starting it means publishing it.

    Somebody who typed `docker compose up -d` to run a bot must not get a
    public page as a side effect. The profile is what makes that impossible.
    """
    assert _compose("dash")["profiles"] == ["dash"]


def test_the_dashboard_refuses_to_start_without_a_password():
    """Forgetting the password file must break the deploy, not open it.

    Without --require-password a missing DASH_PASSWORD_HASH means no gate at
    all, which is the one failure nobody would notice from the outside.
    """
    assert "--require-password" in _compose("dash")["command"]


def test_the_dashboard_port_is_not_reachable_from_outside_the_machine():
    """Only traefik may reach it, and traefik runs on this same host.

    Binding 0.0.0.0 would put the page on the public IP over plain http, next
    to the https route - same data, no certificate, and the password typed in
    clear text.
    """
    command = _compose("dash")["command"]
    assert command[command.index("--host") + 1] == "127.0.0.1"


def test_the_dashboard_is_published_on_the_port_it_listens_on():
    """The label and the command are two places that must say one number."""
    service = _compose("dash")
    listening = service["command"][service["command"].index("--port") + 1]
    labels = dict(entry.split("=", 1) for entry in service["labels"])
    published = labels["traefik.http.services.tradebot-dash.loadbalancer.server.port"]
    assert published == str(listening)


def test_the_dashboard_cannot_read_the_trading_keys():
    """A page that only displays things has no business holding keys.

    It reads files the bot wrote; it never logs in anywhere. If config/.env
    ever appears here, a page on the internet is one bug away from the keys
    that can place orders.
    """
    service = _compose("dash")
    files = [entry["path"] for entry in service["env_file"]]
    assert files == ["config/dash.env"]
    assert all("config/.env" not in entry for entry in service["volumes"])


def test_the_dashboard_cannot_write_to_the_bots_files():
    """Read-only, so a bug in the page can never touch state.json.

    state.json is what holds the kill switch and the drawdown history.
    """
    mounts = [entry for entry in _compose("dash")["volumes"] if entry.endswith(":ro")]
    assert any(entry.endswith("/data:ro") for entry in mounts)


# --- the board service -----------------------------------------------------
#
# The board is a Rust program with no password of its own, published on the
# same internet as the dashboard. Every test here is about that sentence.


def _labels(service: str) -> dict[str, str]:
    return dict(entry.split("=", 1) for entry in _compose(service)["labels"])


def test_the_board_never_comes_up_unless_it_is_asked_for():
    assert _compose("board")["profiles"] == ["board"]


def test_the_board_port_is_not_reachable_from_outside_the_machine():
    """Same reason as the dashboard: traefik is the only way in."""
    assert _compose("board")["environment"]["BOARD_BIND"] == "127.0.0.1"


def test_the_board_asks_the_dashboards_gate_on_the_port_the_gate_listens_on():
    """Three places, one number, and nothing fails loudly if they disagree.

    A forwardauth pointing at a dead port makes traefik answer 500 for every
    request, which looks like the board is broken rather than like the gate
    moved.
    """
    dash = _compose("dash")["command"]
    gate_port = dash[dash.index("--port") + 1]
    address = _labels("board")["traefik.http.middlewares.tradebot-board-auth.forwardauth.address"]
    assert address == f"http://127.0.0.1:{gate_port}/api/auth-check"


def test_the_board_is_published_on_the_port_it_listens_on():
    service = _compose("board")
    published = _labels("board")["traefik.http.services.tradebot-board.loadbalancer.server.port"]
    assert published == service["environment"]["PORT"]


def test_logging_in_reaches_the_gate_and_not_the_board():
    """Without this router /login hits the board, which serves no login page.

    The board's rule covers every path of both hosts, so the login route has
    to outrank it - a priority that is only correct while it is higher.
    """
    labels = _labels("dash")
    rule = labels["traefik.http.routers.tradebot-gate.rule"]
    assert "/login" in rule and "/logout" in rule
    assert labels["traefik.http.routers.tradebot-gate.service"] == "tradebot-dash"
    board_priority = int(_labels("board").get("traefik.http.routers.tradebot-board.priority", 1))
    assert int(labels["traefik.http.routers.tradebot-gate.priority"]) > board_priority


def test_the_board_is_what_both_addresses_show():
    """The old address shows the new page: that is what replacing it means.

    Leaving bot-dash on the two-tab page is how a team ends up reading the
    old dashboard for a month without knowing a better one exists.
    """
    rule = _labels("board")["traefik.http.routers.tradebot-board.rule"]
    assert "bot-dash.srv1427881.hstgr.cloud" in rule
    assert "board.srv1427881.hstgr.cloud" in rule


def test_the_gate_is_not_published_as_a_page_of_its_own():
    """It serves a login form and an auth check, and nothing else publicly.

    A router on the gate would put the two-tab page back on the internet
    beside the board, which is one more thing to keep safe for no gain.
    """
    routers = {
        key.split(".")[3] for key in _labels("dash") if key.startswith("traefik.http.routers.")
    }
    assert routers == {"tradebot-gate"}


def test_guessing_the_password_is_rate_limited_where_guessing_happens():
    """The limit has to sit on the route that accepts /login.

    It used to sit on the gate's page router; that router is gone, and a
    limit on a route nobody can reach protects nothing.
    """
    labels = _labels("dash")
    middlewares = labels["traefik.http.routers.tradebot-gate.middlewares"].split(",")
    assert any(
        labels.get(f"traefik.http.middlewares.{name}.ratelimit.average") for name in middlewares
    )


def test_the_board_cannot_write_to_the_projects_files():
    assert _compose("board")["volumes"] == [".:/bot:ro"]


# --- the published board holds nothing that can sign an order ----------------


def test_the_board_is_given_reading_keys_only_never_the_signing_one():
    """The board is on the open web behind one password, by choice: it is the
    example a class is shown. So it may answer questions about the account -
    and must not be able to act on it. GRVT signs orders with
    ``GRVT_PRIVATE_KEY``, which is why the board is handed a file that cannot
    contain one rather than the bot's own ``.env``.
    """
    board = _compose("board")

    files = board.get("env_file") or []
    paths = [f["path"] if isinstance(f, dict) else f for f in files]
    assert paths == ["config/.env.board"], "the bot's own .env carries the signing key"

    environment = board.get("environment") or {}
    assert not [name for name in environment if name.startswith("GRVT_")]


def test_the_file_the_board_is_given_cannot_carry_the_signing_key():
    """Not a convention anybody has to remember: the tool that writes it
    copies an allowlist, and the one name that matters is not on it."""
    import sys

    sys.path.insert(0, str(ROOT / "tools"))
    import board_env

    assert "GRVT_PRIVATE_KEY" in board_env.NEVER
    assert "GRVT_PRIVATE_KEY" not in board_env.ALLOWED

    kept = board_env.pick(
        "GRVT_API_KEY=abc\n"
        "export GRVT_PRIVATE_KEY=0xdeadbeef\n"
        "GRVT_TRADING_ACCOUNT_ID=99\n"
        "# GRVT_PRIVATE_KEY=commented\n"
    )

    assert kept == ["GRVT_API_KEY=abc", "GRVT_TRADING_ACCOUNT_ID=99"]
    assert not any("PRIVATE" in line for line in kept)
