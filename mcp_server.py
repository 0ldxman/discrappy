"""Eclipse Protocol Companion — безопасная проверка MCP-соединения.

Эта версия возвращает только тестовые данные. Она не читает Discord,
SQLite, конфигурацию Discrappy и не требует токенов или OpenAI API.
"""

import os

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

mcp = FastMCP(
    "Eclipse Protocol Companion",
    instructions="Проверочная версия. Не имеет доступа к архиву Discord.",
    host=os.getenv("MCP_HOST", "0.0.0.0"),
    port=int(os.getenv("MCP_PORT", "8001")),
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
)


@mcp.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def eclipse_ping() -> dict[str, str | bool]:
    """Проверить, доступен ли MCP-сервис. Возвращает тестовый маркер."""
    return {
        "status": "ok",
        "mode": "demo",
        "archive_connected": False,
        "marker": "ECLIPSE-MCP-READY-0.1",
    }


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
