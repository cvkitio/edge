"""Sign-in for cvkit-console: Google and Microsoft (OpenID Connect, authorization code + PKCE), a signed session
cookie, and a role per person from their verified email.

    [auth]
    mode = "oidc"                       # none (default: no sign-in; the public demo, or a tailnet-only console)
                                        # | basic (a proxy's HTTP basic auth, as before; see below) | oidc
    providers = ["google", "microsoft"]
    base_url = "https://console.example/cvkit/"   # where people reach the console; redirect URIs hang off it:
                                                  # <base_url>auth/callback/google and .../microsoft
    google_client_id = "<id>.apps.googleusercontent.com"
    microsoft_client_id = "<application (client) id>"
    microsoft_tenant = "common"         # common: work/school and personal accounts | organizations | consumers
                                        # | one tenant's id or domain
    session_hours = 12

    [auth.users]                        # verified email -> role; "*@domain" covers a domain; the exact address wins
    "owner@example.com" = "owner"
    "site-admin@example.com" = "owner"  # the site's administrator: owner, Admin tab included
    "*@example.com" = "reviewer"
    "guard@example.net" = { role = "reviewer", sites = ["site-b"] }    # only these sites

Secrets come from the environment, never the config: CVKIT_SESSION_SECRET (32+ random bytes, signs the cookie),
CVKIT_GOOGLE_CLIENT_SECRET, CVKIT_MICROSOFT_CLIENT_SECRET.

Emails: Google's must have ``email_verified``. Microsoft doesn't verify the ``email`` claim of work and school
accounts (a tenant's admin can type anything), so it counts only for personal accounts (the consumers tenant),
for a single configured tenant, for tenants in ``microsoft_trusted_tenants``, or when the token says the email's
domain is verified (optional claim ``xms_edov``). Anyone else is turned away with a page saying so.

``mode = "basic"`` keeps the old set-up working until the OAuth clients exist: a proxy (Traefik basicAuth) does the
login and puts the user name in ``user_header`` (Traefik: ``headerField``). That login is ``basic_role`` (default
owner: a site's one admin login gets everything, the Admin tab included), unless ``[auth.users]`` names it with
another role, e.g. ``"staff" = "reviewer"``. A request without the header (it didn't come through the proxy) gets the
console's own ``role``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field

ROLES = ("owner", "reviewer", "viewer")
MODES = ("none", "basic", "oidc")
CONSUMERS_TID = "9188040d-6c67-4c5b-b112-36a304b66dad"   # Microsoft's tenant for personal accounts
SESSION_COOKIE = "cvkit_session"
STATE_COOKIE = "cvkit_signin"
GOOGLE_DISCOVERY = "https://accounts.google.com/.well-known/openid-configuration"
MS_DISCOVERY = "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"


@dataclass
class User:
    role: str
    sites: list[str] = field(default_factory=list)    # [] = every site the console shows


@dataclass
class AuthConfig:
    mode: str = "none"
    providers: list[str] = field(default_factory=list)
    base_url: str = ""
    google_client_id: str = ""
    microsoft_client_id: str = ""
    microsoft_tenant: str = "common"
    microsoft_trusted_tenants: list[str] = field(default_factory=list)
    session_hours: float = 12
    user_header: str = "X-WebAuth-User"     # basic mode: the header the proxy puts the login in
    basic_role: str = "owner"               # basic mode: the role of a login [auth.users] doesn't name
    users: dict[str, User] = field(default_factory=dict)
    session_secret: bytes = b""
    secrets_: dict[str, str] = field(default_factory=dict)   # provider -> client secret (from the environment)

    @property
    def path(self) -> str:
        """The cookie path: the base URL's path, so a console under a prefix doesn't see another's cookie."""
        return urllib.parse.urlsplit(self.base_url).path or "/"

    @property
    def secure(self) -> bool:
        return self.base_url.startswith("https://")

    def redirect_uri(self, provider: str) -> str:
        return f"{self.base_url}auth/callback/{provider}"

    def user(self, email: str) -> User | None:
        email = email.strip().lower()
        if not email:
            return None
        if email in self.users:
            return self.users[email]
        domain = email.rsplit("@", 1)[-1] if "@" in email else ""
        return self.users.get(f"*@{domain}") if domain else None


def load(d: dict, env=os.environ) -> AuthConfig:
    """The [auth] table (plus [auth.users]); raises ValueError on anything that would leave it open by mistake."""
    a = dict(d or {})
    users_raw = a.pop("users", {}) or {}
    cfg = AuthConfig(**{k: v for k, v in a.items() if k in AuthConfig.__dataclass_fields__
                        and k not in ("users", "session_secret", "secrets_")})
    if cfg.mode not in MODES:
        raise ValueError(f"[auth] mode must be one of {', '.join(MODES)}, not {cfg.mode!r}")
    for k, v in users_raw.items():
        u = User(role=v) if isinstance(v, str) else User(role=str(v.get("role", "")), sites=[str(s) for s in v.get("sites", [])])
        if u.role not in ROLES:
            raise ValueError(f"[auth.users] {k}: role must be one of {', '.join(ROLES)}")
        if not re.fullmatch(r"(\*|[^@\s*]+)@[^@\s*]+", k) and not (cfg.mode == "basic" and re.fullmatch(r"[^@\s*]{1,64}", k)):
            raise ValueError(f"[auth.users] {k!r}: an email address, or *@domain")
        cfg.users[k.lower()] = u
    if cfg.mode == "oidc":
        if not cfg.providers or any(p not in ("google", "microsoft") for p in cfg.providers):
            raise ValueError('[auth] providers: one or both of "google", "microsoft"')
        if not re.fullmatch(r"https?://[^/\s]+(/[^\s]*)?", cfg.base_url):
            raise ValueError("[auth] base_url: the console's address, e.g. https://console.example/")
        if not cfg.base_url.endswith("/"):
            cfg.base_url += "/"
        if not cfg.base_url.startswith("https://") and not re.match(r"http://(localhost|127\.0\.0\.1)[:/]", cfg.base_url):
            raise ValueError("[auth] base_url must be https:// (the session cookie is Secure)")
        secret = env.get("CVKIT_SESSION_SECRET", "")
        if len(secret) < 32:
            raise ValueError("CVKIT_SESSION_SECRET: set it to 32 or more random characters")
        cfg.session_secret = secret.encode()
        for p in cfg.providers:
            if not getattr(cfg, f"{p}_client_id"):
                raise ValueError(f"[auth] {p}_client_id is missing")
            s = env.get(f"CVKIT_{p.upper()}_CLIENT_SECRET", "")
            if not s:
                raise ValueError(f"CVKIT_{p.upper()}_CLIENT_SECRET is not set")
            cfg.secrets_[p] = s
        if not cfg.users:
            raise ValueError("[auth.users]: nobody could sign in; map at least one email to a role")
    if cfg.mode == "basic" and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", cfg.user_header):
        raise ValueError("[auth] user_header must be a header name")
    if cfg.basic_role not in ROLES:
        raise ValueError(f"[auth] basic_role must be one of {', '.join(ROLES)}")
    return cfg


# -- signed cookies ------------------------------------------------------------------------------------------
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(payload: dict, key: bytes, purpose: str) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = hmac.new(key, f"{purpose}.{body}".encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def unsign(value: str, key: bytes, purpose: str, now: float | None = None) -> dict | None:
    """The payload if the signature is good and it hasn't expired (``exp``), else None."""
    try:
        body, mac = value.split(".", 1)
        want = hmac.new(key, f"{purpose}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _unb64(mac)):
            return None
        d = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    return d if isinstance(d, dict) and float(d.get("exp", 0)) > (now or time.time()) else None


# -- OpenID Connect ------------------------------------------------------------------------------------------
class SignInError(Exception):
    """Something about the sign-in was wrong; the message is safe to show."""


class OIDC:
    """Discovery, the authorization redirect (with PKCE and a nonce), the code exchange and id_token checks.

    HTTP goes through ``get_json`` and ``post_form`` so tests can stand in for the providers."""

    def __init__(self, cfg: AuthConfig, http=None):
        self.cfg, self.http = cfg, http
        self._disc: dict[str, tuple[float, dict]] = {}
        self._keys: dict[str, tuple[float, dict]] = {}   # jwks_uri -> (fetched, {kid: jwk})

    async def get_json(self, url: str) -> dict:
        import aiohttp
        async with self.http.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def post_form(self, url: str, data: dict) -> dict:
        import aiohttp
        async with self.http.post(url, data=data, timeout=aiohttp.ClientTimeout(total=10)) as r:
            d = await r.json(content_type=None)
            if r.status >= 400:
                raise SignInError(f"the provider refused the sign-in code ({d.get('error', r.status)})")
            return d

    def discovery_url(self, provider: str) -> str:
        if provider == "google":
            return GOOGLE_DISCOVERY
        return MS_DISCOVERY.format(tenant=self.cfg.microsoft_tenant)

    async def discovery(self, provider: str) -> dict:
        hit = self._disc.get(provider)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        d = await self.get_json(self.discovery_url(provider))
        self._disc[provider] = (time.time(), d)
        return d

    async def key(self, jwks_uri: str, kid: str) -> dict:
        hit = self._keys.get(jwks_uri)
        if not hit or kid not in hit[1] and time.time() - hit[0] > 60:   # new key (rotation): fetch, at most once a minute
            d = await self.get_json(jwks_uri)
            hit = (time.time(), {k.get("kid"): k for k in d.get("keys", [])})
            self._keys[jwks_uri] = hit
        if kid not in hit[1]:
            raise SignInError("the sign-in token was signed with a key the provider doesn't publish")
        return hit[1][kid]

    async def start(self, provider: str, next_: str = "") -> tuple[str, str]:
        """(the provider's authorization URL, the value of the short-lived sign-in cookie)."""
        d = await self.discovery(provider)
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        q = {"response_type": "code", "client_id": getattr(self.cfg, f"{provider}_client_id"),
             "redirect_uri": self.cfg.redirect_uri(provider), "scope": "openid email profile", "state": state,
             "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account"}
        cookie = sign({"p": provider, "s": state, "n": nonce, "v": verifier, "next": safe_next(next_),
                       "exp": time.time() + 600}, self.cfg.session_secret, "signin")
        return f"{d['authorization_endpoint']}?{urllib.parse.urlencode(q)}", cookie

    async def finish(self, provider: str, query: dict, cookie: str) -> tuple[dict, str]:
        """Check the callback against the sign-in cookie, swap the code for tokens, verify the id_token.
        Returns (claims, next)."""
        st = unsign(cookie or "", self.cfg.session_secret, "signin")
        if not st or st.get("p") != provider:
            raise SignInError("the sign-in took too long or started in another browser; try again")
        if query.get("error"):
            raise SignInError(f"the provider said: {query.get('error_description') or query['error']}")
        if not hmac.compare_digest(str(query.get("state", "")), st["s"]):
            raise SignInError("the sign-in reply doesn't match this browser's sign-in; try again")
        if not query.get("code"):
            raise SignInError("the provider sent no sign-in code")
        d = await self.discovery(provider)
        tok = await self.post_form(d["token_endpoint"], {
            "grant_type": "authorization_code", "code": query["code"], "redirect_uri": self.cfg.redirect_uri(provider),
            "client_id": getattr(self.cfg, f"{provider}_client_id"), "client_secret": self.cfg.secrets_[provider],
            "code_verifier": st["v"]})
        if not tok.get("id_token"):
            raise SignInError("the provider sent no id_token")
        claims = await self.verify(provider, tok["id_token"], st["n"], d)
        return claims, st.get("next", "")

    async def verify(self, provider: str, token: str, nonce: str, d: dict) -> dict:
        import jwt   # PyJWT; only needed with sign-in on
        try:
            head = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise SignInError("the id_token isn't a JWT") from None
        if head.get("alg") != "RS256":
            raise SignInError("the id_token isn't RS256-signed")
        jwk = await self.key(d["jwks_uri"], head.get("kid", ""))
        try:
            claims = jwt.decode(token, key=jwt.PyJWK(jwk, algorithm="RS256").key, algorithms=["RS256"],
                                audience=getattr(self.cfg, f"{provider}_client_id"), leeway=60,
                                options={"require": ["exp", "iat", "aud", "iss", "sub"]})
        except jwt.ExpiredSignatureError:
            raise SignInError("the id_token has expired; try again") from None
        except jwt.InvalidAudienceError:
            raise SignInError("the id_token is for another application") from None
        except jwt.PyJWTError as ex:
            raise SignInError(f"the id_token doesn't check out ({type(ex).__name__})") from None
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise SignInError("the id_token's nonce doesn't match this sign-in")
        want = d.get("issuer", "")
        if provider == "microsoft":       # common/organizations: the issuer has {tenantid} in it
            want = want.replace("{tenantid}", str(claims.get("tid", "")))
        ok_iss = {want} | ({"accounts.google.com", "https://accounts.google.com"} if provider == "google" else set())
        if claims.get("iss") not in ok_iss:
            raise SignInError("the id_token comes from an unexpected issuer")
        return claims

    def email(self, provider: str, claims: dict) -> str:
        """The person's verified email, or SignInError."""
        email = str(claims.get("email") or "").strip().lower()
        if provider == "google":
            if not email or claims.get("email_verified") is not True:
                raise SignInError("Google didn't confirm this account's email address")
            return email
        tid = str(claims.get("tid", ""))
        tenant = self.cfg.microsoft_tenant.lower()
        single = tenant not in ("common", "organizations", "consumers")
        if not email:
            raise SignInError("Microsoft sent no email address for this account (add the optional 'email' claim)")
        if (tid == CONSUMERS_TID or claims.get("xms_edov") in (True, "1", "true")
                or tid in self.cfg.microsoft_trusted_tenants or (single and tid.lower() == tenant)):
            return email
        raise SignInError("Microsoft didn't confirm that this work or school account owns its email address")


def safe_next(n: str) -> str:
    """Where to go after signing in, relative to base_url only (never another host)."""
    n = str(n or "").lstrip("/\\")
    return n if re.fullmatch(r"[A-Za-z0-9._~/#?=&%-]{0,200}", n) and "//" not in n else ""


# -- pages ---------------------------------------------------------------------------------------------------
PAGE_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                                           "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"}

_G_LOGO = ('<svg width="20" height="20" viewBox="0 0 48 48" aria-hidden="true">'
           '<path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>'
           '<path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>'
           '<path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>'
           '<path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/></svg>')
_MS_LOGO = ('<svg width="21" height="21" viewBox="0 0 21 21" aria-hidden="true"><rect x="1" y="1" width="9" height="9" fill="#F25022"/>'
            '<rect x="11" y="1" width="9" height="9" fill="#7FBA00"/><rect x="1" y="11" width="9" height="9" fill="#00A4EF"/>'
            '<rect x="11" y="11" width="9" height="9" fill="#FFB900"/></svg>')

_STYLE = """
body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #f4f5f7; color: #1d2330;
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
@media (prefers-color-scheme: dark) { body { background: #12151b; color: #e6e8ec; } .card { background: #1b1f27 !important; border-color: #2a303b !important; } }
.card { background: #fff; border: 1px solid #e1e4e8; border-radius: 14px; padding: 32px 28px; width: min(360px, calc(100vw - 32px));
  box-shadow: 0 8px 30px rgba(0,0,0,.08); display: grid; gap: 14px; }
h1 { font-size: 20px; margin: 0; } p { margin: 0; color: #5b6472; } .err { color: #b42318; }
a.gsi { display: flex; align-items: center; justify-content: center; gap: 10px; height: 40px; padding: 0 12px; border-radius: 20px;
  border: 1px solid #747775; background: #fff; color: #1f1f1f; text-decoration: none;
  font: 500 14px/20px Roboto, Arial, sans-serif; letter-spacing: .25px; }
a.gsi:hover { background: #f7f8f8; } a.gsi:focus-visible, a.msi:focus-visible { outline: 2px solid #0b57d0; outline-offset: 2px; }
a.msi { display: flex; align-items: center; justify-content: center; gap: 12px; height: 41px; padding: 0 12px;
  border: 1px solid #8c8c8c; border-radius: 0; background: #fff; color: #5e5e5e; text-decoration: none;
  font: 600 15px "Segoe UI", system-ui, sans-serif; }
a.msi:hover { background: #f3f3f3; }
form { margin: 0; } button.link { background: none; border: 0; padding: 0; color: #0b57d0; font: inherit; cursor: pointer; text-decoration: underline; }
"""


def page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><title>{html.escape(title)} - cvkit console</title><style>{_STYLE}</style></head>'
            f'<body><main class="card">{body}</main></body></html>')


def signin_page(providers: list[str], next_: str = "", error: str = "") -> str:
    q = f"?next={urllib.parse.quote(safe_next(next_))}" if safe_next(next_) else ""
    btn = {"google": f'<a class="gsi" href="start/google{q}">{_G_LOGO}<span>Sign in with Google</span></a>',
           "microsoft": f'<a class="msi" href="start/microsoft{q}">{_MS_LOGO}<span>Sign in with Microsoft</span></a>'}
    err = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    return page("Sign in", "<h1>cvkit console</h1><p>Sign in to see your sites' cameras and events.</p>" + err
                + "".join(btn[p] for p in providers))


def refused_page(email: str) -> str:
    return page("Not authorised", f"<h1>Not authorised</h1><p>You signed in as <strong>{html.escape(email)}</strong>, "
                "but that account doesn't have access to this console.</p><p>Ask the person who runs it to add you, "
                'or sign in with another account.</p><form method="post" action="logout"><button class="link">'
                "Sign in with another account</button></form>")
