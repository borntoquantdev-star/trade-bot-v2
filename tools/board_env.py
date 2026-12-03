"""Copy only the keys a board may hold out of the bot's `.env`.

A board published on the web answers questions about an account: what it is
worth, what it holds, what it traded. Every one of those is a read, and GRVT
hands out a session cookie for reads in exchange for the api key alone. What
signs an order is ``GRVT_PRIVATE_KEY``, and a public page has no business
holding it - so this script writes a second env file with the reading names
and nothing else, rather than letting `env_file:` hand the whole file over.

    python tools/board_env.py config/.env config/.env.board

It prints the names it copied and never their values, so it is safe to run
with somebody watching.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

#: What the board is allowed to know. Reading names only: see the module
#: docstring for why ``GRVT_PRIVATE_KEY`` is not here and must never be.
ALLOWED = (
    "GRVT_API_KEY",
    "GRVT_TRADING_ACCOUNT_ID",
    "GRVT_SUB_ACCOUNT_ID",
    "GRVT_ENV",
)

#: Names that are a refusal, not an omission. If one ever turns up in
#: ALLOWED, this list is what fails the build.
NEVER = ("GRVT_PRIVATE_KEY",)


def pick(text: str) -> list[str]:
    """The `NAME=value` lines worth copying, in the order they were written."""
    kept = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name = line.split("=", 1)[0].strip()
        name = name.removeprefix("export ").strip()
        if name in NEVER:
            continue
        if name in ALLOWED:
            kept.append(f"{name}={line.split('=', 1)[1].strip()}")
    return kept


def write(destination: Path, lines: list[str]) -> None:
    """Write the file, readable by its owner only."""
    destination.write_text(
        "# เขียนโดย tools/board_env.py - อย่าแก้มือ\n"
        "# เฉพาะชื่อที่บอร์ดใช้ถามข้อมูลบัญชี ไม่มีกุญแจที่เซ็นออเดอร์ได้\n"
        + "\n".join(lines)
        + "\n",
        encoding="utf-8",
    )
    # Windows has no mode bits to set, and the file is no less written.
    with contextlib.suppress(OSError):
        os.chmod(destination, 0o600)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    source, destination = Path(argv[0]), Path(argv[1])
    if not source.is_file():
        print(f"ไม่พบ {source}")
        return 1
    lines = pick(source.read_text(encoding="utf-8"))
    if not lines:
        print(f"{source} ไม่มีชื่อที่บอร์ดใช้ได้เลย ({', '.join(ALLOWED)})")
        return 1
    write(destination, lines)
    print(
        f"เขียน {destination} แล้ว · ชื่อที่คัดไป: {', '.join(line.split('=')[0] for line in lines)}"
    )
    print(f"ไม่ได้คัดไป: {', '.join(NEVER)} (บอร์ดส่งออเดอร์ไม่ได้และต้องเป็นแบบนั้น)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
