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
        boards = Path(folder.name)
        # One file each: `verify` runs KiCad once for a schematic and once for a board.
        for name, file in (("a-schematic", "a.kicad_sch"), ("a-board", "a.kicad_pcb")):
            (boards / name).mkdir()
            (boards / name / file).touch()
        (boards / "empty").mkdir()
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

    def test_the_board_is_not_known(self):
        for tool in ("get_bom", "get_provenance", "verify"):
            self.assert_refused(
                tool, "mine", "unknown board 'mine'. Known: a-board, a-schematic, empty")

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
            with mock.patch.object(subprocess, "run", side_effect=late):
                self.assert_refused("verify", board, "timed out after 300 seconds")


if __name__ == "__main__":
    unittest.main()
