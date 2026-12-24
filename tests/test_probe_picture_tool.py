"""What is different when an assistant asks for a probe picture, and not a person at a prompt.

    python -m unittest discover -s tests

The picture itself is held to account in test_draw_probe_points.py. Here it is which boards
can be named, whether a wrong net is noticed, and what the call may write (ADR-0007).

Three tests use the real server, so they need the MCP SDK that it needs: pip install -r
occ_mcp/requirements.txt. Without the SDK they are skipped, except in CI. There a skipped test
would look like a passed one, so the import has to work.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:
    if os.environ.get("CI"):
        raise
    ClientSession = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "occ_mcp"))

import probe_pictures as tool  # noqa: E402

NODE = ROOT / "boards/sensor-node/sensor-node.kicad_pcb"
WINDOWS = NODE.read_bytes().replace(b"\n", b"\r\n")  # the script exits on this one
# Black first: the script takes its marks sorted by kind, so the tool has to sort them.
MARKS = [{"pad": "J1.2", "net": "GND", "label": "minus", "kind": "black"},
         {"pad": "J1.1", "net": "+3V3", "label": "plus", "kind": "red"},
         {"pad": "J2.6", "net": "+3V3", "label": "wrong row", "kind": "lookalike"}]


class ProbePictureTool(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pictures, self.own = Path(folder.name) / "pictures", Path(folder.name) / "own"
        self.pictures.mkdir()
        self.own.mkdir()
        settings = mock.patch.dict(
            os.environ, {"OCC_PICTURES": str(self.pictures), "OCC_BOARDS": str(self.own)})
        settings.start()
        self.addCleanup(settings.stop)

    def own_board(self, name, data=NODE.read_bytes(), file="board.kicad_pcb"):
        (self.own / name).mkdir(exist_ok=True)
        (self.own / name / file).write_bytes(data)

    def draw(self, board="sensor-node", marks=MARKS, **more) -> dict:
        return tool.draw_probe_points(board, "underside", "bottom",
                                      [tool.Mark(**mark) for mark in marks], **more)

    def written(self) -> dict:
        return {path.name: path.read_bytes() if path.is_file() else "no file"
                for path in self.pictures.iterdir()}

    def assert_refused(self, *reasons, **request):
        """An ordinary error, since a SystemExit would end the server. And nothing written."""
        before = self.written()
        with self.assertRaises(ValueError) as refused:
            self.draw(**request)
        for reason in reasons:
            self.assertIn(reason, str(refused.exception))
        self.assertEqual(self.written(), before)

    # --- which boards

    def test_a_board_is_a_name_and_not_a_path(self):
        for name in ("", ".", "..", "../fab-profiles", "../boards/sensor-node", "./sensor-node",
                     "sensor-node/", "Sensor-Node", str(NODE.parent), NODE.parent.as_posix()):
            with self.subTest(name=name):
                self.assert_refused(f"unknown board {name!r}", "sensor-breakout", board=name)

    def test_a_board_of_your_own(self):
        self.own_board("robot")
        self.assertEqual(self.draw("robot")["record"]["board"], {
            "name": "board.kicad_pcb", "sha256": hashlib.sha256(NODE.read_bytes()).hexdigest()})
        self.assert_refused("unknown board 'robo'", "robot", board="robo")

        (self.own / "notes.txt").touch()
        self.assert_refused("unknown board 'notes.txt'", board="notes.txt")
        (self.own / "empty").mkdir()
        self.assert_refused("empty has 0 .kicad_pcb files", board="empty")
        self.own_board("robot", file="older.kicad_pcb")
        self.assert_refused("robot has 2 .kicad_pcb files", board="robot")
        self.own_board("sensor-node")
        self.assert_refused("two boards are called sensor-node", board="sensor-node")

    def test_a_folder_that_is_not_there_is_refused_and_not_made(self):
        new = self.pictures.parent / "new"
        for setting, value, reason in (("OCC_PICTURES", "", "OCC_PICTURES is not set"),
                                       ("OCC_PICTURES", str(new), f"OCC_PICTURES is {new}"),
                                       ("OCC_BOARDS", str(new), f"OCC_BOARDS is {new}")):
            with self.subTest(reason=reason), mock.patch.dict(os.environ, {setting: value}):
                self.assert_refused(reason)
                self.assertFalse(new.exists())

    def test_a_relative_folder_still_gives_a_full_path(self):
        """The assistant that reads the path is not in the server's working directory."""
        with (mock.patch.dict(os.environ, {"OCC_PICTURES": "pictures"}),
              contextlib.chdir(self.pictures.parent)):
            self.assertEqual(Path(self.draw()["picture"]).parent, self.pictures)

    def test_without_a_folder_of_your_own_only_the_boards_here_count(self):
        self.own_board("robot")
        with mock.patch.dict(os.environ, {"OCC_BOARDS": ""}), contextlib.chdir(self.own):
            self.assert_refused("unknown board 'robot'", board="robot")
            self.draw()

    # --- the right pad

    def test_a_mark_on_another_net_is_refused_and_the_net_named(self):
        said = 'is on net "{}" in the board file, and the mark says "{}"'
        self.assert_refused(
            "J1.2 " + said.format("GND", "+3V3"), "J1.1 " + said.format("+3V3", "GND"),
            "J2.6 " + said.format("+3V3", ""),
            marks=[{**mark, "net": net} for mark, net in zip(MARKS, ("+3V3", "GND", ""))])

    def test_how_a_net_may_be_spelled(self):
        same = (("3V3", "+3V3"), ("+3V3", "3V3"), ("gnd", "GND"), ("EN", " EN"),
                ("SDA/MOSI", "SDA{slash}MOSI"), ("+", "+"), ("", ""))
        other = (("3.3V", "+3V3"), ("5V", "Motor_5V"), ("12V", "-12V"), ("USB_D", "USB_D+"),
                 ("OUT", "/left/OUT"), ("", "GND"), ("GND", ""), ("", "+"))
        for said, real in same + other:
            with self.subTest(said=said, real=real):
                self.assertEqual(tool.same_net(said, real), (said, real) in same)

    def test_another_spelling_gives_the_same_picture_and_record(self):
        spelled = self.draw(marks=[{**mark, "net": net}
                                   for mark, net in zip(MARKS, ("gnd", "3V3", " +3v3 "))])
        self.assertEqual({mark["net"] for mark in spelled["record"]["marks"]}, {"GND", "+3V3"})
        self.assertEqual(spelled, self.draw())

    def test_a_pad_on_no_net(self):
        """No board here has one next to pads with nets: all of this board's are without."""
        def draw(net):
            return tool.draw_probe_points("reference-esp32s3", "top", "bottom",
                                          [tool.Mark("U1.1", net, "here", "red")])
        self.assertIsNone(draw("")["record"]["marks"][0]["net"])
        with self.assertRaisesRegex(ValueError, 'U1.1 is on net "" .* says "GND"'):
            draw("GND")

    def test_what_the_script_refuses_is_refused(self):
        self.own_board("windows", WINDOWS)
        self.own_board("half", NODE.read_bytes()[:-20])
        for reason, request in (
            ("has CRLF line endings", {"board": "windows"}),
            ("cannot be read as a KiCad board", {"board": "half"}),
            ("J1.5: J1 has no pad 5", {"marks": [{**MARKS[0], "pad": "J1.5"}]}),
            ("nothing to touch", {"marks": MARKS[2:]}),
            ("title: ", {"title": "~"}),
        ):
            with self.subTest(reason=reason):
                self.assert_refused("No picture was drawn.", reason, **request)

    # --- the files

    def test_the_files_are_named_after_what_is_in_them(self):
        answer, files = self.draw(), self.written()
        for name, data in files.items():
            self.assertEqual(name[:23], "probes-" + hashlib.sha256(data).hexdigest()[:16])
        self.assertEqual({name[23:] for name in files}, {".png", ".probes.json"})
        picture = Path(answer["picture"])
        self.assertEqual(picture.parent, self.pictures)
        self.assertEqual(hashlib.sha256(files.pop(picture.name)).hexdigest(), answer["sha256"])
        self.assertEqual([json.loads(data) for data in files.values()], [answer["record"]])
        self.assertEqual(answer["record"]["picture"],
                         {"name": picture.name, "sha256": answer["sha256"]})

    def test_the_same_call_again_changes_nothing(self):
        answer, files = self.draw(), self.written()
        self.assertEqual((self.draw(), self.written()), (answer, files))

    def test_something_else_under_the_name_is_never_replaced(self):
        self.draw()
        elsewhere = self.pictures.parent / "elsewhere"
        for name in self.written():  # the picture and the record, each time the other is missing
            for kind, put in (("a file", lambda path: path.write_bytes(b"something else")),
                              ("a folder", Path.mkdir),
                              ("a link to nothing", lambda path: path.symlink_to(elsewhere))):
                with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as folder:
                    self.pictures = Path(folder)
                    try:
                        put(self.pictures / name)
                    except OSError as error:
                        self.skipTest(f"{kind} cannot be made here: {error}")
                    with mock.patch.dict(os.environ, {"OCC_PICTURES": folder}):
                        self.assert_refused(f"{name} is there already and is something else")
                    self.assertFalse(elsewhere.exists())

    def test_a_file_that_appears_at_the_last_moment_is_not_replaced(self):
        name = Path(self.draw()["picture"]).name
        (self.pictures / name).write_bytes(b"something else")
        with mock.patch("os.path.lexists", return_value=False), self.assertRaises(FileExistsError):
            self.draw()
        self.assertEqual(self.written()[name], b"something else")

    def test_two_boards_with_one_picture_have_a_record_each(self):
        self.own_board("longer", NODE.read_bytes() + b"\n")
        first, second = self.draw(), self.draw("longer")
        self.assertEqual(first["picture"], second["picture"])
        self.assertNotEqual(first["record"], second["record"])
        self.assertEqual(len(self.written()), 3)

    # --- the server

    async def ask(self, *requests) -> list[tuple[bool, str]]:
        """What the server answers when a client starts it from some other folder."""
        server = StdioServerParameters(
            command=sys.executable, args=["-B", str(ROOT / "occ_mcp/server.py")],
            env=dict(os.environ), cwd=self.pictures.parent)
        answers = []
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            for request in requests:
                call = session.call_tool("draw_probe_points", request)
                answer = await asyncio.wait_for(call, 60)
                answers.append((bool(answer.is_error), answer.content[0].text))
        return answers

    @unittest.skipUnless(ClientSession, "needs the MCP SDK: occ_mcp/requirements.txt")
    def test_a_real_call_gives_the_picture_the_script_gives(self):
        out = self.pictures.parent / "step.png"
        subprocess.run([sys.executable, "-B", ROOT / "scripts/draw_probe_points.py", NODE,
                        "--face", "underside", "--near", "left", "--red", "J1.1", "plus",
                        "--black", "J1.2", "minus", "--not", "J2.6", "wrong row",
                        "--title", "Step 3", "--no-names", "--out", out],
                       check=True, capture_output=True)
        by_script = json.loads(out.with_suffix(".probes.json").read_bytes())

        self.own_board("windows", WINDOWS)
        request = {"board": "sensor-node", "face": "underside", "near": "left", "marks": MARKS}
        windows, wrong, right = asyncio.run(self.ask(
            {**request, "board": "windows"},  # would end the server, if the exit got through
            {**request, "marks": [{**MARKS[0], "net": "+3V3"}]},
            {**request, "title": "Step 3", "part_names": False}))
        self.assertTrue(windows[0] and "has CRLF line endings" in windows[1], windows)
        self.assertTrue(wrong[0] and 'J1.2 is on net "GND"' in wrong[1], wrong)
        self.assertFalse(right[0], right)

        answer = json.loads(right[1])
        picture = Path(answer["picture"])
        self.assertEqual(picture.read_bytes(), out.read_bytes())
        by_script["picture"]["name"] = picture.name  # the one thing the two may differ in
        self.assertEqual(answer["record"], by_script)
        self.assertEqual(len(self.written()), 2)

    @unittest.skipUnless(ClientSession, "needs the MCP SDK: occ_mcp/requirements.txt")
    def test_the_reason_for_a_refusal_is_passed_on(self):
        """SDK 2.0 passes on the text of any exception, and from 2.1 on only a ToolError's."""
        import server
        for reason in (ValueError("on another net"), OSError(28, "No space left on device")):
            with (self.subTest(reason=reason), self.assertRaises(server.ToolError) as refused,
                  mock.patch.object(tool, "draw_probe_points", side_effect=reason)):
                server.draw_probe_points()
            self.assertEqual(str(refused.exception), str(reason))

    @unittest.skipUnless(ClientSession, "needs the MCP SDK: occ_mcp/requirements.txt")
    def test_the_server_can_be_started_as_a_module_too(self):
        subprocess.run([sys.executable, "-B", "-c", "import occ_mcp.server"], cwd=ROOT, check=True)


if __name__ == "__main__":
    unittest.main()
