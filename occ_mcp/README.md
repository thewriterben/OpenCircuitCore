# occ_mcp — MCP surface

Lets an agent inspect and verify designs, and draw pictures of them, without being able to damage one.

## Install and register

```
pip install -r occ_mcp/requirements.txt
claude mcp add opencircuitcore --scope user -e OCC_PICTURES=<folder> -- python <abs-path>/occ_mcp/server.py
```

Use the **absolute path**, not `python -m occ_mcp.server`: `-m` resolves against the client's working directory, so a module-style registration works from this repo and fails from anywhere else. Found by registering it that way and watching it fail.

The settings are environment variables:

| Setting | Does |
|---|---|
| `KICAD_CLI` | Overrides kicad-cli discovery |
| `OCC_PICTURES` | The folder for the pictures of `draw_probe_points`. There is no default: without it that tool refuses |
| `OCC_BOARDS` | Optional. A folder with boards of your own, for `draw_probe_points` only: one folder per board, named as you call the board, with one `.kicad_pcb` in it |

A board file with CRLF line endings is refused. `scripts/lf.py` converts a file in place, so run it on a copy.

## Tools

| Tool | Does |
|---|---|
| `list_boards` | Boards with outline, components, nets, and last check results |
| `get_bom` | BOM lines, each carrying the OpenPartsCore id it resolved to |
| `get_provenance` | Sources, upstream netlist, outputs, checks, KiCad version, commit |
| `list_fab_profiles` | Manufacturer capabilities **with their citations** |
| `verify` | Runs ERC and DRC, returns the counts. Refuses when KiCad could not do a check, with what KiCad said |
| `draw_probe_points` | Draws one face of a board and marks the pads a meter probe touches. Refuses a mark whose pad is on another net than the mark says |

Every tool that takes a board takes its name, never a path. `list_boards` gives the names of the boards in this repository.

## What is deliberately missing

**Nothing regenerates a design** — no build tool, no fab export, no profile application. See ADR-0005.

The short version: this repo's writes are not content-addressed artifacts, they are design files a human also edits. A person routes a board for an evening; an agent calls `regenerate` for an unrelated reason; the routing is gone, with no undo. Building stays a person's action at the CLI until there is something that can tell "regenerate a file nobody touched" from "regenerate over a human's work".

`verify` executes because its only writes are regenerable check reports and it cannot alter a design. Note that a correct unrouted board reports **0 violations with a non-zero unconnected count** — that is a true statement about an unrouted board, not a failure.

`verify` cannot see everything that goes wrong. KiCad says nothing when it cannot read a file that belongs to the one it checks: the rules (`.kicad_dru`), the project settings (`.kicad_pro`) or a sheet. It checks without what it could not read and ends as if all were well. Measured with KiCad 10.0.5 on a copy of `sensor-node`: a rule that asks for 3 mm of clearance gives over 400 violations, and none once the last bracket of the rules file is missing.

`draw_probe_points` executes because a picture is not a design (ADR-0007). It takes a board's name and no path, and it writes the picture and its record into `OCC_PICTURES`, under names made from their content and never over another file. It deletes nothing, so that folder grows until a person empties it.

## SDK note

Written against MCP Python SDK **2.x** (`MCPServer`; `mcp.server.fastmcp` no longer exists). Package named `occ_mcp` so it cannot shadow the SDK.

From SDK 2.1 on, the text of an exception reaches the caller only when it is a `ToolError`. Every tool here that refuses raises one. Any other exception is a fault: the caller reads only which tool failed, and the rest is in the server's log.
