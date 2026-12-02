# The bot in a box.
#
#   docker build -t tradebot .
#   docker run --rm tradebot
#
# What it runs by default is the demo: paper money, real prices, no
# credentials of any kind. That is deliberate - an image whose default
# command could place a real order is an image somebody will run by
# accident. Trading a real GRVT account is a different command, and the
# notes under "On Railway" at the bottom are how it is set.

# --- the install both stages share -----------------------------------------
FROM python:3.11-slim AS base

# TZ is not cosmetic here. The GRVT SDK parses the session cookie's expiry
# with '%Z', which sets no tzinfo, then calls .timestamp() on the naive value -
# so the expiry is read in whatever timezone the machine happens to be set to.
# Measured 2026-12-02: GRVT issues a 24-hour cookie. On a UTC+7 machine the SDK
# therefore sees 17 hours and refreshes early, which is harmless; on a machine
# west of UTC it sees ~31 hours, keeps using the cookie after it has really
# expired, and never refreshes - the bot then collects 401s until it halts.
# Pinning UTC makes the arithmetic right regardless of the host, which matters
# on a VPS, where the host's timezone is whatever the person picked.
ENV TZ=UTC \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# The package first, so a change to a config or a doc does not reinstall it.
COPY pyproject.toml README.md ./
COPY tradebot ./tradebot
# The GRVT extra, not a bare `pip install .`: without the SDK this image can
# paper trade and nothing else, which is a thing you find out after the
# deploy rather than during the build.
RUN pip install ".[grvt]"

COPY config ./config

# --- the clearance, earned at build time ------------------------------------
# `--live` refuses to start a strategy that has not passed `--check` on this
# exact file and this exact market, and what it looks for is a report file.
# Earning it here means three things:
#   - the image cannot be built at all unless the strategy it carries passes
#   - a container trades from its first tick, instead of spending its first
#     minutes re-proving what the build already proved
#   - the report is baked in, so it is not something a volume can forge
# The check needs pytest, the strategy's own tests and stored candles. None of
# the three belong in an image that trades, so they stay in this stage. The
# candles are the one file under data/ that is tracked rather than downloaded,
# because a build reads a fresh clone: see the note in .gitignore.
FROM base AS check

COPY tests ./tests
COPY data ./data
# Editable, and that is the whole trick: the check looks for the strategy's
# tests next to the package it imported. A normal install puts the package in
# site-packages, where there is no tests/ folder and never will be, so the
# TESTS layer reports "not run" and the verdict is NOT YET. Editable leaves
# the package at /app, where tests/ is.
RUN pip install -e ".[test]"
# --since, not the default 365 days back from today: the replay window has to
# contain the stored candles, and a window measured from "now" walks off the
# end of a fixed fixture. Any date at or before the fixture's first bar does,
# and newer candles still fall inside it, so this needs no upkeep.
RUN tradebot --check --config config/testnet.yaml         --since 2026-11-15 --log-file /app/proof/tradebot.log

# --- what ships -------------------------------------------------------------
FROM base AS runtime

COPY --from=check /app/proof/check-*.json /app/proof/

# Two folders, because the two kinds of file have opposite needs.
#   /app/proof  the clearance above. Baked, read-only in spirit, ephemeral:
#               a new deploy brings its own, checked against its own code.
#   /data       what the bot must not forget: the state file (including a
#               halt it gave itself), the audit trail and the run log. Railway
#               wipes the disk on every deploy, so this one is a volume - and
#               without it a redeploy is how a halted bot quietly forgets it
#               was halted and starts trading again.
RUN mkdir -p /app/proof /data /app/logs

CMD ["tradebot", "--dry-run", "--paper-live", "--config", "config/demo.yaml"]

# --- On Railway -------------------------------------------------------------
# Point a service at this repository; Railway reads this file. It is a worker:
# the bot listens on no port, so expect no public domain and no healthcheck.
#
# 1. Attach a volume mounted at /data. Do this before the first live deploy,
#    not after: see the note above about a halt that goes missing.
# 2. Set the variables. They are read by ${...} in config/testnet.yaml and
#    are never baked into the image:
#      GRVT_API_KEY  GRVT_PRIVATE_KEY  GRVT_TRADING_ACCOUNT_ID
#      GRVT_SUB_ACCOUNT_ID
# 3. The start command and the restart policy are in railway.json. The policy
#    is NEVER on purpose: exit code 1 means the bot halted itself, and a host
#    that restarts it is a host that overrules the kill switch.
#
# A redeploy sends SIGTERM: the bot finishes the tick it is on, saves its
# state and closes its line in the run log (see _stop_politely_on_sigterm).
