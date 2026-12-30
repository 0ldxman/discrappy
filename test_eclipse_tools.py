import os
import unittest
from unittest.mock import patch, AsyncMock
from datetime import datetime, timezone

import mcp_server
import discord_rest

GUILD = "100"
CHANNEL = "200"
OTHER = "300"
MID = "500"

def message(id="500", channel=CHANNEL):
    return {"id": id, "channel_id": channel, "content": "Синдикат",
            "timestamp": "2021-01-01T00:00:00+00:00",
            "author": {"id": "900", "username": "player"},
            "embeds": [{"author":{"name":"Цезарь"},"description":"Реплика"}],
            "attachments": [{"id":"11","filename":"map.png","url":"https://cdn.discordapp.com/map.png"}]}

class ReaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"ECLIPSE_DISCORD_TOKEN":"fake-token",
            "ECLIPSE_GUILD_IDS":GUILD,"HTTP_PROXY":"","HTTPS_PROXY":"","ALL_PROXY":"","http_proxy":"","https_proxy":"","all_proxy":""}, clear=False)
        self.env.start()
        self.api = AsyncMock(side_effect=self.fake_api)
        self.mock = patch.object(discord_rest, "_get", self.api)
        self.mock.start()

    async def asyncTearDown(self):
        self.mock.stop()
        self.env.stop()

    async def fake_api(self, client, token, path, **params):
        if path == "/users/@me/guilds":
            return [{"id": GUILD,"name":"Eclipse"},{"id":"999","name":"Other"}]
        if path == f"/channels/{CHANNEL}":
            return {"id":CHANNEL,"guild_id":GUILD,"type":0,"name":"rp"}
        if path == f"/channels/{OTHER}":
            return {"id":OTHER,"guild_id":"999","type":0,"name":"private"}
        if path == f"/guilds/{GUILD}/channels":
            return [{"id":"201","type":4,"name":"category"},
                    {"id":CHANNEL,"type":0,"name":"rp","parent_id":"201"}]
        if path == f"/guilds/{GUILD}/threads/active":
            return {"threads":[{"id":"202","type":11,"parent_id":CHANNEL,"name":"scene"}]}
        if path == f"/channels/{CHANNEL}/threads/archived/public":
            return {"threads":[{"id":"203","type":11,"parent_id":CHANNEL,"name":"old",
                                 "thread_metadata":{"archived":True,"archive_timestamp":"2021-01-01T00:00:00Z"}}],
                    "has_more":True}
        if path == f"/guilds/{GUILD}/messages/search":
            return {"total_results":50,"messages":[[message()]],"doing_deep_historical_index":False}
        if path == f"/channels/{CHANNEL}/messages":
            return [message("502"),message("501")] if params.get("limit") != 1 else [message()]
        if path == f"/channels/{CHANNEL}/messages/{MID}":
            return message()
        if path == f"/channels/{CHANNEL}/messages/pins":
            return {"items":[{"pinned_at":"2021-01-01T00:00:00Z","message":message()}],"has_more":False}
        raise AssertionError(path)

    async def test_guild_scope(self):
        result = await mcp_server.list_servers()
        self.assertEqual([x["id"] for x in result["items"]],[GUILD])

    async def test_denies_other_guild_before_reading_messages(self):
        with self.assertRaises((ValueError, PermissionError)):
            await mcp_server.read_history(OTHER)
        self.assertFalse(any("/messages" in call.args[2] for call in self.api.call_args_list))

    async def test_channels_include_categories_and_threads(self):
        result = await mcp_server.list_channels(GUILD)
        self.assertEqual({x["id"] for x in result["items"]},{"201","200","202"})

    async def test_archived_threads_cursor(self):
        result = await mcp_server.list_archived_threads(CHANNEL)
        self.assertEqual(result["items"][0]["id"], "203")
        self.assertEqual(result["next_before"], "2021-01-01T00:00:00Z")

    async def test_native_search_and_source(self):
        result = await mcp_server.search_messages(GUILD, query="Синдикат")
        self.assertEqual(result["items"][0]["url"],"https://discord.com/channels/100/200/500")
        self.assertEqual(result["items"][0]["embeds"][0]["description"],"Реплика")
        self.assertEqual(result["next_offset"],25)
        self.assertTrue(any(c.args[2].endswith("/messages/search") and c.kwargs["content"]=="Синдикат" for c in self.api.call_args_list))

    async def test_read_history_chronological_page(self):
        result = await mcp_server.read_history(CHANNEL,limit=2)
        self.assertEqual([x["id"] for x in result["items"]],["501","502"])
        self.assertEqual(result["next_after_id"],"502")

    async def test_channel_includes_first_and_last(self):
        result = await mcp_server.channel_info(CHANNEL)
        self.assertEqual(result["first_message"]["id"],MID)
        self.assertEqual(result["last_message"]["id"],MID)

    async def test_context_and_pin(self):
        result = await mcp_server.message_context(CHANNEL,MID)
        self.assertEqual([x["id"] for x in result["items"]],["501","502"])
        pins = await mcp_server.pinned_messages(CHANNEL)
        self.assertEqual(pins["items"][0]["message"]["id"],MID)

    async def test_get_message_link(self):
        result = await mcp_server.get_message(link="https://discord.com/channels/100/200/500")
        self.assertEqual(result["id"],MID)
        self.assertEqual(result["attachments"][0]["filename"],"map.png")

    async def test_search_index_pending_not_empty(self):
        self.api.side_effect = None
        self.api.return_value = {"code":110000,"retry_after":2,"documents_indexed":0}
        result = await mcp_server.search_messages(GUILD, query="Синдикат")
        self.assertEqual(result["status"],"index_pending")
        self.assertEqual(result["retry_after"],2)

if __name__ == "__main__":
    unittest.main()
