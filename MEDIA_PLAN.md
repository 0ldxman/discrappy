# MCP 0.9 Implementation Plan
1. OAuth: test independent sessions, reload from persistent SQLite, refresh rotation, revoke and config change; implement hashed token pairs with transaction, per-family revoke, idle refresh expiry; verify old HTTP contract.
2. Media: tests for indexed metadata, dedup and source filters, safe CDN resolution, cache/size quota, preview crop, extraction and review, queue recovery. Implement private database and bounded file processing; use same research archive, new tables only in separate media DB.
3. Register native unstructured image tool + structured others; attach one media worker to server lifespan, retain old engine. Test protected HTTP response including real ImageContent, unauthorized denied.
4. Add Dockerfile dependencies, installation instructions and ZIP. Verify all tests and inspect package; no production deployment until Blake pulls/installs.
