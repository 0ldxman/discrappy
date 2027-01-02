"""Private, single-owner OAuth for the MCP SDK. Not a multi-user identity provider.

The SDK owns OAuth protocol validation (client credentials, redirect URI,
authorization code, PKCE). This module provides a local consent page and
short-lived opaque tokens with hashed, persistent session pairs.
"""
from __future__ import annotations

import html
import hashlib
import hmac
import os
import sqlite3
from pathlib import Path
from contextlib import contextmanager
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
        self.db_path=Path(os.environ.get("ECLIPSE_OAUTH_DB","/data/eclipse-chronology/oauth/oauth.sqlite3"))
        self.db_path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd=os.open(self.db_path,os.O_CREAT|os.O_WRONLY,0o600);os.close(fd)
        self.db_path.chmod(0o600)
        # Bind grants to current configuration; changing either secret revokes prior grants.
        self.generation=hmac.new(self.key,("\0".join((base,client_id,client_secret,redirect,auth_method))).encode(),hashlib.sha256).hexdigest()
        self.idle_days=int(os.environ.get("ECLIPSE_OAUTH_REFRESH_DAYS","90"))
        if not 1<=self.idle_days<=365:raise ValueError("ECLIPSE_OAUTH_REFRESH_DAYS: 1–365")
        with self._db() as c:
            c.execute("DELETE FROM oauth_sessions WHERE generation != ?",(self.generation,))
        self.failures:list[float]=[]

    def _clean(self):
        now=time.time()
        self.pending={k:v for k,v in self.pending.items() if v[1]>now}
        self.codes={k:v for k,v in self.codes.items() if v.expires_at>now}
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

    @contextmanager
    def _db(self):
        c=sqlite3.connect(self.db_path,timeout=10)
        c.row_factory=sqlite3.Row
        try:
            c.execute("""CREATE TABLE IF NOT EXISTS oauth_sessions(
                family TEXT PRIMARY KEY, generation TEXT NOT NULL, client_id TEXT NOT NULL,
                access_hash TEXT NOT NULL UNIQUE, refresh_hash TEXT NOT NULL UNIQUE,
                access_exp INTEGER NOT NULL, refresh_exp INTEGER NOT NULL, absolute_exp INTEGER NOT NULL,
                previous_hash TEXT, retry_until INTEGER NOT NULL DEFAULT 0)""")
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM oauth_sessions WHERE refresh_exp<=?",(int(time.time()),))
            yield c
            c.commit()
        except BaseException:
            c.rollback();raise
        finally:c.close()

    @staticmethod
    def _hash(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def _next_pair(self,old):
        def derive(kind):
            return hmac.new(self.key,("\0".join((self.generation,kind,old))).encode(),hashlib.sha256).hexdigest()
        return derive("access"),derive("refresh")

    def _mint(self,c,client_id,scopes,family=None,absolute_exp=None,previous=None):
        if client_id!=self.client.client_id or SCOPE not in scopes:
            raise TokenError("invalid_scope","discord:read is required.")
        a,r=self._next_pair(previous) if previous else (secrets.token_urlsafe(32),secrets.token_urlsafe(32))
        now=int(time.time())
        absolute_exp=absolute_exp or now+365*86400
        expires=min(now+self.idle_days*86400,absolute_exp)
        access_exp=min(now+3600,expires)
        family=family or secrets.token_hex(16)
        c.execute("""INSERT INTO oauth_sessions VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(family) DO UPDATE SET access_hash=excluded.access_hash,
            refresh_hash=excluded.refresh_hash,access_exp=excluded.access_exp,refresh_exp=excluded.refresh_exp,
            previous_hash=excluded.previous_hash,retry_until=excluded.retry_until""",
            (family,self.generation,client_id,self._hash(a),self._hash(r),access_exp,expires,absolute_exp,
             self._hash(previous) if previous else None,now+20 if previous else 0))
        return OAuthToken(access_token=a,refresh_token=r,expires_in=access_exp-now,scope=SCOPE)

    def _issue(self,client_id,scopes):
        with self._db() as c:return self._mint(c,client_id,scopes)

    async def exchange_authorization_code(self,client,authorization_code):
        code=self.codes.pop(authorization_code.code,None)
        if code is None or code.client_id!=client.client_id or code.expires_at<=time.time() or code.resource!=self.resource:
            raise TokenError("invalid_grant","Invalid or consumed authorization code.")
        return self._issue(client.client_id,code.scopes)

    async def load_refresh_token(self,client,refresh_token):
        if client.client_id!=self.client.client_id:return None
        with self._db() as c:
            h=self._hash(refresh_token)
            row=c.execute("SELECT * FROM oauth_sessions WHERE (refresh_hash=? OR (previous_hash=? AND retry_until>?)) AND generation=? AND client_id=?",
                (h,h,time.time(),self.generation,client.client_id)).fetchone()
        if row:return RefreshToken(token=refresh_token,client_id=row["client_id"],scopes=[SCOPE],
            expires_at=row["refresh_exp"],subject="eclipse-owner")

    async def exchange_refresh_token(self,client,refresh_token,scopes):
        with self._db() as c:
            h=self._hash(refresh_token.token)
            row=c.execute("SELECT * FROM oauth_sessions WHERE (refresh_hash=? OR (previous_hash=? AND retry_until>?)) AND generation=? AND client_id=?",
                (h,h,time.time(),self.generation,client.client_id)).fetchone()
            if not row:raise TokenError("invalid_grant","Invalid or expired refresh token.")
            if SCOPE not in scopes:raise TokenError("invalid_scope","discord:read is required.")
            if row["refresh_hash"]!=h:
                # A bounded, authenticated retry of the SAME refresh request
                # returns the SAME rotated tokens; no extra grant or raw secrets stored.
                a,r=self._next_pair(refresh_token.token)
                if self._hash(r)!=row["refresh_hash"] or self._hash(a)!=row["access_hash"]:
                    raise TokenError("invalid_grant","Refresh retry mismatched.")
                return OAuthToken(access_token=a,refresh_token=r,expires_in=max(1,row["access_exp"]-int(time.time())),scope=SCOPE)
            return self._mint(c,client.client_id,scopes,row["family"],row["absolute_exp"],previous=refresh_token.token)

    async def load_access_token(self,token):
        with self._db() as c:
            row=c.execute("SELECT * FROM oauth_sessions WHERE access_hash=? AND generation=? AND client_id=? AND access_exp>?",
                (self._hash(token),self.generation,self.client.client_id,time.time())).fetchone()
        if row:return AccessToken(token=token,client_id=row["client_id"],scopes=[SCOPE],
            expires_at=row["access_exp"],resource=self.resource,subject="eclipse-owner")

    async def revoke_token(self,token):
        column="access_hash" if isinstance(token,AccessToken) else "refresh_hash"
        with self._db() as c:
            h=self._hash(token.token)
            if column=="refresh_hash":
                c.execute("DELETE FROM oauth_sessions WHERE (refresh_hash=? OR (previous_hash=? AND retry_until>?)) AND generation=? AND client_id=?",
                    (h,h,time.time(),self.generation,self.client.client_id))
            else:
                c.execute("DELETE FROM oauth_sessions WHERE access_hash=? AND generation=? AND client_id=?",
                    (h,self.generation,self.client.client_id))
