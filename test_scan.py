import os
import tempfile
import unittest
from unittest.mock import patch,AsyncMock
import discord_reader as reader

G="100";CAT="101";A="200";B="201";F="202";T="210";T2="211"
START="2019-12-01";END="2020-01-01"
NEW=str(reader.date_id("2021-01-01")+1)
def msg(cid,date):
    return {"id":str(reader.date_id(date)+int(cid)),"channel_id":cid,"timestamp":date+"T12:00:00+00:00","content":"private content"}

class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"ECLIPSE_GUILD_IDS":G,"ECLIPSE_DISCORD_TOKEN":"fake",
            "ECLIPSE_SCAN_DB":self.tmp.name+"/scan.sqlite","ECLIPSE_CHRONOLOGY_DB":self.tmp.name+"/chrono.sqlite"})
        self.env.start();self.addCleanup(self.env.stop)
        self.fail=False;self.fail_archive=False
        self.channels={c["id"]:c for c in [
            {"id":CAT,"type":4,"name":"Old"},
            {"id":A,"type":0,"parent_id":CAT,"name":"news"},
            {"id":B,"type":0,"name":"unrelated"},
            {"id":F,"type":15,"parent_id":CAT,"name":"forum"},
            {"id":T,"type":11,"parent_id":F,"name":"old thread","thread_metadata":{"archive_timestamp":"2020-02-01T00:00:00Z"}},
            {"id":T2,"type":11,"parent_id":F,"name":"second thread","thread_metadata":{"archive_timestamp":"2020-01-01T00:00:00Z"}},
            {"id":NEW,"type":0,"parent_id":CAT,"name":"new"},
        ]}
        self.api=AsyncMock(side_effect=self.fake);self.p=patch.object(reader,"request",self.api);self.p.start();self.addCleanup(self.p.stop)
    async def fake(self,path,**params):
        if path==f"/guilds/{G}/channels":return [self.channels[c] for c in (CAT,A,B,F,NEW)]
        if path==f"/guilds/{G}/threads/active":return {"threads":[self.channels[T]]}
        parts=path.strip("/").split("/")
        if parts[0]!="channels":raise AssertionError(path)
        cid=parts[1]
        if len(parts)==2:return {**self.channels[cid],"guild_id":G}
        if parts[2]=="messages":
            if cid==A and self.fail:raise RuntimeError("temporary")
            return [msg(cid,"2019-12-09")]
        if path==f"/channels/{F}/threads/archived/public":
            if self.fail_archive and params.get("before"):raise RuntimeError("archive temporarily inaccessible")
            return {"threads":[self.channels[T2] if params.get("before") else self.channels[T]],"has_more":not params.get("before")}
        if path==f"/channels/{A}/threads/archived/public":return {"threads":[],"has_more":False}
        raise AssertionError(path)
    async def test_scan_subtree_resume_archive_pages_and_dedup(self):
        import scan_tools as s
        scan=await s.scan_start(G,START,END,parent_id=CAT)
        sid=scan["scan_id"];self.assertEqual(scan["skipped_newer"],1)
        self.assertEqual(scan["pending_probes"],2)
        self.assertEqual(scan["pending_archives"],2)
        first=await s.scan_step(sid,max_batches=1,batch_size=1)
        self.assertEqual(first["matches"],1)
        self.assertEqual(s.scan_get(sid)["status"],"pending")
        for _ in range(10):
            latest=await s.scan_step(sid,max_batches=1,batch_size=1)
            if latest["status"]!="pending":break
        self.assertEqual(latest["status"],"complete")
        self.assertEqual(latest["matches"],3)
        rows=s.scan_results(sid,limit=2)
        self.assertEqual(len(rows["items"]),2);self.assertEqual(rows["next_offset"],2)
        self.assertEqual(len(s.scan_results(sid,offset=2)["items"]),1)
        self.assertNotIn("private content",str(rows))
        self.assertEqual(s.scan_list(G)["items"][0]["scan_id"],sid)
        self.assertFalse(any(c.args[0]==f"/channels/{B}/messages" for c in self.api.call_args_list))
    async def test_errors_retry_and_access(self):
        import scan_tools as s
        self.fail=True
        sid=(await s.scan_start(G,START,END,parent_id=A,include_archived=False))["scan_id"]
        v=await s.scan_step(sid)
        self.assertEqual(v["status"],"complete_with_errors")
        self.assertEqual(len(s.scan_results(sid,kind="errors")["items"]),1)
        self.fail=False
        s.scan_retry_errors(sid)
        self.assertEqual((await s.scan_step(sid))["status"],"complete")
        self.assertEqual(s.scan_get(sid)["matches"],1)
        with patch.dict(os.environ,{"ECLIPSE_GUILD_IDS":"999"}):
            with self.assertRaises(PermissionError):s.scan_get(sid)
            with self.assertRaises(PermissionError):s.scan_results(sid)
    async def test_invalid_window_and_parent(self):
        import scan_tools as s
        with self.assertRaises(ValueError):await s.scan_start(G,END,START)
        self.api.assert_not_awaited()
        with self.assertRaises(ValueError):await s.scan_start(G,START,END,parent_id="999")
    async def test_archive_error_keeps_cursor(self):
        import scan_tools as s
        sid=(await s.scan_start(G,START,END,parent_id=F))["scan_id"]
        await s.scan_step(sid,max_batches=2,batch_size=1)
        self.fail_archive=True
        v=await s.scan_step(sid,max_batches=1,batch_size=1)
        self.assertEqual(v["status"],"complete_with_errors")
        failed=s.scan_results(sid,kind="archive_errors")["items"][0]
        self.assertEqual(failed["cursor"],"2020-02-01T00:00:00Z")
        self.fail_archive=False
        s.scan_retry_errors(sid)
        self.assertEqual((await s.scan_step(sid))["matches"],2)
        self.assertEqual(s.scan_get(sid)["status"],"complete")
