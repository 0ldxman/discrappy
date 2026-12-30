import os
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from datetime import datetime, timezone

import discord_reader as reader
import mcp_server

def sid(iso):
    return str(reader.date_id(iso)+1)
G="100"; A="200"; B="201"; OTHER="202"
START="2019-12-01T00:00:00+00:00"; END="2020-01-25T00:00:00+00:00"
FIRST=sid("2019-12-06T00:00:00+00:00")
LAST=sid("2020-01-10T00:00:00+00:00")
OUT=sid("2020-02-01T00:00:00+00:00")

def msg(i,t,c=A):
    return {"id":i,"timestamp":t,"channel_id":c,"content":"private test text"}

class ChronologyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"ECLIPSE_GUILD_IDS":G,"ECLIPSE_DISCORD_TOKEN":"fake","ECLIPSE_CHRONOLOGY_DB":self.tmp.name+"/test.sqlite3"})
        self.env.start();self.addCleanup(self.env.stop)
        self.api=AsyncMock(side_effect=self.fake_api)
        self.p=patch.object(reader,"request",self.api)
        self.p.start();self.addCleanup(self.p.stop)
    async def fake_api(self,path,**params):
        if path==f"/guilds/{G}/channels":
            return [{"id":A,"name":"old channel","type":0},{"id":B,"name":"later channel","type":0},{"id":"203","type":4,"name":"Category"}]
        if path==f"/guilds/{G}/threads/active":return {"threads":[]}
        if path==f"/channels/{A}":return {"id":A,"guild_id":G,"type":0,"name":"old channel"}
        if path==f"/channels/{B}":return {"id":B,"guild_id":G,"type":0,"name":"later channel"}
        if path==f"/channels/{OTHER}":return {"id":OTHER,"guild_id":"999","type":0}
        if path==f"/channels/{A}/messages":
            return [msg(FIRST,"2019-12-06T00:00:00+00:00")] if "after" in params else [msg(LAST,"2020-01-10T00:00:00+00:00")]
        if path==f"/channels/{B}/messages":return [msg(OUT,"2020-02-01T00:00:00+00:00",B)]
        if path==f"/channels/{A}/threads/archived/public":
            return {"threads":[{"id":"210","type":11,"name":"Scene","parent_id":A,"thread_metadata":{"archive_timestamp":"2020-03-01T00:00:00Z"}}],"has_more":True}
        if path=="/channels/210/messages":
            return [msg(FIRST,"2019-12-06T00:00:00+00:00","210")] if "after" in params else [msg(LAST,"2020-01-10T00:00:00+00:00","210")]
        raise AssertionError(path)
    async def test_exact_bounds_and_cache(self):
        from source_discovery import find_sources
        result=await find_sources(G,START,END,channel_ids=[A,B])
        self.assertEqual(len(result["matches"]),1)
        row=result["matches"][0]
        self.assertEqual(row["first_message_id"],FIRST)
        self.assertEqual(row["last_message_id"],LAST)
        self.assertEqual(result["checked"],2)
        self.assertNotIn("private test text",str(result))
        self.assertEqual(result["nonmatching"][0]["status"],"no_visible_messages_in_period")
        self.api.reset_mock()
        result2=await find_sources(G,START,END,channel_ids=[A,B])
        self.assertTrue(result2["matches"][0]["cached"])
        self.assertFalse(any(c.args[0].endswith("/messages") for c in self.api.call_args_list))
    async def test_other_guild_denied(self):
        from source_discovery import find_sources
        result=await find_sources(G,START,END,channel_ids=[OTHER])
        self.assertEqual(result["errors"][0]["channel_id"],OTHER)
        self.assertFalse(any(c.args[0].endswith("/messages") for c in self.api.call_args_list))
    async def test_paged_catalog_and_archived(self):
        from source_discovery import find_sources
        result=await find_sources(G,START,END,limit=1)
        self.assertEqual(result["checked"],1)
        self.assertEqual(result["next_offset"],1)
        archived=await find_sources(G,START,END,archived_parent_id=A)
        self.assertEqual(archived["matches"][0]["channel_id"],"210")
        self.assertEqual(archived["next_archive_before"],"2020-03-01T00:00:00Z")
    async def test_many_to_many_draft_edges(self):
        from source_discovery import find_sources
        from chronology_db import list_story_units, link_source_candidate, list_unit_sources
        units=list_story_units()["items"]
        self.assertIn("Eclipse Protocol", [x["title"] for x in units])
        result=await find_sources(G,START,END,channel_ids=[A])
        seg=result["matches"][0]["segment_id"]
        link_source_candidate("andross",seg,"candidate")
        link_source_candidate("tanoass",seg,"overlap")
        self.assertEqual(list_unit_sources("andross")["items"][0]["status"],"proposed")
        self.assertEqual(list_unit_sources("tanoass")["items"][0]["segment_id"],seg)
        with self.assertRaises(ValueError):link_source_candidate("andross","nonesuch","")
    async def test_period_proposals_are_not_confirmed(self):
        from chronology_db import propose_unit_period, list_unit_periods
        first=propose_unit_period("andross",real_start="2019-12-06",world_start="2025-08",
                                    source_urls=["https://discord.com/channels/100/200/"+FIRST],note="Observed earliest evidence")
        second=propose_unit_period("andross",real_start="2019-12-08",note="Alternative")
        self.assertNotEqual(first["proposal_id"],second["proposal_id"])
        self.assertEqual(len(list_unit_periods("andross")["items"]),2)
        self.assertEqual(first["status"],"proposed")
        with self.assertRaises(PermissionError):
            propose_unit_period("andross",real_start="2019-12-06",source_urls=["https://discord.com/channels/999/200/"+FIRST])
    async def test_invalid_interval(self):
        from source_discovery import find_sources
        with self.assertRaises(ValueError):await find_sources(G,END,START,channel_ids=[A])
        self.api.assert_not_awaited()

if __name__=="__main__":unittest.main()
