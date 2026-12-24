"""When a tool of the MCP server refuses, its reason has to reach the caller.

    python -m unittest discover -s tests

`get_provenance`, for one, names the command that makes a missing record (ADR-0005), and that
is no help in the server's log. SDK 2.0 passes on the text of any exception, and from 2.1 on
only a ToolError's. So every refusal is tried twice. The tool has to raise a ToolError, which
shows the fault with every SDK, and a caller has to read the reason.

This needs the MCP SDK: pip install -r occ_mcp/requirements.txt. Without it the tests are
skipped, except in CI. There a skipped test would look like a passed one.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from mcp import Client
except ImportError:
    if os.environ.get("CI"):
        raise
    Client = None

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "occ_mcp"))


@unittest.skipUnless(Client, "needs the MCP SDK: occ_mcp/requirements.txt")
class Refusals(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.boards = boards = Path(folder.name) / "boards"
        boards.mkdir()
        # One file each: `verify` runs KiCad once for a schematic and once for a board.
        for name, file in (("a-schematic", "a.kicad_sch"), ("a-board", "a.kicad_pcb")):
            (boards / name).mkdir()
            (boards / name / file).touch()
        (boards / "empty").mkdir()
        (boards / "README.md").touch()  # a file is not a board
        self.no_kicad = str(boards / "no-such-program")
        for change in (mock.patch.object(server, "BOARDS", boards),
                       mock.patch.dict(os.environ, {"KICAD_CLI": self.no_kicad})):
            change.start()
            self.addCleanup(change.stop)

    def assert_refused(self, tool, board, reason):
        async def call():
            async with Client(self.server.server) as client:
                return await client.call_tool(tool, {"board": board})

        with self.subTest(tool=tool, board=board, seen_by="the server"):
            with self.assertRaises(self.server.ToolError) as refused:
                getattr(self.server, tool)(board)
            self.assertIn(reason, str(refused.exception))
        with self.subTest(tool=tool, board=board, seen_by="the caller"):
            answer = asyncio.run(call())
            self.assertTrue(answer.is_error, answer)
            self.assertIn(reason, answer.content[0].text)

    def kicad_ends(self, code, board, out=b"", err=b""):
        """A real program stands in for KiCad: Python, which the server starts in the board's
        folder. There it runs the file that is named like KiCad's command, `sch` or `pcb`."""
        command = {"a-schematic": "sch", "a-board": "pcb"}[board]
        (self.boards / board / command).write_text(
            "import sys\n"
            f"sys.stdout.buffer.write({out!r})\n"
            f"sys.stderr.buffer.write({err!r})\n"
            f"sys.exit({code})\n", encoding="utf-8")
        os.environ["KICAD_CLI"] = sys.executable

    def test_the_board_is_not_known(self):
        for tool in ("get_bom", "get_provenance", "verify"):
            self.assert_refused(
                tool, "mine", "unknown board 'mine'. Known: a-board, a-schematic, empty")

    def test_a_board_is_a_name_never_a_path(self):
        """A path would read, and let KiCad write, wherever the server can (ADR-0007)."""
        outside = self.boards.parent / "outside"
        outside.mkdir()
        (outside / "a.kicad_pcb").touch()
        (outside / "a-bom.csv").write_text("ref,opc_id\nR1,\n", encoding="utf-8")
        (outside.parent / "outside.provenance.json").write_text("{}", encoding="utf-8")
        for name in ("", ".", "..", "../outside", str(outside), outside.as_posix(),
                     "./a-board", "a-board/", "A-Board"):
            for tool in ("get_bom", "get_provenance", "verify"):
                self.assert_refused(
                    tool, name, f"unknown board '{name}'. Known: a-board, a-schematic, empty")

    def test_the_board_has_nothing_to_show_or_check(self):
        self.assert_refused("get_bom", "empty", "no BOM csv in empty; generate one first")
        self.assert_refused("get_provenance", "empty",
                            "Run scripts/emit_provenance.py boards/empty")
        self.assert_refused("verify", "empty", "no schematic or board files in empty")

    def test_kicad_is_not_installed(self):
        del os.environ["KICAD_CLI"]
        with mock.patch.object(Path, "exists", return_value=False):
            self.assert_refused("verify", "a-board", "kicad-cli not found; set KICAD_CLI")

    def test_kicad_does_not_start(self):
        for board in ("a-schematic", "a-board"):
            self.assert_refused("verify", board, f"{self.no_kicad} failed: ")

    def test_kicad_does_not_finish_in_time(self):
        late = subprocess.TimeoutExpired("kicad-cli", 300)
        for board in ("a-schematic", "a-board"):
            with mock.patch.object(subprocess, "run", side_effect=late) as run:
                self.assert_refused("verify", board, "timed out after 300 seconds")
                self.assertGreater(run.call_args.kwargs["timeout"], 0)

    # The words and the exit codes 3 and 4 are KiCad 10.0's own, measured on such files.

    def test_kicad_cannot_read_the_file(self):
        """An answer without counts would look like a file without faults."""
        for board, file, said in (
                ("a-schematic", "a.kicad_sch", "Failed to load schematic"),
                ("a-board", "a.kicad_pcb", "Failed to load board: Unexpected ''end of input'' "
                                           "in 'a.kicad_pcb', line 1, offset 1.")):
            self.kicad_ends(3, board, err=said.encode())
            self.assert_refused("verify", board, f"exit code 3 on {file}. It said: {said}")

    def test_kicad_cannot_save_its_report(self):
        self.kicad_ends(4, "a-board", out=b"Found 25 violations\nFound 0 unconnected items\n",
                        err=b"Unable to save DRC report to drc-report.txt\n")
        self.assert_refused(
            "verify", "a-board", "exit code 4 on a.kicad_pcb. It said: Found 25 violations; "
            "Found 0 unconnected items; Unable to save DRC report to drc-report.txt")

    def test_kicad_ends_without_a_word(self):
        self.kicad_ends(139, "a-board")  # as after a crash
        self.assert_refused("verify", "a-board", "exit code 139 on a.kicad_pcb. It said: nothing")

    def test_kicad_names_a_file_in_utf_8(self):
        said = ("Failed to load board: Unknown token '(' in 'kırık-ñ-日.kicad_pcb', "
                "line 4268, offset 1.")
        self.kicad_ends(3, "a-board", err=said.encode())
        self.assert_refused("verify", "a-board", said)

    def test_the_system_gives_a_reason_in_another_encoding(self):
        """What the system adds, such as "Access is denied", need not be in UTF-8."""
        self.kicad_ends(4, "a-board", err=b"can't open 'drc-report.txt' (Acc\xe8s refus\xe9)")
        self.assert_refused(
            "verify", "a-board", "can't open 'drc-report.txt' (Acc\ufffds refus\ufffd)")

    def test_one_failed_check_refuses_the_whole_answer(self):
        (self.boards / "a-schematic" / "a.kicad_pcb").touch()
        self.kicad_ends(0, "a-schematic", out=b"Found 0 violations\n")
        (self.boards / "a-schematic" / "pcb").write_text("raise SystemExit(3)\n", encoding="utf-8")
        self.assert_refused("verify", "a-schematic", "exit code 3 on a.kicad_pcb")

    def test_violations_are_an_answer_not_a_refusal(self):
        for board, kind, file, said in (
                ("a-schematic", "erc", "a.kicad_sch",
                 ["Found 2 violations", "Saved ERC Report to erc-report.txt"]),
                ("a-board", "drc", "a.kicad_pcb",
                 ["Found 25 violations", "Found 10 unconnected items",
                  "Saved DRC Report to drc-report.txt"])):
            self.kicad_ends(0, board, out="\n".join(said).encode())
            with self.subTest(board=board):
                self.assertEqual(
                    self.server.verify(board),
                    {"board": board, "checks": [{"kind": kind, "file": file, "stdout": said}]})


if __name__ == "__main__":
    unittest.main()
