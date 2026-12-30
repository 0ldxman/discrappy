# Eclipse Research 0.1 Implementation Plan

**Goal:** persistent event dossier with source windows, anchors, resumable collection and draft evidence-linked findings.
**Architecture:** research_db.py owns SQLite; research_tools.py uses existing verified reader and exposes bounded tools; mcp_server.py registers tools behind existing OAuth. 
**Tech Stack:** Python 3.12, SQLite, FastMCP; offline unittest.
**Spec:** DESIGN.md

- [x] Tests: overlapping windows, dedup and sorted cross-channel history, pagination and restart, anchors, checkpoints, invalid evidence, guild mismatch and authorization. Run red.
- [x] Implement local schema and DB operations; research tools collect explicit pages with checkpoint transaction and verify returned data. 
- [x] Register in current server and authenticate real MCP test via ASGI OAuth.
- [x] Run complete previous + new tests; package incremental files, installation and live test instructions.

Review focus: window dates normalized in UTC; concurrent/repeated collection cannot regress cursor; partial collections distinguish completed windows; unauthorized data rejected at all entry points; snapshots immutable and findings draft.
