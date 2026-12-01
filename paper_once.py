#!/usr/bin/env python
"""Paper mode by hand: one pass over the rule files on paper, or just what is recorded.

    python paper_once.py            # bring every paper run up to the last closed bar (MT5 must be open), then print the record
    python paper_once.py --status   # print the record as it is saved; MT5 is not needed
    python paper_once.py --send     # as the first, and send the notes to Telegram when PAPER_NOTIFY is on

The scheduler does the same pass every five minutes (premarket_scanner/paper.py). Nothing here or
there sends an order.
"""
from __future__ import annotations

import argparse
import logging
import sys

from premarket_scanner import paper


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One pass of paper mode, or the saved record")
    parser.add_argument("--status", action="store_true", help="print the saved record only")
    parser.add_argument("--send", action="store_true", help="send the notes to Telegram (only with PAPER_NOTIFY=true)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower().replace("-", "") != "utf8":
            stream.reconfigure(errors="replace")
    if not args.status:
        for note in paper.tick(send=args.send):
            print(note, end="\n\n")
    print(paper.status_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
