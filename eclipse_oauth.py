"""Private, single-owner OAuth for the MCP SDK. Not a multi-user identity provider.

The SDK owns OAuth protocol validation (client credentials, redirect URI,
authorization code, PKCE). This module provides a local consent page and
short-lived opaque tokens. Restart revokes all sessions.
"""
from __future__ import annotations

import html
import secrets
import time
from urllib.parse import urlencode, urlsplit, parse_qsl, urlunsplit

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, PlainTextResponse

SCOPE = "discord:read"
SECURITY_HEADERS = {
    "Cache-Control":"no-store", "Pragma":"no-cache", "Referrer-Policy":"no-referrer",
    "X-Frame-Options":"DENY", "X-Content-Type-Options":"nosniff",
    "Content-Security-Policy":"default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


class OwnerOAuth:
    def __init__(self, base: str, client_id: str, client_secret: str, redirect: str,
                 login_key: str, auth_method: str = "client_secret_post"):
        if len(login_key)<32 or len(client_secret)<32 or secrets.compare_digest(login_key,client_secret):
            raise ValueError("Set distinct random ECLIPSE_LOGIN_KEY and ECLIPSE_OAUTH_CLIENT_SECRET (32+ characters).")
        uri=urlsplit(redirect)
        if uri.scheme!="https" or uri.netloc!="chatgpt.com" or not (
            uri.path=="/connector_platform_oauth_redirect" or uri.path.startswith("/connector/oauth/")
        ) or uri.query or uri.fragment:
            raise ValueError("Use the exact HTTPS ChatGPT OAuth redirect URI.")
        self.base=base.rstrip("/")
        public=urlsplit(self.base)
        if public.scheme!="https" or not public.netloc or public.path or public.query or public.fragment or public.username:
            raise ValueError("ECLIPSE_PUBLIC_URL must be an HTTPS origin without a path.")
        self.resource=self.base+"/mcp"
        self.key=login_key.encode()
        self.client=OAuthClientInformationFull(
            client_id=client_id,client_secret=client_secret,redirect_uris=[redirect],
            grant_types=["authorization_code","refresh_token"],response_types=["code"],
            token_endpoint_auth_method=auth_method,scope=SCOPE,
        )
        self.pending:dict[str,tuple[AuthorizationParams,float]]={}
        self.codes:dict[str,AuthorizationCode]={}
        self.access:dict[str,AccessToken]={}
        self.refresh:dict[str,RefreshToken]={}
        self.pairs:dict[str,str]={}
        self.failures:list[float]=[]

    def _clean(self):
        now=time.time()
        self.pending={k:v for k,v in self.pending.items() if v[1]>now}
        self.codes={k:v for k,v in self.codes.items() if v.expires_at>now}
        self.access={k:v for k,v in self.access.items() if (v.expires_at or 0)>now}
        self.refresh={k:v for k,v in self.refresh.items() if (v.expires_at or 0)>now}
        self.pairs={a:r for a,r in self.pairs.items() if r in self.refresh}
        self.failures=[t for t in self.failures if now-t<60]

    async def get_client(self, client_id: str):
        return self.client if self.client.client_id==client_id else None

    async def register_client(self, client_info):
        raise NotImplementedError("Use the preconfigured OAuth client.")

    async def authorize(self,client,params):
        self._clean()
        if params.resource not in (None,self.resource):
            raise AuthorizeError("invalid_target","Wrong OAuth resource.")
        if len(self.pending)>=100:
            raise AuthorizeError("temporarily_unavailable","Too many pending authorizations.")
        nonce=secrets.token_urlsafe(32)
        self.pending[nonce]=(params,time.time()+300)
        return self.base+"/eclipse-login?"+urlencode({"nonce":nonce})

    async def login(self,request:Request):
        self._clean()
        if request.method=="GET":
            nonce=request.query_params.get("nonce","")
            if nonce not in self.pending:
                return PlainTextResponse("Authorization expired. Reconnect in ChatGPT.",400,headers=SECURITY_HEADERS)
            return HTMLResponse(
                '<!doctype html><meta charset="utf-8"><title>Eclipse Protocol</title>'
                '<h1>Eclipse Protocol Companion</h1><p>Разрешить ChatGPT чтение выбранных серверов Discord.</p>'
                '<form method="post" action="/eclipse-login">'
                '<input type="hidden" name="nonce" value="'+html.escape(nonce,quote=True)+'">'
                '<label>Ключ владельца <input type="password" name="key" autocomplete="off" required></label> '
                '<button type="submit">Разрешить чтение</button></form>',
                headers=SECURITY_HEADERS)
        if request.headers.get("content-type","").split(";")[0]!="application/x-www-form-urlencoded":
            return PlainTextResponse("Unsupported form.",415,headers=SECURITY_HEADERS)
        # Read a bounded body to avoid form uploads or arbitrary request sizes.
        body=b""
        async for part in request.stream():
            body+=part
            if len(body)>4096:
                return PlainTextResponse("Body too large.",413,headers=SECURITY_HEADERS)
        try:
            form=dict(parse_qsl(body.decode("utf-8"),max_num_fields=4))
        except (ValueError,UnicodeDecodeError):
            return PlainTextResponse("Invalid form.",400,headers=SECURITY_HEADERS)
        nonce=form.get("nonce","")
        if nonce not in self.pending:
            return PlainTextResponse("Authorization expired.",400,headers=SECURITY_HEADERS)
        if len(self.failures)>=8:
            return PlainTextResponse("Wait one minute and try again.",429,headers=SECURITY_HEADERS)
        if not secrets.compare_digest(form.get("key","").encode(),self.key):
            self.failures.append(time.time())
            return PlainTextResponse("Wrong owner key. Reopen the login page and retry.",403,headers=SECURITY_HEADERS)
        params,_=self.pending.pop(nonce)
        code=secrets.token_urlsafe(32)
        self.codes[code]=AuthorizationCode(
            code=code,scopes=params.scopes or [SCOPE],expires_at=time.time()+180,
            client_id=self.client.client_id,code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,subject="eclipse-owner")
        target=urlsplit(str(params.redirect_uri))
        query=parse_qsl(target.query,keep_blank_values=True)+[("code",code)]
        if params.state is not None:query.append(("state",params.state))
        return RedirectResponse(urlunsplit((target.scheme,target.netloc,target.path,urlencode(query),"")),
                                status_code=303,headers=SECURITY_HEADERS)

    async def load_authorization_code(self,client,authorization_code):
        self._clean()
        return self.codes.get(authorization_code)

    def _issue(self,client_id,scopes):
        self._clean()
        # A new owner connection invalidates old sessions; max one active pair.
        self.access.clear();self.refresh.clear();self.pairs.clear()
        if SCOPE not in scopes:
            raise TokenError("invalid_scope","discord:read is required.")
        a,r=secrets.token_urlsafe(32),secrets.token_urlsafe(32)
        now=int(time.time())
        self.access[a]=AccessToken(token=a,client_id=client_id,scopes=[SCOPE],
            expires_at=now+3600,resource=self.resource,subject="eclipse-owner")
        self.refresh[r]=RefreshToken(token=r,client_id=client_id,scopes=[SCOPE],
            expires_at=now+30*86400,subject="eclipse-owner")
        self.pairs[a]=r
        return OAuthToken(access_token=a,refresh_token=r,expires_in=3600,scope=SCOPE)

    async def exchange_authorization_code(self,client,authorization_code):
        code=self.codes.pop(authorization_code.code,None)
        if code is None or code.client_id!=client.client_id or code.expires_at<=time.time() or code.resource!=self.resource:
            raise TokenError("invalid_grant","Invalid or consumed authorization code.")
        return self._issue(client.client_id,code.scopes)

    async def load_refresh_token(self,client,refresh_token):
        self._clean()
        return self.refresh.get(refresh_token)

    async def exchange_refresh_token(self,client,refresh_token,scopes):
        token=self.refresh.pop(refresh_token.token,None)
        if not token or token.client_id!=client.client_id or (token.expires_at or 0)<=time.time():
            raise TokenError("invalid_grant","Invalid or expired refresh token.")
        return self._issue(client.client_id,scopes)

    async def load_access_token(self,token):
        self._clean()
        access=self.access.get(token)
        return access if access and access.resource==self.resource and SCOPE in access.scopes else None

    async def revoke_token(self,token):
        if isinstance(token,AccessToken): r=self.pairs.pop(token.token,None)
        else:r=token.token
        if r:
            self.refresh.pop(r,None)
            for a,linked in list(self.pairs.items()):
                if linked==r:self.access.pop(a,None);self.pairs.pop(a,None)
        if isinstance(token,AccessToken):self.access.pop(token.token,None)
