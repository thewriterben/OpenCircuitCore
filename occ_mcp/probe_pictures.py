"""The tool that draws a probe picture for an assistant. Stdlib only.

`scripts/draw_probe_points.py` draws one face of a board and marks the pads a meter
probe touches. This is the same picture, asked for through the MCP server. An assistant
is another caller than a person at a prompt, so four things differ (ADR-0007):

- A board is a name, never a path. The name is compared with the folders there are.
- Every mark says which net it expects. A pad number that is one off is mostly a real
  pad too, and its picture looks as good as the right one.
- The files go into one folder, under names made from their content. None is ever
  replaced, so a build step that shows a picture keeps it.
- A refusal is an answer, and the server keeps running.

A person sets two folders when they start the server:

    OCC_PICTURES   where the pictures go. Without it nothing is drawn.
    OCC_BOARDS     boards of your own, for files that may not enter this repository:
                   one folder per board, with one .kicad_pcb in it. Optional.
"""
from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent
BOARDS = ROOT / "boards"

sys.path.insert(0, str(ROOT / "scripts"))
import draw_probe_points as probe  # noqa: E402
from emit_provenance import canonical  # noqa: E402


@dataclass
class Mark:
    """One pad, and what the picture says about it. The tool's own text explains the fields."""
    pad: str
    net: str
    label: str
    kind: Literal["red", "black", "lookalike"]


def same_net(said: str, real: str) -> bool:
    """Whether the net a mark names is the net the board file has for its pad.

    A plus in front, capitals and spaces around the name do not count, so 3V3 is +3V3. A
    check that refuses what people ordinarily write teaches its caller to copy the net from
    the refusal, and then it checks nothing. 3.3V is not 3V3: KiCad has a symbol for each.
    """
    def plain(name: str) -> str:
        # KiCad shows a slash inside a name as /, and its files write it as {slash}.
        name = name.replace("{slash}", "/").strip().upper()
        return name.removeprefix("+") or name  # a net called just + is not "no net"
    return plain(said) == plain(real)


def folder_from(setting: str) -> Path | None:
    value = os.environ.get(setting)
    if not value:
        return None
    if not Path(value).is_dir():
        raise ValueError(f"{setting} is {value}, and there is no such folder")
    return Path(value).absolute()


def board_file(name: str) -> Path:
    """The board with this name. The name is only compared, it never becomes a path."""
    own = folder_from("OCC_BOARDS")
    boards = [board for folder in (BOARDS, own) if folder
              for board in sorted(folder.iterdir()) if board.is_dir()]
    named = [board for board in boards if board.name == name]
    if not named:
        known = ", ".join(board.name for board in boards if any(board.glob("*.kicad_pcb")))
        raise ValueError(f"unknown board {name!r}. Known: {known}")
    if len(named) > 1:
        raise ValueError(f"two boards are called {name}: one here and one in {own}")
    files = sorted(named[0].glob("*.kicad_pcb"))
    if len(files) != 1:
        raise ValueError(f"{name} has {len(files)} .kicad_pcb files, and it should have one")
    return files[0]


def save(folder: Path, png: bytes, record: dict) -> Path:
    """Both files, each named after its own content: two boards can give one picture."""
    picture = folder / f"probes-{hashlib.sha256(png).hexdigest()[:16]}.png"
    record["picture"]["name"] = picture.name
    text = canonical(record) + b"\n"
    beside = folder / f"probes-{hashlib.sha256(text).hexdigest()[:16]}.probes.json"
    new = []
    for path, data in ((picture, png), (beside, text)):
        # lexists, since on Windows "xb" follows a link to nothing and writes there
        if not os.path.lexists(path):
            new.append((path, data))
        elif not path.is_file() or path.read_bytes() != data:
            raise ValueError(f"{path} is there already and is something else. "
                             "It stays as it is, and nothing was written")
    for path, data in new:
        with open(path, "xb") as file:
            file.write(data)
    return picture


def draw_probe_points(board: str, face: Literal["top", "underside"],
                      near: Literal["bottom", "top", "left", "right"], marks: list[Mark],
                      title: str = "", part_names: bool = True) -> dict:
    """Draw one face of a board and mark the pads a person touches with a meter probe.

    Use it for the picture of a build step. Take the pads and their nets from the step or
    from the person. Never guess one. The picture shows where the probes go. It does not
    say that the reading is safe to take.

    board: a name from list_boards, or one of the person's own boards. An unknown name is
        refused, and the refusal lists the names there are.
    face: the side of the board the person looks at.
    near: the board edge toward the person, named as KiCad shows the board from the front.
        The underside is drawn as seen after turning the board over like a page.
    marks: one to six pads, at least one of them red or black. Each mark has a
        pad: the part and the pad number, such as J1.3;
        net: the net this pad should be on, such as GND or 3V3, or an empty text for a pad
            that is on none. Capitals and a plus in front do not matter. A net inside a
            sheet needs its whole name, such as /left/OUT;
        label: the few words beside the mark;
        kind: red or black, for the probe that touches the pad, or lookalike, for a pad
            that is easily taken for the right one and must not be touched.
    title: one line above the picture.
    part_names: false for a board that was made without part names printed on it.

    The answer has the picture's path, its sha256, and the record of what was drawn. A
    refusal writes nothing.
    """
    folder = folder_from("OCC_PICTURES")
    if folder is None:
        raise ValueError("OCC_PICTURES is not set. A person names the folder for the pictures "
                         "when they start this server")
    path = board_file(board)
    order = list(probe.MARKS)
    asked = [(mark.kind, mark.pad, mark.label)
             for mark in sorted(marks, key=lambda mark: order.index(mark.kind))]
    try:
        png, record = probe.picture_and_record(path, face, near, asked, title, part_names)
    except (probe.Refusal, SystemExit) as refusal:  # a SystemExit would end the server
        raise ValueError(f"No picture was drawn.\n{refusal}") from None

    nets = {mark["pad"]: mark["net"] or "" for mark in record["marks"]}
    wrong = [f'{mark.pad} is on net "{nets[mark.pad]}" in the board file, '
             f'and the mark says "{mark.net}"'
             for mark in marks if not same_net(mark.net, nets[mark.pad])]
    if wrong:
        raise ValueError("\n".join(["No picture was drawn.", *wrong,
                                    "Either the pad or the net is wrong. Find out which from "
                                    "the step or the person. Do not copy the net from here"]))
    picture = save(folder, png, record)
    return {"picture": picture.as_posix(), "sha256": record["picture"]["sha256"],
            "record": record}
