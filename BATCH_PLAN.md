# Compact archive reading plan
- Add tests against a real temporary copy of the existing research SQLite schema, including >200 rows, adaptive byte/character budget, exact text, media, reply references, author variants, final cursor, oversized item, checkpoint preservation and session/guild isolation. Observe failure.
- Add research_batch.py with read-only research_batch and research_message_details, using existing db/session/store contract. Register in mcp_server.py, mark live 0.7, keep old research_messages unchanged.
- Verify protected HTTP MCP transport and tools/list; run complete unit suite incl Ladybug and OAuth; benchmark synthetic 2,832-message archive for size and query count.
- Ship only changed/new source files, verification/tests and deployment notes. No database or compose migration.
