"""Sign-in with Google and Microsoft (OIDC code + PKCE) against fake providers: discovery, JWKS with a test RSA key,
and a token endpoint that checks the PKCE verifier. Covers the callback checks, the session cookie, role mapping,
per-user sites, and 401 / redirect for API calls and pages."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
import urllib.parse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from cvkit_verify import auth

BASE = "https://console.example/cvkit/"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ENV = {"CVKIT_SESSION_SECRET": "s" * 40, "CVKIT_GOOGLE_CLIENT_SECRET": "g-secret",
       "CVKIT_MICROSOFT_CLIENT_SECRET": "m-secret"}
WORK_TID = "11111111-2222-3333-4444-555555555555"


def jwk_of(key, kid):
    d = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {**d, "kid": kid, "use": "sig", "alg": "RS256"}


DISCOVERY = {
    "google": {"issuer": "https://accounts.google.com", "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
               "token_endpoint": "https://oauth2.googleapis.com/token", "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs"},
    "microsoft": {"issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
                  "authorization_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                  "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                  "jwks_uri": "https://login.microsoftonline.com/common/discovery/v2.0/keys"},
}


def auth_cfg(**kw):
    d = {"mode": "oidc", "providers": ["google", "microsoft"], "base_url": BASE,
         "google_client_id": "g-client", "microsoft_client_id": "m-client",
         "users": {"owner@example.com": "owner", "*@example.com": "reviewer",
                   "guard@example.net": {"role": "viewer", "sites": ["site-b"]}, "me@outlook.com": "owner"}}
    d.update(kw)
    return auth.load(d, env=ENV)


class Provider:
    """Stands in for both providers: the console's OIDC object calls get_json / post_form."""

    def __init__(self):
        self.claims = {}        # overrides for the next id_token
        self.sign_with = KEY
        self.auth_url = None
        self.token_posts = []

    async def get_json(self, url):
        for p, d in DISCOVERY.items():
            if url == d["jwks_uri"]:
                return {"keys": [jwk_of(KEY, "k1")]}
        if "accounts.google.com" in url:
            return DISCOVERY["google"]
        if "login.microsoftonline.com" in url:
            return DISCOVERY["microsoft"]
        raise AssertionError(url)

    async def post_form(self, url, data):
        self.token_posts.append((url, data))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.auth_url).query))
        # PKCE: the verifier sent now must hash to the challenge sent with the redirect
        want = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        assert want == q["code_challenge"] and q["code_challenge_method"] == "S256"
        assert data["redirect_uri"] == q["redirect_uri"] and data["code"] == "the-code"
        google = "googleapis" in url
        now = int(time.time())
        claims = {"iss": "https://accounts.google.com" if google else f"https://login.microsoftonline.com/{WORK_TID}/v2.0",
                  "aud": data["client_id"], "sub": "123", "iat": now, "exp": now + 3600, "nonce": q["nonce"],
                  "email": "owner@example.com", "name": "Owner"}
        if google:
            claims["email_verified"] = True
        else:
            claims["tid"] = WORK_TID
            claims["xms_edov"] = True
        claims.update(self.claims)
        claims = {k: v for k, v in claims.items() if v is not None}
        return {"id_token": jwt.encode(claims, self.sign_with, algorithm="RS256", headers={"kid": "k1"})}


def make(**kw):
    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig(nats_monitor="", role="viewer", auth=auth_cfg(**kw)))
    class NC:
        is_connected = True
    c.nc, c.js = NC(), None
    c.index.add("events.verified.site-a.cam1", {"event_id": "a1", "site": "site-a", "camera": "cam1", "ts": "2026-12-08T00:00:00+00:00"})
    c.index.add("events.verified.site-b.cam2", {"event_id": "b1", "site": "site-b", "camera": "cam2", "ts": "2026-12-08T00:01:00+00:00"})
    return c


def cookies_from(resp) -> dict:
    out = {}
    for h in resp.headers.getall("Set-Cookie", []):
        name, _, rest = h.partition("=")
        out[name] = (rest.split(";", 1)[0], h)
    return out


def go(c, fn):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        app = c.app()
        prov = Provider()
        c.oidc.get_json, c.oidc.post_form = prov.get_json, prov.post_form
        async with TestClient(TestServer(app)) as cl:
            cl.session.cookie_jar.clear()
            return await fn(cl, prov)
    return asyncio.run(run())


async def signin(cl, prov, provider="google", state=None, **claims):
    """Start a sign-in, then come back to the callback; returns the callback response and the start's cookies."""
    r = await cl.get(f"/auth/start/{provider}?next=%23events", allow_redirects=False)
    assert r.status == 302
    prov.auth_url = r.headers["Location"]
    st = cookies_from(r)[auth.STATE_COOKIE][0]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(prov.auth_url).query))
    prov.claims = claims
    r = await cl.get(f"/auth/callback/{provider}?code=the-code&state={state or q['state']}", allow_redirects=False,
                     headers={"Cookie": f"{auth.STATE_COOKIE}={st}"})
    return r


def test_page_redirects_and_api_401_before_sign_in():
    async def fn(cl, prov):
        r = await cl.get("/api/events")
        assert r.status == 401
        r = await cl.get("/", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == BASE + "auth/login"
        r = await cl.get("/app/settings", allow_redirects=False)
        assert r.headers["Location"] == BASE + "auth/login?next=app/settings"
        r = await cl.get("/auth/login")
        page = await r.text()
        assert r.status == 200 and "Sign in with Google" in page and "Sign in with Microsoft" in page
        assert "default-src 'none'" in r.headers["Content-Security-Policy"] and "<script" not in page
        assert (await cl.get("/healthz")).status in (200, 503)            # probes don't need a session
    go(make(), fn)


def test_google_sign_in_sets_a_session_and_role():
    async def fn(cl, prov):
        r = await signin(cl, prov)
        assert r.status == 303 and r.headers["Location"] == BASE + "%23events".replace("%23", "#")
        val, raw = cookies_from(r)[auth.SESSION_COOKIE]
        flags = raw.lower()
        assert "httponly" in flags and "secure" in flags and "samesite=lax" in flags and "path=/cvkit/" in flags
        assert "max-age=43200" in flags
        h = {"Cookie": f"{auth.SESSION_COOKIE}={val}"}
        me = await (await cl.get("/api/me", headers=h)).json()
        assert (me["role"], me["user"], me["auth"], me["admin"]) == ("owner", "owner@example.com", "oidc", True)
        # the authorization request: PKCE, nonce, the right redirect URI under the prefix
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(prov.auth_url).query))
        assert q["redirect_uri"] == BASE + "auth/callback/google" and q["client_id"] == "g-client" and q["nonce"]
        assert prov.token_posts[0][1]["client_secret"] == "g-secret"
        # a write from another site is refused even with the cookie
        r = await cl.put("/api/rules", headers={**h, "Origin": "https://evil.example"}, json={"rules": []})
        assert r.status == 403
        # sign out
        r = await cl.post("/auth/logout", headers=h, allow_redirects=False)
        assert r.status == 303 and 'cvkit_session=""' in r.headers["Set-Cookie"]
        # a tampered cookie is no session
        assert (await cl.get("/api/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={val[:-2]}xx"})).status == 401
    go(make(), fn)


def test_domain_rule_and_unknown_email():
    async def fn(cl, prov):
        r = await signin(cl, prov, email="someone@example.com")
        val = cookies_from(r)[auth.SESSION_COOKIE][0]
        me = await (await cl.get("/api/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={val}"})).json()
        assert me["role"] == "reviewer" and not me["admin"]
        r = await signin(cl, prov, email="stranger@elsewhere.example")
        assert r.status == 403 and "Not authorised" in await r.text() and auth.SESSION_COOKIE not in cookies_from(r)
    go(make(), fn)


@pytest.mark.parametrize("case,claims,why", [
    ("bad nonce", {"nonce": "not-the-nonce"}, "nonce"),
    ("wrong audience", {"aud": "someone-elses-client"}, "another application"),
    ("expired", {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}, "expired"),
    ("wrong issuer", {"iss": "https://evil.example"}, "issuer"),
    ("unverified email", {"email_verified": False}, "confirm"),
])
def test_bad_id_tokens_are_refused(case, claims, why):
    async def fn(cl, prov):
        r = await signin(cl, prov, **claims)
        assert r.status == 400, case
        assert why in await r.text() and auth.SESSION_COOKIE not in cookies_from(r)
    go(make(), fn)


def test_wrong_key_and_bad_state_are_refused():
    async def fn(cl, prov):
        prov.sign_with = OTHER_KEY
        r = await signin(cl, prov)
        assert r.status == 400 and "doesn" in await r.text()
        prov.sign_with = KEY
        r = await signin(cl, prov, state="forged")
        assert r.status == 400 and "match" in await r.text()
        r = await cl.get("/auth/callback/google?code=the-code&state=x", allow_redirects=False)   # no sign-in cookie
        assert r.status == 400
    go(make(), fn)


def test_microsoft_common_endpoint_work_and_personal_accounts():
    async def fn(cl, prov):
        r = await signin(cl, prov, "microsoft")                        # work account, domain-verified email
        assert r.status == 303, await r.text()
        assert prov.token_posts[-1][1]["client_secret"] == "m-secret"
        r = await signin(cl, prov, "microsoft", xms_edov=None)          # work account, email not verified
        assert r.status == 400 and "work or school" in await r.text()
        r = await signin(cl, prov, "microsoft", tid=auth.CONSUMERS_TID, xms_edov=None, email="me@outlook.com",
                         iss=f"https://login.microsoftonline.com/{auth.CONSUMERS_TID}/v2.0")   # personal account
        assert r.status == 303
        r = await signin(cl, prov, "microsoft", iss="https://login.microsoftonline.com/another-tenant/v2.0")
        assert r.status == 400 and "issuer" in await r.text()          # iss must match the token's own tid
    go(make(), fn)


def test_microsoft_single_tenant_trusts_its_own_emails():
    async def fn(cl, prov):
        r = await signin(cl, prov, "microsoft", xms_edov=None)
        assert r.status == 303
    go(make(microsoft_tenant=WORK_TID), fn)


def test_per_user_sites():
    async def fn(cl, prov):
        r = await signin(cl, prov, email="guard@example.net")
        h = {"Cookie": f"{auth.SESSION_COOKIE}={cookies_from(r)[auth.SESSION_COOKIE][0]}"}
        me = await (await cl.get("/api/me", headers=h)).json()
        assert me["role"] == "viewer"
        ev = await (await cl.get("/api/events", headers=h)).json()
        assert [e["event_id"] for e in ev["events"]] == ["b1"]
        assert (await (await cl.get("/api/facets", headers=h)).json())["sites"] == ["site-b"]
        assert (await cl.get("/api/events?site=site-a", headers=h)).status == 404
        assert (await cl.get("/api/live/site-a/cam1", headers=h)).status == 404
        assert (await cl.get("/api/events/a1/clip", headers=h)).status == 404
        assert (await cl.get("/api/admin/sites", headers=h)).status == 403
    go(make(), fn)


def test_config_refuses_unsafe_set_ups():
    good = {"mode": "oidc", "providers": ["google"], "base_url": BASE, "google_client_id": "g",
            "users": {"a@example.com": "owner"}}
    assert auth.load(good, env=ENV).path == "/cvkit/"
    for bad, env in [({"base_url": "http://console.example/"}, ENV), ({"users": {}}, ENV),
                     ({"providers": ["github"]}, ENV), ({"google_client_id": ""}, ENV),
                     ({}, {**ENV, "CVKIT_SESSION_SECRET": "short"}), ({}, {"CVKIT_SESSION_SECRET": "s" * 40}),
                     ({"users": {"a@example.com": "admin"}}, ENV), ({"users": {"not an email": "owner"}}, ENV)]:
        with pytest.raises(ValueError):
            auth.load({**good, **bad}, env=env)
    assert auth.load({"mode": "none"}).mode == "none"


def test_signed_values_and_safe_next():
    k = b"k" * 32
    v = auth.sign({"e": "a@example.com", "exp": time.time() + 60}, k, "session")
    assert auth.unsign(v, k, "session")["e"] == "a@example.com"
    assert auth.unsign(v, k, "signin") is None                         # purpose-bound
    assert auth.unsign(v, b"x" * 32, "session") is None
    assert auth.unsign(auth.sign({"exp": time.time() - 1}, k, "session"), k, "session") is None
    assert auth.safe_next("/#events") == "#events"
    for evil in ("//evil.example/", "https://evil.example", "\\\\evil.example", "/\\evil.example", "javascript:alert(1)"):
        n = auth.safe_next(evil)          # always a path under base_url, never another host
        assert urllib.parse.urlsplit(BASE + n).netloc == "console.example" and "://" not in n
