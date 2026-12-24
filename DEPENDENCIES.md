# Dependencies

| Dependency | Version | License | Role | Containment |
|---|---|---|---|---|
| KiCad | pin major `10.x` (verified 10.0.5) | GPLv3 | Schematic capture, ERC, layout, DRC, libraries, all outputs | **external process only — never linked** (ADR-0002) |
| MCP Python SDK | `>=2.0,<3` (verified 2.0.0 and 2.1.1; CI installs the newest 2.x) | MIT | The MCP server in `occ_mcp/`, and the tests that call it | `occ_mcp/server.py` and those tests only; the scripts stay standard library |
| OpenPartsCore | schema v0 | Apache-2.0 | Part ids, footprint/symbol/datasheet links | data dependency |

Dropped: **atopile** (ADR-0003). Its CLI is maintenance-only, 0.16+ moved to a hosted browser workspace, and the last CLI release (0.15.8) pins Python 3.14 with a `zstd` dependency that has no cp314 wheel — it will not install without MSVC C++ Build Tools.

Watch list (not dependencies): **tscircuit** (MIT) — actively developed React/TS authoring; ERC/DRC incomplete as of 2026-08, so KiCad would remain the verification substrate. Revisit if its verification matures.
