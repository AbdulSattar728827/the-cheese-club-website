"""security.py - the website's protective layer (installed by main.py with security.install(app, ...)).

  * Security headers on every response: no framing by other sites, no MIME sniffing, a strict referrer policy,
    HTTPS-only (HSTS) when served over HTTPS, and a content policy listing the only outside sites pages may use.
    CSP_MODE=report (Railway variable) switches the content policy to report-only without a code change.
  * Rate limits (in memory; the website runs as one process): write actions per member, searches and login per visitor.
  * Request size limit: bodies over 64 KB are refused before they are read (and bodies of unknown size are refused).
  * Startup check of the secret variables (warnings reach #website-exception-logs through the normal error log).
  * clean_text(): removes invisible characters and Discord mention syntax from text members choose (team names).
"""
import os
import re
import time
import unicodedata

from starlette.responses import JSONResponse

MAX_BODY_BYTES = 64 * 1024

# (method, path pattern, limit per minute, key) - first match wins. key: "user" = the logged-in member, else the visitor's IP
RATE_RULES = [
    ("POST", re.compile(r"^/api/client-error$"), None, None),          # has its own limit in main.py
    ("GET", re.compile(r"^/auth/(login|callback)$"), 20, "ip"),
    ("GET", re.compile(r"^/api/(members|matches)$"), 90, "ip"),        # only counted when ?search= is used (see below)
    ("*", re.compile(r"^/api/tournaments/\d+/admin$"), 120, "user"),   # admins clicking through a tournament
    ("*", re.compile(r"^/api/"), 60, "user"),                          # every other write action
]
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

CSP = "; ".join([
    "default-src 'self'",
    # pages use inline <script> blocks and onclick= attributes, so inline scripts stay allowed; outside scripts are limited
    "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: blob: https:",
    "connect-src 'self' https://cloudflareinsights.com https://static.cloudflareinsights.com",
    "frame-ancestors 'none'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
])


def _client_ip(scope, headers: dict) -> str:
    """The visitor's address: the first X-Forwarded-For entry (same rule the error reporter uses), else the socket."""
    fwd = headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    client = scope.get("client")
    return client[0] if client else "?"


class _Limiter:
    def __init__(self):
        self.hits = {}

    def allow(self, key, limit: int) -> bool:
        now = time.monotonic()
        recent = [t for t in self.hits.get(key, ()) if now - t < 60]
        if len(recent) >= limit:
            self.hits[key] = recent
            return False
        recent.append(now)
        self.hits[key] = recent
        if len(self.hits) > 20000:                      # never grows without bound
            cutoff = now - 60
            self.hits = {k: v for k, v in self.hits.items() if v and v[-1] > cutoff}
        return True


class SecurityMiddleware:
    """Plain ASGI middleware: size limit and rate limit before the app runs, headers on the way out."""

    def __init__(self, app, user_of=None, csp_mode=None):
        self.app = app
        self.user_of = user_of                          # callable(cookie header dict) -> member id or None
        self.limiter = _Limiter()
        self.csp_mode = (csp_mode or os.getenv("CSP_MODE", "enforce")).strip().lower()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        method, path = scope["method"], scope["path"]

        # 1. request size
        length = headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
            return await self._refuse(scope, receive, send, 413, "That request is too large.")
        if not length and "chunked" in headers.get("transfer-encoding", "").lower():
            return await self._refuse(scope, receive, send, 411, "Send the request with its size (Content-Length).")

        # 2. rate limit
        rule = self._rule(method, path, scope)
        if rule:
            limit, kind, idx = rule
            who = None
            if kind == "user" and self.user_of:
                try:
                    who = self.user_of(headers)
                except Exception:
                    who = None
            key = (idx, who or "ip:" + _client_ip(scope, headers))      # each rule counts separately
            if not self.limiter.allow(key, limit):
                return await self._refuse(scope, receive, send, 429, "Too many requests. Wait a minute and try again.",
                                          extra=[(b"retry-after", b"60")])

        # 3. headers on the response
        https = headers.get("x-forwarded-proto", scope.get("scheme", "http")).split(",")[0].strip() == "https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                h = list(message.get("headers") or [])
                have = {k.lower() for k, _ in h}
                for k, v in self._security_headers(https):
                    if k not in have:
                        h.append((k, v))
                message["headers"] = h
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _rule(self, method, path, scope):
        for idx, (m, pattern, limit, kind) in enumerate(RATE_RULES):
            if not pattern.match(path):
                continue
            if m == "GET":
                if method != "GET":
                    continue
                if path.startswith("/api/") and b"search=" not in (scope.get("query_string") or b""):
                    return None                     # plain list loads (and page polling) are not limited
                return (limit, kind, idx) if limit else None
            if method not in WRITE_METHODS:
                return None
            return (limit, kind, idx) if limit else None
        return None

    def _security_headers(self, https: bool):
        out = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"strict-origin-when-cross-origin"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
            (b"cross-origin-opener-policy", b"same-origin"),
            (b"content-security-policy-report-only" if self.csp_mode == "report" else b"content-security-policy",
             CSP.encode()),
        ]
        if https:
            out.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
        return out

    async def _refuse(self, scope, receive, send, status, text, extra=None):
        resp = JSONResponse({"detail": text}, status_code=status)
        for k, v in extra or []:
            resp.raw_headers.append((k, v))
        for k, v in self._security_headers(False):
            resp.raw_headers.append((k, v))
        await resp(scope, receive, send)


def install(app, user_of=None):
    app.add_middleware(SecurityMiddleware, user_of=user_of)


# ── startup check ─────────────────────────────────────────────────────────────

def config_warnings() -> list:
    """Problems with the website's Railway variables, written for the admin to act on."""
    out = []
    session, public = os.getenv("SESSION_SECRET", ""), os.getenv("PUBLIC_ID_SECRET", "")
    login_on = bool(os.getenv("DISCORD_CLIENT_ID") and os.getenv("DISCORD_CLIENT_SECRET"))
    if login_on and not session:
        out.append("SESSION_SECRET is not set: logins are signed with a key derived from PUBLIC_ID_SECRET. "
                   "Set SESSION_SECRET to its own long random value.")
    elif login_on and len(session) < 32:
        out.append("SESSION_SECRET is shorter than 32 characters: use a long random value "
                   "(python -c \"import secrets; print(secrets.token_hex(32))\").")
    if not public:
        out.append("PUBLIC_ID_SECRET is not set: profile links depend on the database password.")
    elif len(public) < 32:
        out.append("PUBLIC_ID_SECRET is shorter than 32 characters: use a long random value.")
    if session and public and session == public:
        out.append("SESSION_SECRET and PUBLIC_ID_SECRET are the same: give each its own value.")
    site = os.getenv("SITE_URL", "")
    if not site:
        out.append("SITE_URL is not set: set it to the website's https address (it is used for login and links).")
    elif not site.startswith("https://"):
        out.append("SITE_URL doesn't start with https://.")
    if not [x for x in os.getenv("ADMIN_DISCORD_IDS", "").split(",") if x.strip()]:
        out.append("ADMIN_DISCORD_IDS is empty: nobody can manage tournaments.")
    return out


# ── text members choose ───────────────────────────────────────────────────────

_KEEP_FORMAT = {"\u200d", "\ufe0f"}          # joiners used inside emoji


def clean_text(value, limit: int) -> str:
    """Single line, no invisible characters, no Discord mention syntax (@, <, >, `), at most `limit` characters."""
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(ch for ch in text if ch in _KEEP_FORMAT or unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp"))
    text = re.sub(r"[@<>`]", "", text)
    return " ".join(text.split())[:limit]
