# Source scan implementation
1. Test snapshot selection, skip newer, ordinary and archive paging, resume, duplicate suppression, errors and guild denial with fixture Discord API.
2. Implement scan_tools.py SQLite store, stable work queue, atomic page commits, expiring exclusive job lease, read-only result pagination and retry operation.
3. Register authenticated scan tools in mcp_server.py, verify old research and chronology unchanged.
4. Verify package overlay and install docs; no new dependencies, ports or volumes.
