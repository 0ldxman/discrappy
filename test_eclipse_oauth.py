import os
import unittest
import base64
import hashlib
from urllib.parse import urlparse, parse_qs

import httpx
import mcp_server

ENV = {
    "ECLIPSE_PUBLIC_URL":"https://discrappy.example.test",
    "ECLIPSE_OAUTH_CLIENT_ID":"test-client",
    "ECLIPSE_OAUTH_CLIENT_SECRET":"client-secret-for-tests-0123456789",
    "ECLIPSE_LOGIN_KEY":"owner-key-for-tests-0123456789abcdef",
    "ECLIPSE_OAUTH_REDIRECT_URI":"https://chatgpt.com/connector_platform_oauth_redirect",
    "ECLIPSE_DISCORD_TOKEN":"fake-discord",
    "ECLIPSE_GUILD_IDS":"100",
}
HEADERS={"Accept":"application/json, text/event-stream","Content-Type":"application/json"}
RPC={"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}

class OAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from unittest.mock import patch
        self.env=patch.dict(os.environ,ENV,clear=False); self.env.start()
        self.app=mcp_server.build_mcp().streamable_http_app()
        self.http=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url=ENV["ECLIPSE_PUBLIC_URL"],follow_redirects=False)
    async def asyncTearDown(self):
        await self.http.aclose()
        self.env.stop()

    async def test_unauthed_mcp_denied(self):
        response = await self.http.post("/mcp", headers=HEADERS,json=RPC)
        self.assertEqual(response.status_code,401)
        self.assertIn("resource_metadata",response.headers["www-authenticate"])
        call=await self.http.post("/mcp", headers=HEADERS,json={"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_servers","arguments":{}}})
        self.assertEqual(call.status_code,401)

    async def test_oauth_end_to_end_and_replay(self):
        async with self.app.router.lifespan_context(self.app):
            meta=await self.http.get("/.well-known/oauth-authorization-server")
            self.assertEqual(meta.status_code,200)
            self.assertIn("S256",meta.json()["code_challenge_methods_supported"])
            protected=await self.http.get("/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(protected.status_code,200)
            verifier="x"*43
            challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            params={"client_id":ENV["ECLIPSE_OAUTH_CLIENT_ID"],"response_type":"code","redirect_uri":ENV["ECLIPSE_OAUTH_REDIRECT_URI"],"code_challenge_method":"S256","code_challenge":challenge,"scope":"discord:read","state":"state123","resource":ENV["ECLIPSE_PUBLIC_URL"]+"/mcp"}
            bad=await self.http.get("/authorize",params={**params,"redirect_uri":"https://attacker.example/callback"})
            self.assertEqual(bad.status_code,400)
            auth=await self.http.get("/authorize",params=params)
            self.assertEqual(auth.status_code,302)
            nonce=parse_qs(urlparse(auth.headers["location"]).query)["nonce"][0]
            login=await self.http.get("/eclipse-login",params={"nonce":nonce})
            self.assertEqual(login.status_code,200)
            wrong=await self.http.post("/eclipse-login",data={"nonce":nonce,"key":"wrong"})
            self.assertEqual(wrong.status_code,403)
            approved=await self.http.post("/eclipse-login",data={"nonce":nonce,"key":ENV["ECLIPSE_LOGIN_KEY"]})
            self.assertIn(approved.status_code,(302,303))
            query=parse_qs(urlparse(approved.headers["location"]).query)
            self.assertEqual(query["state"],["state123"])
            body={"grant_type":"authorization_code","client_id":ENV["ECLIPSE_OAUTH_CLIENT_ID"],"client_secret":ENV["ECLIPSE_OAUTH_CLIENT_SECRET"],"code":query["code"][0],"redirect_uri":ENV["ECLIPSE_OAUTH_REDIRECT_URI"],"code_verifier":verifier,"resource":ENV["ECLIPSE_PUBLIC_URL"]+"/mcp"}
            wrong_pkce=await self.http.post("/token", data={**body, "code_verifier":"z"*43})
            self.assertEqual(wrong_pkce.status_code,400)
            issued=await self.http.post("/token",data=body)
            self.assertEqual(issued.status_code,200,issued.text)
            token=issued.json()["access_token"]
            tools=await self.http.post("/mcp",json=RPC,headers={**HEADERS,"Authorization":"Bearer "+token})
            self.assertEqual(tools.status_code,200,tools.text)
            tool_map={t["name"]:t for t in tools.json()["result"]["tools"]}
            self.assertIn("search_messages",tool_map)
            self.assertIn("find_sources",tool_map)
            self.assertIn("research_create",tool_map)
            self.assertIn("scan_start",tool_map)
            self.assertTrue(tool_map["scan_results"]["annotations"]["readOnlyHint"])
            self.assertFalse(tool_map["scan_step"]["annotations"]["readOnlyHint"])
            self.assertFalse(tool_map["research_create"]["annotations"]["readOnlyHint"])
            self.assertTrue(tool_map["research_messages"]["annotations"]["readOnlyHint"])
            self.assertTrue(tool_map["find_sources"]["annotations"]["readOnlyHint"])
            self.assertFalse(tool_map["link_source_candidate"]["annotations"]["readOnlyHint"])
            import tempfile
            from unittest.mock import patch
            with tempfile.TemporaryDirectory() as td, patch.dict(os.environ,{"ECLIPSE_CHRONOLOGY_DB":td+"/db.sqlite","ECLIPSE_RESEARCH_DB":td+"/research.sqlite","ECLIPSE_SCAN_DB":td+"/scan.sqlite"}):
                result=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"list_story_units","arguments":{}}},headers={**HEADERS,"Authorization":"Bearer "+token})
                self.assertEqual(result.status_code,200)
                self.assertEqual(len(result.json()["result"]["structuredContent"]["items"]),13)
                headers={**HEADERS,"Authorization":"Bearer "+token}
                result=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"research_create","arguments":{"guild_id":"100","title":"Test","question":"Timeline"}}},headers=headers)
                self.assertEqual(result.status_code,200)
                self.assertFalse(result.json()["result"].get("isError",False))
                session_id=result.json()["result"]["structuredContent"]["session_id"]
                result=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":11,"method":"tools/call","params":{"name":"research_get","arguments":{"session_id":session_id}}},headers=headers)
                self.assertEqual(result.json()["result"]["structuredContent"]["title"],"Test")
                denied=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"research_get","arguments":{"session_id":session_id}}},headers=HEADERS)
                self.assertEqual(denied.status_code,401)
                result=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"scan_list","arguments":{"guild_id":"100"}}},headers=headers)
                self.assertEqual(result.status_code,200)
                self.assertEqual(result.json()["result"]["structuredContent"]["total"],0)


            from unittest.mock import patch, AsyncMock
            import discord_reader
            with patch.object(discord_reader,"request",AsyncMock(return_value=[{"id":"100","name":"Eclipse"}])):
                result=await self.http.post("/mcp",json={"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_servers","arguments":{}}},headers={**HEADERS,"Authorization":"Bearer "+token})
                self.assertEqual(result.status_code,200)
                self.assertFalse(result.json()["result"].get("isError",False))
                self.assertEqual(result.json()["result"]["structuredContent"]["items"][0]["id"],"100")
            replay=await self.http.post("/token",data=body)
            self.assertEqual(replay.status_code,400)
            refresh=await self.http.post("/token",data={"grant_type":"refresh_token","client_id":ENV["ECLIPSE_OAUTH_CLIENT_ID"],"client_secret":ENV["ECLIPSE_OAUTH_CLIENT_SECRET"],"refresh_token":issued.json()["refresh_token"],"scope":"discord:read"})
            self.assertEqual(refresh.status_code,200,refresh.text)
            old=await self.http.post("/mcp",json=RPC,headers={**HEADERS,"Authorization":"Bearer "+token})
            self.assertEqual(old.status_code,401)

if __name__=="__main__":
    unittest.main()
