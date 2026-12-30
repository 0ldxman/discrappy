import asyncio
import httpx
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class PilotMCPTest(unittest.TestCase):
    def test_only_demo_tool_is_available_over_http(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, MCP_HOST='127.0.0.1', MCP_PORT=str(port))
        proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name('mcp_server.py'))], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail(f'MCP server failed to start: {proc.stderr.read().decode()}')
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                self.fail('MCP server did not start')

            async def check():
                async with httpx.AsyncClient(trust_env=False) as http:
                    async with streamable_http_client(f'http://127.0.0.1:{port}/mcp', http_client=http) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            tools = await session.list_tools()
                            self.assertEqual([tool.name for tool in tools.tools], ['eclipse_ping'])
                            result = await session.call_tool('eclipse_ping', {})
                            self.assertFalse(result.isError)
                            self.assertEqual(result.structuredContent, {'status': 'ok', 'mode': 'demo', 'archive_connected': False, 'marker': 'ECLIPSE-MCP-READY-0.1'})
            asyncio.run(check())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stderr.close()


if __name__ == '__main__':
    unittest.main()
