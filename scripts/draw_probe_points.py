#!/usr/bin/env python3
"""Draw one face of a board and mark the pads a meter probe touches. Stdlib only.

    python scripts/draw_probe_points.py boards/sensor-node/sensor-node.kicad_pcb \\
        --face underside --near bottom --title "Is there 3.3 V?" \\
        --red J1.1 "J1 pin 1" --black J1.2 "J1 pin 2" --not J2.6 "wrong row" \\
        --out step3.png

A build step can ask for a meter reading, but it has no field for where the
probes go (OpenBuildCore's project schema, `reading`). The step's picture has to
say it. So every position here comes from the board file: a mark that cannot be
placed is refused by name, and then nothing is written.

--near is the board edge toward the reader, named as KiCad shows the board from
the front. The underside is drawn as seen after turning the board over like a
page: the near edge stays near, and left and right change places.

Beside step3.png goes step3.probes.json: the sha256 of the board file and of the
picture, this script's version, and each mark's net and position in the board
file's own millimetres. A board file with Windows line endings is refused, since
git would store other bytes than the ones hashed. Convert it with lf.py first.

Drawn: the outline, holes, pads, tracks, and the printed lines and part names of
that face. A pad with an unusual outline is drawn as a plain shape in the same
place, and a part name with a letter that png_canvas.py lacks is left out. Not
drawn: ground pours, other printed words, and the parts themselves.

The file cannot tell two things, so look at the real board before you mark. A pad
that is on the face can still be out of a probe's reach, under a module or a
connector. And a maker can leave the part names off the board: then use --no-names.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

import sexp
from emit_provenance import canonical, sha256_file
from png_canvas import BOLD, Canvas, missing_letters, round_rect, text_width

VERSION = "0.1.0"
SCHEMA = "occ/probe-picture/0.1"

SIDE = {"top": "F", "underside": "B"}  # KiCad's letter for each face
OTHER = {"top": "underside", "underside": "top"}
JOIN = 0.05  # mm between the ends of two outline shapes that still count as joined

# Sizes in pixels. On a phone the picture is shown about 390 points wide, a fifth
# of this, and a capital is still 11 points tall.
WIDTH, MARGIN = 2000, 60
TITLE, TEXT = 80, 56
TAG_WIDTH, TAG_HEIGHT = 600, 224
TAGS_ACROSS = (60, 700, 1340)
TAG_GAP = 120
RING = 16

PAGE = (252, 251, 247)
INK = (23, 25, 28)
BOARD = (201, 217, 206)
COVERED = (184, 203, 190)
PRINT = (118, 139, 125)
COPPER = (201, 160, 84)
TOUCH = (255, 214, 64)
MARKS = {  # what the tag says first, and its colour
    "red": ("RED probe", (200, 30, 30)),
    "black": ("BLACK probe", (16, 17, 20)),
    "lookalike": ("do not touch", (98, 105, 114)),
}


class Refusal(Exception):
    """Why there is no picture, naming the mark where there is one."""


# --- reading the board file -------------------------------------------------


@dataclass
class Pad:
    part: str
    number: str
    net: str | None
    centre: tuple[float, float]  # of the copper; its hole can be off centre
    size: tuple[float, float]
    radius: float
    turn: float
    copper: set[str]  # faces it is on
    bare: set[str]    # faces where the solder mask leaves it open
    hole: list        # the hole as a loop of points, or []; a bare hole has no copper

    @property
    def name(self) -> str:
        return f"{self.part}.{self.number}"

    def loop(self, grow: float = 0.0) -> list:
        width, height = self.size
        return round_rect(*self.centre, width + 2 * grow, height + 2 * grow,
                          self.radius + grow, self.turn)


@dataclass
class Board:
    outline: list = field(default_factory=list)  # closed loops, cut-outs included
    parts: list = field(default_factory=list)    # one name per footprint
    pads: list = field(default_factory=list)
    lines: list = field(default_factory=list)    # (layer, points, width, filled)
    names: list = field(default_factory=list)    # (layer, centre, text, height)

    @property
    def box(self) -> tuple[float, float, float, float]:
        xs, ys = zip(*(point for loop in self.outline for point in loop))
        return min(xs), min(ys), max(xs), max(ys)


def _numbers(node, tag, default=()) -> tuple:
    """The numbers of a child: (size 1.7 1.7) gives (1.7, 1.7)."""
    child = sexp.find(node, tag)
    return tuple(float(v) for v in child[1:] if not isinstance(v, list)) if child else default


def _turned(x, y, degrees) -> tuple[float, float]:
    """KiCad counts angles counter-clockwise as seen, with y pointing down."""
    cos, sin = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return x * cos + y * sin, y * cos - x * sin


def _frame(owner):
    """From a footprint's own coordinates to the board's. The board's own stay put."""
    x, y, turn = (*_numbers(owner, "at"), 0.0, 0.0, 0.0)[:3]

    def place(point) -> tuple[float, float]:
        dx, dy = _turned(*point, turn)
        return x + dx, y + dy

    return place


def _arc(start, mid, end) -> list:
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [start, end]
    a, b, c = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    x = (a * (by - cy) + b * (cy - ay) + c * (ay - by)) / d
    y = (a * (cx - bx) + b * (ax - cx) + c * (bx - ax)) / d
    first, middle, last = (math.atan2(py - y, px - x) for px, py in (start, mid, end))
    sweep = (last - first) % math.tau
    if (middle - first) % math.tau > sweep:
        sweep -= math.tau
    steps, radius = max(2, math.ceil(abs(sweep) / math.radians(2))), math.dist((x, y), start)
    turns = (first + sweep * k / steps for k in range(1, steps))
    return [start, *((x + radius * math.cos(t), y + radius * math.sin(t)) for t in turns), end]


def _points(node) -> list | None:
    """A drawn shape as a run of points; a closed one ends where it began.

    None for a kind this cannot read.
    """
    kind = str(node[0]).split("_")[-1]
    if kind in ("line", "segment"):
        return [_numbers(node, "start"), _numbers(node, "end")]
    if kind == "arc":
        return _arc(_numbers(node, "start"), _numbers(node, "mid"), _numbers(node, "end"))
    if kind == "circle":
        centre = _numbers(node, "center")
        radius = math.dist(centre, _numbers(node, "end"))
        loop = round_rect(*centre, 2 * radius, 2 * radius, radius)
    elif kind == "rect":
        (ax, ay), (bx, by) = _numbers(node, "start"), _numbers(node, "end")
        radius = _numbers(node, "radius", (0.0,))[0]
        loop = round_rect((ax + bx) / 2, (ay + by) / 2, abs(bx - ax), abs(by - ay), radius)
    elif kind == "poly":
        loop = []
        for point in sexp.find(node, "pts")[1:]:
            loop += _points(point) if point[0] == "arc" else [(float(point[1]), float(point[2]))]
    else:
        return None
    return loop + loop[:1]


def _join(pieces) -> list:
    """Closed loops from the shapes on Edge.Cuts, whatever order they come in."""
    if not pieces:
        raise Refusal("the board has no outline on Edge.Cuts")
    loops, pieces = [], list(pieces)
    while pieces:
        loop = list(pieces.pop(0))
        while math.dist(loop[0], loop[-1]) > JOIN:
            end = loop[-1]
            piece = min(pieces, default=None,
                        key=lambda p: min(math.dist(end, p[0]), math.dist(end, p[-1])))
            if piece is None or min(math.dist(end, piece[0]), math.dist(end, piece[-1])) > JOIN:
                raise Refusal(f"the outline on Edge.Cuts is open at {end[0]:.3f}, {end[1]:.3f} mm")
            pieces.remove(piece)
            loop += piece if math.dist(end, piece[0]) <= JOIN else piece[::-1]
        loops.append(loop)
    return loops


def _faces(node, kind) -> set[str]:
    """The faces a pad's layers name for Cu or Mask, wildcards included."""
    layers = set(sexp.find(node, "layers")[1:])
    return {side for side in "FB" if layers & {f"{side}.{kind}", f"*.{kind}", f"F&B.{kind}"}}


def _pad(node, part, place) -> Pad:
    number, kind, shape = (str(v) for v in node[1:4])
    x, y, turn = (*_numbers(node, "at"), 0.0)[:3]
    x, y = place((x, y))
    width, height = _numbers(node, "size")
    copper = _faces(node, "Cu")
    drill = sexp.find(node, "drill") or []  # (drill 1) or (drill oval 1 2 (offset 0.5 0))
    bore = [float(v) for v in drill[1:] if not isinstance(v, list) and v != "oval"]
    hole = round_rect(x, y, bore[0], bore[-1], min(bore) / 2, turn) if bore else []
    if kind == "np_thru_hole" and width <= bore[0] and height <= bore[-1]:
        copper = set()  # unplated, and no ring of copper left around the hole
    dx, dy = _turned(*_numbers(drill, "offset", (0.0, 0.0)), turn)  # moves the copper only
    if shape == "custom":  # an outline of its own, drawn as the shape it is anchored on
        shape = str((sexp.find(sexp.find(node, "options") or [], "anchor") or ["", "rect"])[1])
    share = {"circle": 0.5, "oval": 0.5}.get(shape, _numbers(node, "roundrect_rratio", (0.0,))[0])
    net = sexp.find(node, "net")
    return Pad(part, number, str(net[-1]) if net else None, (x + dx, y + dy), (width, height),
               share * min(width, height), turn, copper, _faces(node, "Mask"), hole)


def _hidden(node) -> bool:
    hide = sexp.find(node, "hide") or sexp.find(sexp.find(node, "effects") or [], "hide")
    return bool(hide) and hide[-1] != "no"


def read_board(path: Path) -> Board:
    try:
        root = sexp.parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, IndexError) as error:
        raise Refusal(f"{path} cannot be read as a KiCad board: {error}") from None
    if root[:1] != ["kicad_pcb"]:
        raise Refusal(f"{path} is not a KiCad board file")

    board, edges = Board(), []
    for owner in [root, *sexp.find_all(root, "footprint")]:
        place, part = _frame(owner), None
        if owner is not root:
            part = next((str(p[2]) for p in sexp.find_all(owner, "property")
                         if p[1] == "Reference"), None)
            if part is None:
                raise Refusal(f"{path}: a footprint has no Reference property. "
                              "Open the board in a current KiCad and save it")
            board.parts.append(part)
        for node in (child for child in owner if isinstance(child, list) and child):
            layer = str((sexp.find(node, "layer") or sexp.find(node, "layers") or ["", ""])[1])
            if node[0] == "pad":
                board.pads.append(_pad(node, part, place))
            elif node[0] == "via":
                size, at = _numbers(node, "size")[0], _numbers(node, "at")
                board.lines += [(f"{side}.Cu", [at], size, False)
                                for side in sorted(_faces(node, "Cu"))]
            elif node[0] == "property":
                if node[1] == "Reference" and not _hidden(node):
                    height = _numbers(sexp.find(sexp.find(node, "effects"), "font"), "size")[0]
                    board.names.append((layer, place(_numbers(node, "at")[:2]), part, height))
            elif layer == "Edge.Cuts":
                points = _points(node)
                if points is None:
                    raise Refusal(f"the outline has a {node[0]}, which this cannot read")
                edges.append([place(point) for point in points])
            elif layer in ("F.Cu", "B.Cu", "F.SilkS", "B.SilkS"):
                if points := _points(node):
                    stroke = sexp.find(node, "stroke") or node
                    filled = (sexp.find(node, "fill") or ["", "no"])[1] not in ("no", "none")
                    board.lines.append((layer, [place(point) for point in points],
                                        _numbers(stroke, "width", (0.1,))[0], filled))
    board.outline = _join(edges)
    return board


# --- the marks --------------------------------------------------------------


@dataclass
class Mark:
    kind: str  # "red", "black" or "lookalike"
    label: str
    pad: Pad


def place_to_mark(name: str, places: list[Pad]) -> Pad:
    """Which pad a mark means when several bare pads of the part share its number."""
    if len(places) == 1:
        return places[0]
    # They are on one net, but the file does not say which of them a probe can reach.
    raise Refusal(f"{name}: {len(places)} pads share this number, and a mark is one place")


def find_pad(board: Board, name: str, face: str) -> Pad:
    part, _, number = name.rpartition(".")
    if not part or not number:
        raise Refusal(f"{name}: write the part and the pad number, like J1.3")
    count = board.parts.count(part)
    if count != 1:
        raise Refusal(f"{name}: {count or 'no'} parts on this board are called {part}")
    pads = [pad for pad in board.pads if pad.part == part and pad.copper]
    named = [pad for pad in pads if pad.number == number]
    if not named:
        numbers = sorted({pad.number for pad in pads} - {""}, key=lambda n: (len(n), n))
        raise Refusal(f"{name}: {part} has no pad {number}, only {', '.join(numbers) or 'holes'}")
    here = [pad for pad in named if SIDE[face] in pad.copper]
    if not here:
        raise Refusal(f"{name}: the pad is on the {OTHER[face]}, not on the {face}")
    bare = [pad for pad in here if SIDE[face] in pad.bare]
    if not bare:
        raise Refusal(f"{name}: solder mask covers the pad on the {face}")
    return place_to_mark(name, bare)


def read_marks(board: Board, face: str, asked: list[tuple[str, str, str]]) -> list[Mark]:
    """Every mark with its pad. Refuses with all that is wrong, not the first thing."""
    marks, wrong = [], []
    for kind, name, label in asked:
        wrong += [f"{name}: {why}" for why in wrong_text(label, TAG_WIDTH - 56, TEXT)]
        try:
            pad = find_pad(board, name, face)
        except Refusal as refusal:
            wrong.append(str(refusal))
            continue
        if any(mark.pad is pad for mark in marks):
            wrong.append(f"{name}: marked twice")
        marks.append(Mark(kind, label, pad))
    if not any(kind != "lookalike" for kind, _, _ in asked):
        wrong.append("nothing to touch: no mark is red or black")
    if len(asked) > 2 * len(TAGS_ACROSS):
        wrong.append(f"{len(asked)} marks: more than {2 * len(TAGS_ACROSS)} is not one step")
    if wrong:
        raise Refusal("\n".join(wrong))
    return marks


def wrong_text(text: str, room: float, height: float) -> list[str]:
    if not text.strip():
        return ["the text is empty"]
    if missing := missing_letters(text):
        return [f"the lettering has no {' '.join(missing)}"]
    over = math.ceil(100 * (text_width(text, height) / room - 1))
    return [f'"{text}" is {over}% too wide'] if over > 0 else []


# --- the picture ------------------------------------------------------------


def picture_position(x, y, box, face, near) -> tuple[float, float]:
    """Where a point of the board lies on the drawn face: mm across and down."""
    x0, y0, x1, y1 = box
    across, down, width = {
        "bottom": (x - x0, y - y0, x1 - x0),
        "right": (y1 - y, x - x0, y1 - y0),
        "top": (x1 - x, y1 - y, x1 - x0),
        "left": (y - y0, x1 - x, y1 - y0),
    }[near]
    return (width - across if face == "underside" else across), down


def _passes(point, a, b) -> float:
    """How near the line from a to b comes to a point."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    along = ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / ((dx * dx + dy * dy) or 1)
    along = min(1.0, max(0.0, along))
    return math.dist(point, (a[0] + along * dx, a[1] + along * dy))


def choose_tags(spots, height, pads) -> list[tuple[int, bool, tuple]]:
    """A tag for each mark: its left edge, above the board or below, and where its line ends.

    `spots` are the marks as (x, y, radius) on the drawn board, whose own height is
    `height`; `pads` are the face's bare pads in the same form. A line that runs over
    another pad seems to point at it, so of all ways to deal the tags out this takes
    the shortest lines that cross no other mark and few other pads.
    """
    costs = [(x, y, r + 14, 5000) for x, y, r in spots] + [(x, y, r, 250) for x, y, r in pads]

    def line(spot, tag):
        """The best line from a mark to a tag: its cost, and its end on the tag's edge.

        Every line crosses the mark it starts from, so that cost changes no choice.
        """
        left, above = tag
        first, last = left + 40, left + TAG_WIDTH - 40
        lines = []
        for x in (min(max(spot[0], first), last), *range(first, last + 1, 40)):
            end = x, -TAG_GAP if above else height + TAG_GAP
            over = sum(cost for x, y, r, cost in costs if _passes((x, y), spot[:2], end) < r)
            lines.append((round(math.dist(spot[:2], end) + over, 3), end))
        return min(lines)

    places = [(left, above) for above in (True, False) for left in TAGS_ACROSS]
    best = [{tag: line(spot, tag) for tag in places} for spot in spots]
    dealt = min(itertools.permutations(places, len(spots)),
                key=lambda tags: sum(lines[tag][0] for lines, tag in zip(best, tags)))
    return [(*tag, lines[tag][1]) for lines, tag in zip(best, dealt)]


def draw(board: Board, face: str, near: str, marks: list[Mark], title: str = "") -> Canvas:
    box, side = board.box, SIDE[face]
    wide, high = box[2] - box[0], box[3] - box[1]
    if near in ("left", "right"):
        wide, high = high, wide
    scale = min((WIDTH - 2 * MARGIN) / wide, WIDTH / high)  # pixels to a millimetre
    left = (WIDTH - wide * scale) / 2

    def spot(pad, ring=0) -> tuple[float, float, float]:
        """A pad as a circle, in pixels down from the board's own top edge."""
        across, down = picture_position(*pad.centre, box, face, near)
        return left + across * scale, down * scale, max(pad.size) / 2 * scale + ring

    here = [pad for pad in board.pads if side in pad.copper]
    spots = [spot(mark.pad, RING) for mark in marks]
    tags = choose_tags(spots, high * scale, [spot(pad) for pad in here if side in pad.bare])
    row = TAG_HEIGHT + TAG_GAP
    head = MARGIN + (TITLE + 50 if title else 0) + TEXT + MARGIN
    top = head + (row if any(above for _, above, _ in tags) else 0)
    foot = row if any(not above for _, above, _ in tags) else 0
    canvas = Canvas(WIDTH, math.ceil(top + high * scale + foot + MARGIN), PAGE)

    def at(point) -> tuple[float, float]:
        across, down = picture_position(*point, box, face, near)
        return left + across * scale, top + down * scale

    if title:
        canvas.text(MARGIN, MARGIN + TITLE, title, TITLE, INK, BOLD)
    turned = "Underside up, turned over like a page" if face == "underside" else "Top side up"
    canvas.text(MARGIN, head - MARGIN, turned, TEXT, INK)

    canvas.fill([[at(p) for p in loop] for loop in board.outline], BOARD, holes=True)
    for layer, colour in ((f"{side}.Cu", COVERED), (f"{side}.SilkS", PRINT)):
        for _, points, width, filled in (line for line in board.lines if line[0] == layer):
            points = [at(point) for point in points]
            if filled:
                canvas.fill([points], colour)
            canvas.line(points, max(width * scale, 2), colour)
    for layer, centre, text, height in board.names:
        if layer == f"{side}.SilkS" and not missing_letters(text):
            x, y = at(centre)
            height *= scale
            canvas.text(x - text_width(text, height) / 2, y + height / 2, text, height, PRINT)

    def pads(chosen, colour, grow=0.0):
        for pad in chosen:
            canvas.fill([[at(p) for p in pad.loop(grow)]], colour)

    def holes(chosen):
        for pad in chosen:
            canvas.fill([[at(p) for p in pad.hole]], PAGE)

    pads((pad for pad in here if side not in pad.bare), COVERED)
    pads((pad for pad in here if side in pad.bare), COPPER)
    holes(board.pads)
    for mark, (_, _, (x, y)) in zip(marks, tags):
        canvas.line([at(mark.pad.centre), (x, y + top)], 10, MARKS[mark.kind][1])
    for ring in range(RING, 0, -1):  # inward, so that where two rings meet each keeps half
        for mark in marks:
            pads([mark.pad], MARKS[mark.kind][1], ring / scale)
    for mark in marks:
        pads([mark.pad], COPPER if mark.kind == "lookalike" else TOUCH)
    holes(mark.pad for mark in marks)
    for mark, (x, y, radius) in zip(marks, spots):
        if mark.kind == "lookalike":
            slope = 0.6 * radius
            canvas.line([(x - slope, y + top + slope), (x + slope, y + top - slope)], 10,
                        MARKS[mark.kind][1])

    for mark, (x, above, end) in zip(marks, tags):
        words, colour = MARKS[mark.kind]
        y = end[1] + top - (TAG_HEIGHT if above else 0)
        canvas.fill([round_rect(x + TAG_WIDTH / 2, y + TAG_HEIGHT / 2, TAG_WIDTH, TAG_HEIGHT, 24)],
                    colour)
        canvas.text(x + 28, y + 92, words, TEXT, PAGE, BOLD)
        canvas.text(x + 28, y + 180, mark.label, TEXT, PAGE)
    return canvas


# --- the picture and the record beside it -----------------------------------


def millimetres(value: float) -> str:
    """Text, since a record holds no floats. KiCad's own unit is a millionth of a mm."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def picture_and_record(path: Path, face: str, near: str, asked: list[tuple[str, str, str]],
                       title: str = "", part_names: bool = True) -> tuple[bytes, dict]:
    """The PNG and its record. Whoever saves the PNG adds the file's name to the record."""
    if title and (why := wrong_text(title, WIDTH - 2 * MARGIN, TITLE)):
        raise Refusal(f"title: {why[0]}")
    board = read_board(path)
    if not part_names:
        board.names.clear()
    marks = read_marks(board, face, asked)
    board_sha = sha256_file(path)
    png = draw(board, face, near, marks, title).png()
    return png, {
        "schema": SCHEMA,
        "versions": {"generator": "opencircuitcore/draw_probe_points.py", "script": VERSION},
        "board": {"name": path.name, "sha256": board_sha},
        "picture": {"sha256": hashlib.sha256(png).hexdigest()},
        "face": face,
        "near_edge": near,
        "part_names": part_names,
        "title": title,
        "marks": [{
            "pad": mark.pad.name,
            "kind": "lookalike" if mark.kind == "lookalike" else "touch",
            **({} if mark.kind == "lookalike" else {"probe": mark.kind}),
            "label": mark.label,
            "net": mark.pad.net,
            "x_mm": millimetres(mark.pad.centre[0]),
            "y_mm": millimetres(mark.pad.centre[1]),
        } for mark in marks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("board", type=Path, help="the .kicad_pcb file")
    parser.add_argument("--face", choices=tuple(SIDE), required=True)
    parser.add_argument("--near", choices=("bottom", "top", "left", "right"), required=True,
                        help="the edge toward the reader, as KiCad shows the front")
    for option, kind, words in (("--red", "red", "touch the red probe here"),
                                ("--black", "black", "touch the black probe here"),
                                ("--not", "lookalike", "looks like it, but do not touch")):
        parser.add_argument(option, dest=kind, nargs=2, action="append", default=[],
                            metavar=("PAD", "LABEL"), help=f"{words}; can be repeated")
    parser.add_argument("--no-names", action="store_true",
                        help="leave out the part names, for a board that was made without them")
    parser.add_argument("--title", default="", help="one line above the picture")
    parser.add_argument("--out", type=Path, required=True, help="the .png to write")
    args = parser.parse_args(argv)

    asked = [(kind, *pair) for kind in MARKS for pair in getattr(args, kind)]
    beside = args.out.with_suffix(".probes.json")
    try:
        if args.out.suffix != ".png" or not args.out.parent.is_dir():
            raise Refusal(f"--out {args.out}: not a .png in a folder that exists")
        png, record = picture_and_record(args.board, args.face, args.near, asked, args.title,
                                         not args.no_names)
    except (Refusal, SystemExit) as refusal:  # sha256_file ends with a SystemExit
        print(f"No picture was drawn.\n{refusal}", file=sys.stderr)
        return 1
    record["picture"]["name"] = args.out.name
    args.out.write_bytes(png)
    beside.write_bytes(canonical(record) + b"\n")
    print(f"wrote {args.out} and {beside.name}: {len(asked)} marks, {args.face}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
