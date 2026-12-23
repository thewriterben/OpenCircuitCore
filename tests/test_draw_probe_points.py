"""Does draw_probe_points.py mark the pad that was named, where a person will look for it?

    python -m unittest discover -s tests

Stdlib only. None of the answers it is held to are its own:

* KiCad's. The Gerber files beside a board name the part, pad and net of what they flash, so
  they are KiCad's own list of where the copper is on each face, and of where the solder
  mask is open. Every pad is compared.
* Arithmetic on paper, for what a picture shows.
* The picture. The PNG is opened again here, the marked pads are found in it by their
  colour, and their places are measured from the edges of the board drawn in it.

The measuring is also done with the mirroring taken out of the script, and then has to fail:
a check ships once it is proven to fire (ADR-0006).
"""

import contextlib
import hashlib
import io
import itertools
import json
import math
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "draw_probe_points.py"
sys.path.insert(0, str(SCRIPT.parent))

import draw_probe_points as probe  # noqa: E402

NODE = ROOT / "boards/sensor-node/sensor-node.kicad_pcb"
REFERENCE = ROOT / "boards/reference-esp32s3/reference-esp32s3.kicad_pcb"
# Written by hand for these tests, with what the repository's own boards lack: a part on the
# back, turned by 30 degrees; copper that is off-centre from its hole; pads under solder mask;
# an outline of lines and arcs. Its Gerbers are KiCad's: after a change to the board, run
# kicad-cli pcb export gerbers --layers F.Cu,B.Cu,F.Mask,B.Mask, then scripts/lf.py.
FIXTURE = ROOT / "tests/fixtures/probe-points/probe-points.kicad_pcb"

PLOTTED = {  # how the names of a board's Gerber files begin
    NODE: ROOT / "boards/sensor-node/fab/sensor-node",
    ROOT / "boards/sensor-breakout/sensor-breakout.kicad_pcb":
        ROOT / "boards/sensor-breakout/fab/sensor-breakout",
    FIXTURE: FIXTURE.with_suffix(""),
}
PLOTS = {"top": ("F_Cu.gtl", "F_Mask.gts"), "underside": ("B_Cu.gbl", "B_Mask.gbs")}
COLOURS = {"red": (200, 30, 30), "black": (16, 17, 20), "not": (98, 105, 114)}


def flashes(path: Path) -> list[tuple]:
    """What a Gerber file flashes, as (part, pad, net, x, y): mm, with y down as in KiCad."""
    text = path.read_text(encoding="utf-8")
    if "%FSLAX46Y46*%" not in text or "%MOMM*%" not in text:
        raise AssertionError(f"{path.name} is not in millionths of a millimetre")
    found, pad, net = [], ("", ""), ""
    for line in text.splitlines():
        if said := re.fullmatch(r"%TO\.P,([^,*]+),([^,*]*)(,[^*]*)?\*%", line):
            pad = said[1], said[2]
        elif said := re.fullmatch(r"%TO\.N,([^*]*)\*%", line):
            net = "" if said[1] == "N/C" else said[1]
        elif line.startswith("%TD"):
            pad, net = ("", ""), ""
        elif line.endswith("D03*"):
            x, y = re.fullmatch(r"X(-?\d+)Y(-?\d+)D03\*", line).groups()
            found.append((*pad, net, int(x) / 1e6, -int(y) / 1e6))
    return found


class Picture:
    """A PNG opened again, with a ruler along the board drawn in it."""

    def __init__(self, path: Path, wide: float):
        data = path.read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        at, parts = 8, []
        while at < len(data):
            size, kind = struct.unpack(">I4s", data[at:at + 8])
            body, check = data[at + 8:at + 8 + size], data[at + 8 + size:at + 12 + size]
            assert zlib.crc32(kind + body) == int.from_bytes(check, "big")
            parts.append((kind, body))
            at += 12 + size
        assert [parts[0][0], parts[-1][0]] == [b"IHDR", b"IEND"]
        self.width, height, *form = struct.unpack(">IIBBBBB", parts[0][1])
        assert form == [8, 2, 0, 0, 0]  # RGB, a byte each, not interlaced
        raw = zlib.decompress(b"".join(body for kind, body in parts if kind == b"IDAT"))
        step = 1 + 3 * self.width
        assert len(raw) == step * height and not any(raw[::step])  # every row as it is
        self.rows = [raw[start + 1:start + step] for start in range(0, len(raw), step)]

        board = [run for piece in self.pieces(probe.BOARD) for run in piece]
        self.left, self.top = min(run[1] for run in board), min(run[0] for run in board)
        self.scale = (max(run[2] for run in board) - self.left) / wide  # pixels to a mm

    def pixel(self, x: float, y: float) -> tuple[int, ...]:
        return tuple(self.rows[int(y)][3 * int(x):3 * int(x) + 3])

    def at(self, across: float, down: float) -> tuple[float, float]:
        """The pixel at this many mm from the left and the top edge of the board."""
        return self.left + across * self.scale, self.top + down * self.scale

    def pieces(self, colour: tuple[int, ...]) -> list[list[tuple[int, int, int]]]:
        """The connected areas of exactly this colour, each as runs (row, first, end)."""
        only = [bytes(value == part for value in range(256)) for part in colour]
        runs, owner, above = [], [], []

        def root(run):
            while owner[run] != run:
                run = owner[run]
            return run

        for y, row in enumerate(self.rows):
            red, green, blue = (int.from_bytes(row[part::3].translate(only[part]), "big")
                                for part in range(3))
            same = (red & green & blue).to_bytes(self.width, "big")
            here = []
            for found in re.finditer(b"\x01+", same):
                run = len(runs)
                runs.append((y, *found.span()))
                owner.append(run)
                here.append(run)
                for other in above:
                    if runs[other][1] < found.end() and found.start() < runs[other][2]:
                        owner[root(run)] = root(other)
            above = here
        areas = {}
        for run in range(len(runs)):
            areas.setdefault(root(run), []).append(runs[run])
        return list(areas.values())

    def touched(self) -> list[tuple]:
        """Every pad to touch: the colour right beside it, and its middle in mm on the board."""
        found = []
        for area in self.pieces(probe.TOUCH):
            across = (min(run[1] for run in area) + max(run[2] for run in area)) / 2
            down = (area[0][0] + area[-1][0] + 1) / 2
            row, first, _ = min(area, key=lambda run: run[1])
            found.append((self.pixel(first - 3, row),
                          (across - self.left) / self.scale, (down - self.top) / self.scale))
        return found

    def ring(self, place: tuple[float, float], radius: float) -> list[tuple[float, float]]:
        """The pixels on the ring round a pad, left, right, above and below it."""
        x, y = self.at(*place)
        out = radius * self.scale + probe.RING / 2
        return [(x - out, y), (x + out, y), (x, y - out), (x, y + out)]


class ProbePoints(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name) / "picture.png"

    def run_script(self, board, face, near, *marks) -> tuple[int, str]:
        """Its exit code, and what it said."""
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = probe.main([str(board), "--face", face, "--near", near, "--out", str(self.out),
                               *(word for kind, *rest in marks for word in (f"--{kind}", *rest))])
        return code, said.getvalue()

    def picture(self, board, wide, face, near, *marks) -> Picture:
        self.assertEqual(self.run_script(board, face, near, *marks)[0], 0)
        return Picture(self.out, wide)

    def assert_touched(self, picture, **places):
        """The pads marked to touch are these and no others, each to a tenth of a mm."""
        found = {COLOURS[kind]: place for kind, place in places.items()}
        seen = {ring: place for ring, *place in picture.touched()}
        self.assertEqual(seen.keys(), found.keys())
        for ring, place in found.items():
            self.assertLess(math.dist(seen[ring], place), 0.1, f"{seen[ring]} is not {place}")

    # --- positions

    def test_every_pad_is_where_kicad_plots_it(self):
        for path, plots in PLOTTED.items():
            board, compared = probe.read_board(path), 0
            for face, (copper, mask) in PLOTS.items():
                side = probe.SIDE[face]
                pads = [((pad.part, pad.number, pad.net or "",
                          *(round(value, 6) for value in pad.centre)), side in pad.bare)
                        for pad in board.pads if side in pad.copper]
                plotted = [pad for pad in flashes(Path(f"{plots}-{copper}")) if pad[0]]
                openings = {pad[3:] for pad in flashes(Path(f"{plots}-{mask}"))}
                with self.subTest(board=path.stem, face=face):
                    self.assertEqual(sorted(pad for pad, _ in pads), sorted(plotted))
                    self.assertEqual([pad for pad, bare in pads if bare],
                                     [pad for pad, _ in pads if pad[3:] in openings])
                compared += len(plotted)
            self.assertGreater(compared, 0, f"{path.stem}: nothing was compared")

    def test_the_board_without_gerbers(self):
        """These places were read with KiCad 10.0.5's own Python."""
        board = probe.read_board(REFERENCE)
        for name, place in {"U1.1": (8.25, 14.74), "U1.15": (10.015, 32.5),
                            "U1.40": (25.75, 14.74), "U2.1": (16.025, 36.975),
                            "U2.5": (17.975, 39.025)}.items():
            pad = probe.find_pad(board, name, "top")
            self.assertLess(math.dist(pad.centre, place), 1e-6, name)

    def test_the_other_way_to_name_both_outer_faces(self):
        """KiCad writes F&B.Cu for a pad that skips the inner layers of a thicker board."""
        text = FIXTURE.read_text(encoding="utf-8")
        self.assertIn('"*.Cu"', text)
        board = self.out.with_name("board.kicad_pcb")
        board.write_text(text.replace('"*.Cu"', '"F&B.Cu"'), encoding="utf-8", newline="\n")
        self.assertEqual(probe.read_board(board).pads, probe.read_board(FIXTURE).pads)

    def test_an_arc_can_be_written_from_either_end(self):
        text, swapped = re.subn(r"start (\S+ \S+)\)(\s+\(mid 139\.12132 60\.87868\)\s+\(end) "
                                r"(\S+ \S+)\)", r"start \3)\2 \1)",
                                FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(swapped, 1)
        board = self.out.with_name("board.kicad_pcb")
        board.write_text(text, encoding="utf-8", newline="\n")
        picture = self.picture(board, 40, "top", "bottom", ("red", "J1.1", "5 V"))
        self.assertEqual(picture.pixel(*picture.at(38.8, 1.2)), probe.BOARD)
        self.assertEqual(picture.pixel(*picture.at(39.6, 0.4)), probe.PAGE)

    # --- the picture

    # Where J1.1, J1.2 and J2.6 of sensor-node are in the picture, in mm from the left and
    # the top edge of the drawn board. The board is 44 x 52 mm and they are at (9, 48.5),
    # (11.54, 48.5) and (33.7, 48.5) on it; the rest is turning it round and over on paper.
    # In KiCad's own mirrored plot of the underside (kicad-cli pcb export svg --mirror) they
    # are 35, 32.46 and 10.3 mm from the left edge of the outline, as in the fifth line.
    VIEWS = {
        ("top", "bottom"): ((9, 48.5), (11.54, 48.5), (33.7, 48.5)),
        ("top", "right"): ((3.5, 9), (3.5, 11.54), (3.5, 33.7)),
        ("top", "top"): ((35, 3.5), (32.46, 3.5), (10.3, 3.5)),
        ("top", "left"): ((48.5, 35), (48.5, 32.46), (48.5, 10.3)),
        ("underside", "bottom"): ((35, 48.5), (32.46, 48.5), (10.3, 48.5)),
        ("underside", "right"): ((48.5, 9), (48.5, 11.54), (48.5, 33.7)),
        ("underside", "top"): ((9, 3.5), (11.54, 3.5), (33.7, 3.5)),
        ("underside", "left"): ((3.5, 35), (3.5, 32.46), (3.5, 10.3)),
    }
    HEADER = (("red", "J1.1", "J1 pin 1"), ("black", "J1.2", "J1 pin 2"),
              ("not", "J2.6", "wrong row"))

    def assert_view(self, face, near):
        red, black, other = self.VIEWS[face, near]
        wide = 44 if near in ("bottom", "top") else 52
        picture = self.picture(NODE, wide, face, near, *self.HEADER)
        self.assert_touched(picture, red=red, black=black)
        self.assertEqual({picture.pixel(*point) for point in picture.ring(other, 0.85)},
                         {COLOURS["not"]})

    def test_the_picture_shows_the_marked_pads_in_their_places(self):
        for face, near in self.VIEWS:
            with self.subTest(face=face, near=near):
                self.assert_view(face, near)

    def test_control_the_underside_without_mirroring_fails(self):
        real = probe.picture_position
        with mock.patch.object(probe, "picture_position",
                               lambda x, y, box, face, near: real(x, y, box, "top", near)):
            self.assert_view("top", "bottom")
            for near in ("bottom", "right", "top", "left"):
                with self.subTest(near=near), self.assertRaisesRegex(AssertionError, "is not"):
                    self.assert_view("underside", near)

    def test_turned_and_off_centre_pads(self):
        """TP1 is on the back, turned by 30 degrees. The holes of J1 are off-centre."""
        picture = self.picture(FIXTURE, 40, "underside", "bottom",
                               ("red", "TP1.1", "5 V"), ("black", "TP1.3", "signal"))
        self.assert_touched(picture, red=(33.464, 14), black=(25.786, 11.299))
        picture = self.picture(FIXTURE, 40, "top", "bottom",
                               ("red", "J1.1", "5 V"), ("black", "J1.2", "0 V"))
        self.assert_touched(picture, red=(26.7, 20), black=(30.7, 19.8))
        for hole in ((26, 20), (30, 20)):
            self.assertEqual(picture.pixel(*picture.at(*hole)), probe.PAGE)

    def test_each_face_shows_what_is_on_it(self):
        """Places on the small test board, with the colour of each from above and below."""
        marks = ("red", "J1.1", "5 V"), ("black", "J1.2", "0 V")
        top = self.picture(FIXTURE, 40, "top", "bottom", *marks)
        below = self.picture(FIXTURE, 40, "underside", "bottom", *marks)
        for what, places, colours in (
            ("the round cut-out", [(20, 4)], (probe.PAGE, probe.PAGE)),
            ("outside the rounded corners", itertools.product((0.4, 39.6), (0.4, 29.6)),
             (probe.PAGE, probe.PAGE)),
            ("inside them", itertools.product((1.2, 38.8), (1.2, 28.8)),
             (probe.BOARD, probe.BOARD)),
            ("TP2.1, covered by solder mask", [(14, 24)], (probe.COVERED, probe.BOARD)),
            ("TP2.2, on the top only", [(17, 24)], (probe.COPPER, probe.BOARD)),
            ("TP2.3, bare on the underside only", [(20.75, 24)], (probe.COVERED, probe.COPPER)),
            ("a corner of TP1.2, turned by 30 degrees", [(11.147, 12.637)],
             (probe.BOARD, probe.COPPER)),
        ):
            for x, y in places:
                with self.subTest(what=what, x=x, y=y):
                    self.assertEqual((top.pixel(*top.at(x, y)), below.pixel(*below.at(40 - x, y))),
                                     colours)

    def test_what_else_is_near_the_marks(self):
        """Seen with the right edge near: x is down, and 52 - y is across."""
        picture = self.picture(NODE, 52, "top", "right", ("red", "C1.1", "3.3 V"),
                               ("black", "C1.2", "0 V"), ("not", "C3.1", "that is C3"))
        for what, places, colour in (
            ("C3.1 is struck out", [(12.225, 43)], COLOURS["not"]),
            ("and still copper beside the stroke", [(11.975, 43.25)], probe.COPPER),
            ("no line runs over U2.3 or U2.4, which are in the way",
             itertools.product((8.205, 8.325, 8.445, 8.855, 8.975, 9.095), (36.8, 36.975, 37.15)),
             probe.COPPER),
            ("a track on this face", [(24.938, 18.722)], probe.COVERED),
            ("a track on the other face", [(33.7, 44.492)], probe.BOARD),
        ):
            for x, y in places:
                with self.subTest(what=what, x=x, y=y):
                    self.assertEqual(picture.pixel(*picture.at(52 - y, x)), colour)

    def test_neighbouring_pads_keep_their_own_colour(self):
        """Pads 1 and 2 of U2 are 0.3 mm apart, which is less than the width of one ring."""
        picture = self.picture(NODE, 44, "top", "bottom",
                               ("red", "U2.2", "pad 2"), ("black", "U2.1", "pad 1"))
        self.assert_touched(picture, black=(7.025, 36.975), red=(7.675, 36.975))
        for across, kind in ((7.275, "black"), (7.425, "red")):  # between them, near each one
            self.assertEqual(picture.pixel(*picture.at(across, 36.975)), COLOURS[kind])

    def test_a_line_is_not_cut_in_two_by_a_hole(self):
        """Seen from here the line to J2.6 crosses the mounting hole 3.5 mm from both edges."""
        picture = self.picture(NODE, 52, "underside", "left", *self.HEADER)
        self.assertEqual(picture.pixel(*picture.at(3.5, 3.5)), COLOURS["not"])
        self.assertEqual(picture.pixel(*picture.at(4.5, 3.5)), probe.PAGE)

    def test_every_mark_is_joined_to_its_own_label(self):
        """Another label for one mark changes only the tag that this mark's own line leads to."""
        places = (((9, 48.5), 0.85), ((11.54, 48.5), 0.85), ((33.7, 48.5), 0.85),  # and radius
                  ((12.225, 38), 0.4), ((33.775, 38), 0.4), ((21, 48.5), 0.85))
        marks = [("red", "J1.1", "one"), ("black", "J1.2", "two"), ("not", "J2.6", "three"),
                 ("red", "C1.1", "four"), ("black", "C2.2", "five"), ("not", "J2.1", "six")]
        before, areas = self.picture(NODE, 44, "top", "bottom", *marks), []
        for index, (kind, pad, label) in enumerate(marks):
            x, y = before.ring(*places[index])[0]
            self.assertEqual(before.pixel(x, y), COLOURS[kind], pad)
            area = next(area for area in before.pieces(COLOURS[kind])
                        if any(row == int(y) and first <= x < end for row, first, end in area))
            self.assertNotIn(area, areas, f"{pad}: its line runs into that of another mark")
            areas.append(area)
            edges = {}
            for row, first, end in area:
                edges.setdefault(row, []).extend((first, end))

            marks[index] = kind, pad, "OTHER"
            after = self.picture(NODE, 44, "top", "bottom", *marks)
            marks[index] = kind, pad, label
            changed = [(row, column) for row, (old, new) in enumerate(zip(before.rows, after.rows))
                       if old != new for column in range(before.width)
                       if old[3 * column:3 * column + 3] != new[3 * column:3 * column + 3]]
            self.assertTrue(changed, pad)
            for row, column in changed:
                self.assertTrue(row in edges and min(edges[row]) <= column < max(edges[row]), pad)

    def test_the_words_on_the_picture(self):
        """All of them, in order. H1's name is hidden in the file, and TP1 is on the back."""
        for face, other, words, *options in (
            ("top", "TP2.2", ["Top side up", "J1", "TP2"]),
            ("underside", "TP1.2", ["Underside up, turned over like a page", "TP1"]),
            ("top", "TP2.2", ["Top side up"], ("no-names",)),
        ):
            with (self.subTest(face=face, options=options),
                  mock.patch.object(probe.Canvas, "text", autospec=True) as drawn):
                self.run_script(FIXTURE, face, "bottom", *options, ("title", "Is there 5 V?"),
                                ("red", "J1.1", "J1 pin 1"), ("black", "J1.2", "J1 pin 2"),
                                ("not", other, "wrong pad"))
                self.assertEqual([call.args[3] for call in drawn.call_args_list],
                                 ["Is there 5 V?", *words, "RED probe", "J1 pin 1",
                                  "BLACK probe", "J1 pin 2", "do not touch", "wrong pad"])
                record = json.loads(self.out.with_name("picture.probes.json").read_bytes())
                self.assertIs(record["part_names"], not options)

    # --- the record

    def test_the_record_says_what_was_drawn(self):
        command = [sys.executable, str(SCRIPT), str(NODE), "--face", "underside",
                   "--near", "bottom", "--title", "3.3 V?", "--out", self.out.name,
                   "--red", "J1.1", "J1 pin 1", "--black", "J1.2", "J1 pin 2",
                   "--not", "J2.6", "wrong row"]
        files = [self.out, self.out.with_name("picture.probes.json")]
        written = []
        for _ in range(2):
            subprocess.run(command, cwd=self.out.parent, check=True, capture_output=True)
            written.append([path.read_bytes() for path in files])
        self.assertEqual(*written)  # the same request, the same bytes
        picture, record = written[0]

        def no_floats(text):
            raise AssertionError(f"{text} is a float: quantities in a record are strings")

        self.assertEqual(json.loads(record, parse_float=no_floats), {
            "schema": probe.SCHEMA,
            "versions": {"generator": "opencircuitcore/draw_probe_points.py",
                         "script": probe.VERSION},
            "board": {"name": NODE.name, "sha256": hashlib.sha256(NODE.read_bytes()).hexdigest()},
            "picture": {"name": "picture.png", "sha256": hashlib.sha256(picture).hexdigest()},
            "face": "underside", "near_edge": "bottom", "part_names": True, "title": "3.3 V?",
            "marks": [
                {"pad": "J1.1", "kind": "touch", "probe": "red", "label": "J1 pin 1",
                 "net": "+3V3", "x_mm": "9", "y_mm": "48.5"},
                {"pad": "J1.2", "kind": "touch", "probe": "black", "label": "J1 pin 2",
                 "net": "GND", "x_mm": "11.54", "y_mm": "48.5"},
                {"pad": "J2.6", "kind": "lookalike", "label": "wrong row",
                 "net": "+3V3", "x_mm": "33.7", "y_mm": "48.5"},
            ]})

    # --- refusals

    def assert_refused(self, reasons, board, face, *marks):
        code, said = self.run_script(board, face, "bottom", *marks)
        self.assertEqual((code, list(self.out.parent.glob("picture*"))), (1, []), said)
        for reason in reasons:
            self.assertIn(reason, said)

    def test_a_mark_that_cannot_be_placed_is_refused_by_name(self):
        for board, face, pad, reason in (
            (NODE, "top", "J9.1", "no parts on this board are called J9"),
            (NODE, "top", "J1.5", "J1 has no pad 5"),
            (NODE, "top", "H1.1", "H1 has no pad 1"),
            (NODE, "top", "J1", "write the part and the pad number"),
            (NODE, "underside", "C1.1", "the pad is on the top, not on the underside"),
            (FIXTURE, "top", "TP1.1", "the pad is on the underside, not on the top"),
            (FIXTURE, "top", "TP2.3", "solder mask covers the pad on the top"),
            (FIXTURE, "top", "J1.S", "2 pads share this number"),
        ):
            with self.subTest(pad=pad):
                self.assert_refused([f"{pad}: {reason}"], board, face, ("red", pad, "here"))

    def test_a_request_that_is_not_one_clear_step_is_refused(self):
        red = ("red", "J1.1", "here")
        for reasons, marks in (
            (["J9.1: no parts", "J1.5: J1 has no pad 5"],
             [("red", "J9.1", "a"), ("not", "J1.5", "b")]),
            (["J1.1: marked twice"], [red, ("black", "J1.1", "there")]),
            (["nothing to touch"], [("not", "J1.1", "here")]),
            (["7 marks"], [red, *(("not", f"J2.{pin}", "no") for pin in range(1, 7))]),
            (["too wide"], [("red", "J1.1", "much too long for one tag")]),
            (["has no ~"], [("red", "J1.1", "~3 V")]),
            (["the text is empty"], [("red", "J1.1", " ")]),
        ):
            with self.subTest(reasons=reasons):
                self.assert_refused(reasons, NODE, "top", *marks)

    def test_only_a_png_is_written(self):
        self.out = self.out.with_suffix(".jpg")
        self.assert_refused(["not a .png"], NODE, "top", ("red", "J1.1", "here"))

    def test_a_board_it_cannot_read_in_full_is_refused(self):
        """The outline is what every place is measured from, and mirrored about."""
        text, board = FIXTURE.read_text(encoding="utf-8"), self.out.with_name("board.kicad_pcb")
        side = re.search(r"\t\(gr_line\n.*?\n\t\)\n", text, re.S)[0]
        for reason, change in (
            ("the outline on Edge.Cuts is open at", text.replace(side, "")),
            ("the board has no outline", text.replace('"Edge.Cuts"', '"Dwgs.User"')),
            ("the outline has a gr_curve", text.replace("(gr_line", "(gr_curve", 1)),
            ("TP2.2: 2 parts on this board are called TP2", text.replace('"TP1"', '"TP2"')),
            ("has no Reference property", text.replace('"Reference"', '"Other"', 1)),
            ("cannot be read as a KiCad board", text[:-20]),
            ("is not a KiCad board file", "(kicad_sch)\n"),
            ("has CRLF line endings", text.replace("\n", "\r\n")),
        ):
            self.assertNotEqual(change, text)
            board.write_bytes(change.encode())
            with self.subTest(reason=reason):
                self.assert_refused([reason], board, "top", ("red", "TP2.2", "here"))


if __name__ == "__main__":
    unittest.main()
