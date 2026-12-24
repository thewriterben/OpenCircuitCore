#!/usr/bin/env python3
"""No board may print a registry id.

    python scripts/verify_print_fields.py [--boards <dir>]

The board scripts give each part its OpenPartsCore id in a footprint field named
`opc_id`, and `make_bom.py` reads it from there. KiCad shows a new field on the
print layer unless the script hides it, so one forgotten `SetVisible(False)`
prints words such as `electronic/c-0603` across parts and pads.

DRC does not catch it. KiCad rates print over print or copper a warning, and
every DRC run in this repo asks for errors only. The Gerbers of two boards
carried the ids while the reports beside them said 0 violations.

Shown to fire, as ADR-0006 asks (2026-12-23): on the boards of commit 03ccfdb,
before the fix, it names all 17 ids; with the hide mark of one id taken out of a
fixed board, it names that id and no other.

Stdlib only, and no KiCad: it reads the board files as text.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import sexp

ROOT = Path(__file__).resolve().parent.parent


def hidden(field) -> bool:
    hide = sexp.find(field, "hide")
    return hide is not None and hide[-1] == "yes"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boards", type=Path, default=ROOT / "boards")
    args = parser.parse_args()

    boards = sorted(args.boards.rglob("*.kicad_pcb"))
    problems, ids = [], 0
    for board in boards:
        where = board.relative_to(args.boards).as_posix()
        root = sexp.parse(board.read_text(encoding="utf-8"))
        for footprint in sexp.find_all(root, "footprint"):
            fields = sexp.find_all(footprint, "property")
            part = next((f[2] for f in fields if f[1] == "Reference"), "?")
            for field in (f for f in fields if f[1] == "opc_id"):
                ids += 1
                # Any layer counts: sensor-breakout's Gerbers hold every layer.
                if not hidden(field):
                    problems.append(f"{where}: {part} shows '{field[2]}' "
                                    f"on {sexp.find(field, 'layer')[1]}")

    if not ids:
        print(f"No opc_id field found under {args.boards}. Failing rather than "
              f"passing a check that checked nothing.", file=sys.stderr)
        return 1

    print(f"{len(boards)} board(s), {ids} registry id(s)")
    for problem in problems:
        print(f"  FAIL {problem}")
    print("none is printed" if not problems else
          f"{len(problems)} problem(s). Hide the field in the script that makes the "
          f'board: footprint.GetField("opc_id").SetVisible(False)')
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
