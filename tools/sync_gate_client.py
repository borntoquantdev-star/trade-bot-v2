"""Refresh the vendored copy of the trading app's risk-gate client.

The client is written in the app's own repository, beside the gate it talks
to, so that one protocol has one implementation.  It is copied in here rather
than imported, because an import that only resolves on a machine holding both
repositories is an import this bot cannot ship with.

    python tools/sync_gate_client.py --from \
        ../trading-ade/plugins/trading-core/client/python/tradeade_gate.py

Only two things happen on the way in: a header saying where the file came
from, and ASCII folding of the handful of typographic characters the source
uses in its prose.  This repository's sources stay ASCII (AGENTS.md says why),
and a vendored file that breaks the house rule is one somebody will "fix" by
hand, after which it is no longer a copy of anything.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

VENDOR = Path(__file__).resolve().parent.parent / "tradebot" / "_vendor" / "tradeade_gate.py"

HEADER = """# Vendored from the trading app, by tools/sync_gate_client.py.  Do not edit:
# change it there, where the gate this talks to lives, and re-run the script.
# Source: trading-ade/plugins/trading-core/client/python/tradeade_gate.py
"""

FOLD = {
    "\u2014": " - ",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2026": "...",
}


def fold_to_ascii(text: str) -> str:
    for character, replacement in FOLD.items():
        text = text.replace(character, replacement)
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from",
        dest="source",
        required=True,
        type=Path,
        help="path to tradeade_gate.py in the app's repository",
    )
    args = parser.parse_args(argv)

    text = fold_to_ascii(args.source.read_text(encoding="utf-8"))
    stubborn = sorted({character for character in text if ord(character) > 127})
    if stubborn:
        print(f"non-ASCII characters this script does not know how to fold: {stubborn}")
        return 1

    VENDOR.parent.mkdir(parents=True, exist_ok=True)
    VENDOR.write_text(HEADER + "\n" + text, encoding="utf-8", newline="\n")
    print(f"wrote {VENDOR.relative_to(VENDOR.parent.parent.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
