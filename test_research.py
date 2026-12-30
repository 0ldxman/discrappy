import os
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
import discord_reader as reader

G = "100"; A = "200"; B = "201"; OUT = "202"
START = "2020-01-01"; END = "2020-01-05"
def message(channel, day):
    t=f"2020-01-{day:02d}T12:00:00+00:00"
    return {"id":str(reader.date_id(t)+int(channel)), "channel_id":channel,
            "timestamp":t,"content":f"source {channel} {day}","embeds":[{"title":"news"}]}
DATA={A:[message(A,d) for d in (1,3,4)], B:[message(B,d) for d in (2,3)]}

class ResearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"ECLIPSE_GUILD_IDS":G,"ECLIPSE_DISCORD_TOKEN":"fake",
              "ECLIPSE_RESEARCH_DB":self.tmp.name+"/research.sqlite3"});self.env.start();self.addCleanup(self.env.stop)
        self.api=AsyncMock(side_effect=self.fake_api)
        self.p=patch.object(reader,"request",self.api);self.p.start();self.addCleanup(self.p.stop)
    async def fake_api(self,path,**params):
        parts=path.strip("/").split("/")
        if parts[0]!="channels":raise AssertionError(path)
        cid=parts[1]
        if len(parts)==2:return {"id":cid,"guild_id":"999" if cid==OUT else G,"type":0,"name":cid}
        if len(parts)==4:return next(x for x in DATA[cid] if x["id"]==parts[3])
        if len(parts)==3:
            return list(reversed([x for x in DATA[cid] if int(x["id"])>int(params.get("after","0"))][:params["limit"]]))
        raise AssertionError(path)
    async def test_collect_resume_dedup_and_chronological_page(self):
        import research_tools as r
        s=r.research_create(G,"An event","Reconstruct", "andross")["session_id"]
        a=(await r.research_add_source(s,A,START,END))["source_id"]
        b=(await r.research_add_source(s,B,START,END))["source_id"]
        c=(await r.research_add_source(s,A,"2020-01-03",END))["source_id"]
        self.assertEqual((await r.research_add_source(s,A,START,END))["source_id"],a)
        page=await r.research_collect(s,a,max_pages=1,page_size=2)
        self.assertEqual(page["inserted"],2);self.assertEqual(page["status"],"partial")
        self.assertEqual(await r.research_collect(s,a,max_pages=1,page_size=2),
                         {"source_id":a,"fetched":1,"inserted":1,"status":"complete","next_after_id":DATA[A][-1]["id"]})
        await r.research_collect(s,b);await r.research_collect(s,c)
        p=r.research_messages(s,limit=2)
        self.assertEqual([x["id"] for x in p["items"]],[DATA[A][0]["id"],DATA[B][0]["id"]])
        p2=r.research_messages(s,after_message_id=p["next_after_id"],limit=10)
        self.assertEqual(len(p2["items"]),3)
        self.assertTrue(all(x["url"].startswith("https://discord.com/channels/100/") for x in p2["items"]))
        self.assertEqual(r.research_get(s)["message_count"],5)
        self.assertEqual((await r.research_collect(s,c))["inserted"],0)
    async def test_anchors_and_finding_evidence(self):
        import research_tools as r
        s=r.research_create(G,"Event","Question")["session_id"]
        mid=DATA[A][0]["id"];url=f"https://discord.com/channels/{G}/{A}/{mid}"
        res=await r.research_add_anchors(s,[url+"?utm_source=chatgpt.com",url])
        self.assertEqual(res["inserted"],1)
        self.assertEqual(res["errors"],[])
        self.assertEqual(r.research_messages(s)["items"][0]["embeds"][0]["title"],"news")
        f=r.research_save_finding(s,"event","Opening", [mid],world_date="2028-05",participants=["Caesar"],certainty="inferred")
        self.assertEqual(f["status"],"draft")
        found=r.research_get(s,section="findings")["items"][0]
        self.assertEqual(found["evidence_urls"],[url]);self.assertEqual(found["world_date"],"2028-05")
        with self.assertRaises(ValueError):r.research_save_finding(s,"event","Unsupported",["999"])
        r.research_checkpoint(s,"review","Opening found","Find aftermath",last_analyzed_message_id=mid)
        self.assertEqual(r.research_get(s)["last_analyzed_message_id"],mid)
        with self.assertRaises(ValueError):r.research_checkpoint(s,"review","Bad checkpoint",last_analyzed_message_id="999")
        self.assertEqual(r.research_get(s)["next_action"],"Find aftermath")
        self.assertEqual(r.research_list(G)["items"][0]["session_id"],s)
    async def test_permission_and_invalid_window(self):
        import research_tools as r
        s=r.research_create(G,"Event","Question")["session_id"]
        with self.assertRaises(ValueError):await r.research_add_source(s,A,END,START)
        with self.assertRaises(PermissionError):await r.research_add_source(s,OUT,START,END)
        with self.assertRaises(PermissionError):r.research_create("999","Unpermitted","Question")
        with patch.dict(os.environ,{"ECLIPSE_GUILD_IDS":"999"}):
            with self.assertRaises(PermissionError):r.research_get(s)
            with self.assertRaises(PermissionError):r.research_messages(s)
    async def test_other_session_evidence_rejected(self):
        import research_tools as r
        a=r.research_create(G,"A","Question")["session_id"]
        b=r.research_create(G,"B","Question")["session_id"]
        mid=DATA[A][0]["id"]
        await r.research_add_anchors(a,[f"https://discord.com/channels/{G}/{A}/{mid}"])
        with self.assertRaises(ValueError):r.research_save_finding(b,"event","Wrong", [mid])
    async def test_event_relations_and_resume_after_error(self):
        import research_tools as r
        s=r.research_create(G,"Parallel scenes","Question")["session_id"]
        src=(await r.research_add_source(s,A,START,END))["source_id"]
        await r.research_collect(s,src,max_pages=1,page_size=1)
        with patch.object(reader,"read_history",AsyncMock(side_effect=RuntimeError("temporary"))):
            with self.assertRaises(RuntimeError):await r.research_collect(s,src)
        self.assertEqual(r.research_get(s,section="sources")["items"][0]["cursor_id"],DATA[A][0]["id"])
        await r.research_collect(s,src)
        mid1,mid2=DATA[A][0]["id"],DATA[A][1]["id"]
        f1=r.research_save_finding(s,"event","Opening",[mid1])["finding_id"]
        f2=r.research_save_finding(s,"event","Parallel scene",[mid2])["finding_id"]
        rel=r.research_link_findings(s,f1,f2,"parallel",[mid1,mid2],certainty="inferred",note="May overlap")
        self.assertEqual(rel["status"],"draft")
        self.assertEqual(r.research_get(s,section="relations")["items"][0]["relation"],"parallel")
        with self.assertRaises(ValueError):r.research_link_findings(s,f1,f1,"before",[mid1])
        with self.assertRaises(ValueError):r.research_link_findings(s,f1,"other","before",[mid1])
