from decimal import Decimal
import os
import re
import json
import time
import hmac
import asyncio
import hashlib
import logging
import secrets
import html
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

import asyncpg
import httpx
import security
import queue_room
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse

log = logging.getLogger("cheese_club")

DATABASE_URL = os.getenv("DATABASE_URL")
pool: Optional[asyncpg.Pool] = None
http_client: Optional[httpx.AsyncClient] = None

AOE4WORLD_API = "https://aoe4world.com/api/v0"
RATING_CACHE_SECONDS = 1800        # good results and "player not found" answers
RATING_RETRY_SECONDS = 300         # temporary failures (timeouts, 5xx, rate limits)
RATING_CACHE_MAX_ENTRIES = 5000
_rating_cache: dict = {}           # profile_id -> (expires_at, result)
_rating_semaphore = asyncio.Semaphore(8)
EMPTY_RATINGS = {"solo_elo": None, "team_elo": None}

# Website admins (tournament management): comma-separated Discord IDs.
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_DISCORD_IDS", "").split(",") if x.strip()}

TOURNAMENT_TABLES = [
    """CREATE TABLE IF NOT EXISTS tournaments (
        id SERIAL PRIMARY KEY, guild_id TEXT, name TEXT NOT NULL, description TEXT,
        mode TEXT NOT NULL DEFAULT '1v1', format TEXT NOT NULL DEFAULT 'single',
        max_players INTEGER NOT NULL DEFAULT 8, starts_at TIMESTAMPTZ NOT NULL,
        checkin_minutes INTEGER NOT NULL DEFAULT 30,
        bo_default INTEGER NOT NULL DEFAULT 1, bo_semi INTEGER NOT NULL DEFAULT 3, bo_final INTEGER NOT NULL DEFAULT 5,
        rules TEXT, prizes TEXT, status TEXT NOT NULL DEFAULT 'signup',
        winner_id TEXT, runner_up_id TEXT, created_by TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
        checkin_notified BOOLEAN NOT NULL DEFAULT FALSE
    )""",
    """CREATE TABLE IF NOT EXISTS tournament_players (
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL, signed_up_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        checked_in_at TIMESTAMPTZ, status TEXT NOT NULL DEFAULT 'registered',
        seed INTEGER, rating INTEGER, PRIMARY KEY (tournament_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS tournament_matches (
        id SERIAL PRIMARY KEY,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        round INTEGER NOT NULL, slot INTEGER NOT NULL, round_name TEXT NOT NULL, best_of INTEGER NOT NULL,
        p1_id TEXT, p2_id TEXT, p1_seed INTEGER, p2_seed INTEGER,
        p1_score INTEGER NOT NULL DEFAULT 0, p2_score INTEGER NOT NULL DEFAULT 0,
        winner_id TEXT, status TEXT NOT NULL DEFAULT 'pending', note TEXT,
        p1_ready_at TIMESTAMPTZ, p2_ready_at TIMESTAMPTZ, announced BOOLEAN NOT NULL DEFAULT FALSE,
        ready_since TIMESTAMPTZ, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), finished_at TIMESTAMPTZ,
        next_match_id INTEGER, next_slot INTEGER, UNIQUE (tournament_id, round, slot)
    )""",
    # Random Team 3v3 settings on the shared tournaments table
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS rounds INTEGER NOT NULL DEFAULT 5",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS points_win NUMERIC NOT NULL DEFAULT 1",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS points_bye NUMERIC NOT NULL DEFAULT 0.5",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS round_maps TEXT[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS map_pool TEXT[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS current_round INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS third_id TEXT",
    """CREATE TABLE IF NOT EXISTS aoe_match_actions (
        id SERIAL PRIMARY KEY, guild_id TEXT, match_id INTEGER NOT NULL, user_id TEXT NOT NULL, action TEXT NOT NULL,
        winner_user TEXT, status TEXT NOT NULL DEFAULT 'pending', message TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), processed_at TIMESTAMPTZ
    )""",
    "ALTER TABLE aoe_match_actions ADD COLUMN IF NOT EXISTS payload JSONB",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS roster_locked_at TIMESTAMPTZ",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS map_mode TEXT",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS map_bans INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS game_maps TEXT[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS civ_bans INTEGER",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS civ_unique TEXT NOT NULL DEFAULT 'off'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS noshow_minutes INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS seeding TEXT NOT NULL DEFAULT 'rating'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS third_place BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE tournament_players ADD COLUMN IF NOT EXISTS manual_seed INTEGER",
    "ALTER TABLE tournament_matches ADD COLUMN IF NOT EXISTS ready_by TIMESTAMPTZ",
    "ALTER TABLE tournament_matches ADD COLUMN IF NOT EXISTS loser_next_match_id INTEGER",
    "ALTER TABLE tournament_matches ADD COLUMN IF NOT EXISTS loser_next_slot INTEGER",
    "ALTER TABLE tournament_matches ADD COLUMN IF NOT EXISTS is_third BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS round_times TIMESTAMPTZ[] NOT NULL DEFAULT '{}'",
    """CREATE TABLE IF NOT EXISTS tournament_team_matches (
        id SERIAL PRIMARY KEY,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        round INTEGER NOT NULL, match_no INTEGER NOT NULL,
        team1 TEXT[] NOT NULL, team2 TEXT[] NOT NULL, team1_avg INTEGER, team2_avg INTEGER, map TEXT,
        status TEXT NOT NULL DEFAULT 'ready', winner_team SMALLINT, aoe_match_id INTEGER,
        ready_ids TEXT[] NOT NULL DEFAULT '{}', announced BOOLEAN NOT NULL DEFAULT FALSE, note TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ, UNIQUE (tournament_id, round, match_no)
    )""",
    """CREATE TABLE IF NOT EXISTS tournament_round_byes (
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        round INTEGER NOT NULL, user_id TEXT NOT NULL, substituted_into INTEGER,
        PRIMARY KEY (tournament_id, round, user_id)
    )""",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS team_size INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS min_rating INTEGER",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS max_rating INTEGER",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS ffa_points INTEGER[] NOT NULL DEFAULT '{8,6,4,3,2,1,0,0}'",
    "ALTER TABLE tournament_matches ADD COLUMN IF NOT EXISTS ready_ids TEXT[] NOT NULL DEFAULT '{}'",
    """CREATE TABLE IF NOT EXISTS tournament_teams (
        id SERIAL PRIMARY KEY,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        name TEXT NOT NULL, captain_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'forming',
        checked_in_at TIMESTAMPTZ, seed INTEGER, rating INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    "ALTER TABLE tournament_teams ADD COLUMN IF NOT EXISTS manual_seed INTEGER",  # after CREATE TABLE tournament_teams, so a new database works
    """CREATE TABLE IF NOT EXISTS tournament_team_members (
        team_id INTEGER NOT NULL REFERENCES tournament_teams(id) ON DELETE CASCADE,
        tournament_id INTEGER NOT NULL, user_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'invited',
        invited_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), responded_at TIMESTAMPTZ,
        PRIMARY KEY (team_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS tournament_ffa_matches (
        id SERIAL PRIMARY KEY,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        round INTEGER NOT NULL, players TEXT[] NOT NULL, map TEXT,
        status TEXT NOT NULL DEFAULT 'ready', ready_ids TEXT[] NOT NULL DEFAULT '{}',
        announced BOOLEAN NOT NULL DEFAULT FALSE, thread_id TEXT,
        placements JSONB, reported_by TEXT, confirmations TEXT[] NOT NULL DEFAULT '{}', disputes TEXT[] NOT NULL DEFAULT '{}',
        note TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ, UNIQUE (tournament_id, round)
    )""",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS civs JSONB",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS civ_phase TEXT",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS claims JSONB NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS dnf TEXT[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS vc_ids JSONB NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS bans JSONB NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS picks JSONB NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournament_ffa_matches ADD COLUMN IF NOT EXISTS civ_announced TEXT[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS ffa_unique_civs BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS ffa_civ_bans BOOLEAN NOT NULL DEFAULT FALSE",
    """CREATE TABLE IF NOT EXISTS tournament_standins (
        id SERIAL PRIMARY KEY,
        tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
        round INTEGER NOT NULL, match_id INTEGER, absent_user TEXT NOT NULL, standin_user TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS tournament_admin_log (
        id SERIAL PRIMARY KEY, tournament_id INTEGER, admin_id TEXT NOT NULL, action TEXT NOT NULL,
        detail JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    # Round start: 'auto' (the next round opens when the one before finishes) or 'manual' (only its time or an admin opens it)
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS round_start TEXT NOT NULL DEFAULT 'auto'",
    "ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS bracket_round_open INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS tournament_games (
        id SERIAL PRIMARY KEY,
        tmatch_id INTEGER NOT NULL REFERENCES tournament_matches(id) ON DELETE CASCADE,
        aoe_match_id INTEGER UNIQUE, game_no INTEGER NOT NULL, winner_id TEXT,
        status TEXT NOT NULL DEFAULT 'playing', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
]

# Members who asked not to appear on the website (see the privacy page).
# Comma-separated Discord IDs in the HIDDEN_DISCORD_IDS variable.
_ENV_HIDDEN = {x.strip() for x in os.getenv("HIDDEN_DISCORD_IDS", "").split(",") if x.strip()}
# Kept up to date in place (see refresh_hidden) so every "in HIDDEN_IDS" check sees
# both the HIDDEN_DISCORD_IDS variable and members' own "Hide my profile" setting.
HIDDEN_IDS = set(_ENV_HIDDEN)


def visible(rows):
    """Drop rows belonging to hidden members."""
    return [r for r in rows if str(r["user_id"]) not in HIDDEN_IDS]

# Voice-time totals, shared by every endpoint so all pages agree.
# A member's total comes from vc_stats; members who only have session rows
# in vc_logs fall back to the sum of those sessions.
VC_TOTALS_CTE = """
    vc_stats_totals AS (
        SELECT user_id, SUM(total_secs)::float AS total_secs
        FROM vc_stats GROUP BY user_id
    ),
    vc_log_totals AS (
        SELECT user_id, SUM(duration_s)::float AS total_secs
        FROM vc_logs GROUP BY user_id
    ),
    vc AS (
        SELECT COALESCE(vs.user_id, vl.user_id) AS user_id,
               COALESCE(vs.total_secs, vl.total_secs, 0)::float AS total_secs
        FROM vc_stats_totals vs
        FULL OUTER JOIN vc_log_totals vl ON vl.user_id = vs.user_id
    )
"""


# ---------------------------------------------------------------------------
# Public member IDs
# Discord IDs never leave the server. Each member gets a stable public ID made
# by encrypting the Discord ID with a keyed 64-bit Feistel cipher, so it can be
# turned back into the Discord ID here but cannot be reversed by visitors.
# ---------------------------------------------------------------------------
def _id_secret() -> bytes:
    configured = os.getenv("PUBLIC_ID_SECRET")
    if configured:
        return configured.encode()
    if DATABASE_URL:
        log.warning("PUBLIC_ID_SECRET is not set; deriving public member IDs from DATABASE_URL. "
                    "Set PUBLIC_ID_SECRET so profile links survive a database password change.")
        return hashlib.sha256(b"cheese-club-public-id:" + DATABASE_URL.encode()).digest()
    log.warning("PUBLIC_ID_SECRET is not set; public member IDs will change on every restart.")
    return secrets.token_bytes(32)


_ID_KEY = _id_secret()
_ID_ROUNDS = 6
_PUBLIC_ID_RE = re.compile(r"^p[0-9a-f]{16}$")
_DISCORD_ID_RE = re.compile(r"^\d{5,20}$")


def _round(i: int, half: int) -> int:
    digest = hmac.new(_ID_KEY, bytes([i]) + half.to_bytes(4, "big"), hashlib.sha256).digest()
    return int.from_bytes(digest[:4], "big")


def to_public_id(discord_id) -> Optional[str]:
    if discord_id is None:
        return None
    value = str(discord_id)
    if not _DISCORD_ID_RE.match(value) or int(value) >= 2**64:
        return None
    n = int(value)
    left, right = n >> 32, n & 0xFFFFFFFF
    for i in range(_ID_ROUNDS):
        left, right = right, left ^ _round(i, right)
    return "p" + format((left << 32) | right, "016x")


def from_public_id(public_id: str) -> Optional[str]:
    """Accept a public ID (or, for old shared links, a raw Discord ID) and return the Discord ID."""
    value = (public_id or "").strip().lower()
    if _DISCORD_ID_RE.match(value):
        return value
    if not _PUBLIC_ID_RE.match(value):
        return None
    n = int(value[1:], 16)
    left, right = n >> 32, n & 0xFFFFFFFF
    for i in reversed(range(_ID_ROUNDS)):
        left, right = right ^ _round(i, left), left
    return str((left << 32) | right)


def id_hint(discord_id) -> str:
    value = str(discord_id or "")
    return value if len(value) <= 4 else value[:4] + "*" * (len(value) - 4)


def publicize(row) -> dict:
    """Replace a row's raw Discord user_id with a public ID and a masked hint."""
    item = dict(row)
    raw = item.pop("user_id", None)
    item["user_id"] = to_public_id(raw)
    item["id_hint"] = id_hint(raw)
    return item


def like_pattern(text: str) -> str:
    """Escape LIKE wildcards so a search for '50%' or 'a_b' is taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def clean_search(search: str, max_len: int) -> str:
    return (search or "").strip()[:max_len]


# ---------------------------------------------------------------------------
# AoE4World ratings
# ---------------------------------------------------------------------------
def _prune_rating_cache(now: float) -> None:
    if len(_rating_cache) <= RATING_CACHE_MAX_ENTRIES:
        return
    for key in [k for k, (expires, _) in _rating_cache.items() if expires <= now]:
        _rating_cache.pop(key, None)
    while len(_rating_cache) > RATING_CACHE_MAX_ENTRIES:
        _rating_cache.pop(next(iter(_rating_cache)))


async def aoe4world_ratings(profile_id):
    """Fetch and cache current official AoE4World Solo and Team Ranked ratings."""
    if not profile_id:
        return dict(EMPTY_RATINGS)
    key = str(profile_id)
    cached = _rating_cache.get(key)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    async with _rating_semaphore:
        now = time.monotonic()
        cached = _rating_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
        previous = cached[1] if cached else None
        try:
            client = http_client or httpx.AsyncClient(timeout=10.0, follow_redirects=True)
            try:
                response = await client.get(f"{AOE4WORLD_API}/players/{key}")
            finally:
                if client is not http_client:
                    await client.aclose()
            if response.status_code == 404:
                # The profile does not exist; no point asking again for a while.
                result = dict(EMPTY_RATINGS)
                _rating_cache[key] = (now + RATING_CACHE_SECONDS, result)
                return result
            response.raise_for_status()
            modes = response.json().get("modes") or {}
            result = {
                "solo_elo": (modes.get("rm_solo") or {}).get("rating"),
                "team_elo": (modes.get("rm_team") or {}).get("rating"),
            }
            _rating_cache[key] = (now + RATING_CACHE_SECONDS, result)
            return result
        except Exception:
            # Keep serving the last good value, and wait before retrying so a slow
            # or rate-limited AoE4World is not hit again on every page load.
            result = previous or dict(EMPTY_RATINGS)
            _rating_cache[key] = (now + RATING_RETRY_SECONDS, result)
            return result
        finally:
            _prune_rating_cache(now)


async def add_official_ratings(rows):
    async def enrich(row):
        item = publicize(row)
        item.update(await aoe4world_ratings(item.get("profile_id")))
        return item
    return await asyncio.gather(*(enrich(row) for row in rows))


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, http_client
    http_client = httpx.AsyncClient(timeout=10.0, follow_redirects=True)
    if DATABASE_URL:
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5, command_timeout=15)
        async with pool.acquire() as conn:
            # The only table this site creates. It is filled by the Discord bot's member sync;
            # creating it here just keeps the website working before the first sync has run.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS discord_member_profiles (
                    guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL, avatar_url TEXT,
                    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
                    is_present BOOLEAN NOT NULL DEFAULT TRUE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (guild_id, user_id)
                )
            """)
        async with pool.acquire() as conn:
            # Website-only settings chosen by logged-in members (e.g. "Hide my profile").
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS website_member_settings (
                    user_id    TEXT PRIMARY KEY,
                    hidden     BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            # "Your match is ready" DMs from the bot: on unless the member turned them off (the bot creates it too)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS member_dm_settings (
                    user_id     TEXT PRIMARY KEY,
                    match_ready BOOLEAN NOT NULL DEFAULT TRUE,
                    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            # Queue alerts and the notification bell (the bot creates the same tables)
            await conn.execute("""CREATE TABLE IF NOT EXISTS member_alert_settings (
    user_id           TEXT PRIMARY KEY,
    enabled           BOOLEAN NOT NULL DEFAULT FALSE,
    queues            TEXT[] NOT NULL DEFAULT '{}',
    alert_when        TEXT NOT NULL DEFAULT 'one_away',
    quiet_enabled     BOOLEAN NOT NULL DEFAULT FALSE,
    quiet_start       SMALLINT NOT NULL DEFAULT 0,
    quiet_end         SMALLINT NOT NULL DEFAULT 540,
    tz                TEXT NOT NULL DEFAULT 'UTC',
    via_dm            BOOLEAN NOT NULL DEFAULT TRUE,
    via_web           BOOLEAN NOT NULL DEFAULT TRUE,
    via_browser       BOOLEAN NOT NULL DEFAULT FALSE,
    muted_until       TIMESTAMPTZ,
    last_alert_at     TIMESTAMPTZ,
    dm_status         TEXT,
    dm_status_at      TIMESTAMPTZ,
    test_requested_at TIMESTAMPTZ,
    test_done_at      TIMESTAMPTZ,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
)""")
            await conn.execute("""CREATE TABLE IF NOT EXISTS member_notifications (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    ref        TEXT,
    title      TEXT NOT NULL,
    body       TEXT,
    link       TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at    TIMESTAMPTZ
)""")
            await conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS member_notifications_once ON member_notifications (user_id, kind, ref)""")
            await conn.execute("""CREATE INDEX IF NOT EXISTS member_notifications_recent ON member_notifications (user_id, created_at DESC)""")
            # Members who have logged in to the website (notices are only made for them)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS website_users (
                    user_id     TEXT PRIMARY KEY,
                    first_login TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            # "Log out everywhere": a session is valid only while its epoch matches the member's (see current_user)
            await conn.execute("ALTER TABLE website_users ADD COLUMN IF NOT EXISTS session_epoch INTEGER NOT NULL DEFAULT 0")
            for r in await conn.fetch("SELECT user_id, session_epoch FROM website_users WHERE session_epoch > 0"):
                _session_epochs[r["user_id"]] = r["session_epoch"]
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS member_achievements_seen (
                    user_id        TEXT NOT NULL,
                    achievement_id TEXT NOT NULL,
                    seen_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (user_id, achievement_id)
                )
            """)
            # Tournaments (run by the website; the bot starts each game in Discord)
            for stmt in TOURNAMENT_TABLES:
                await conn.execute(stmt)
            # Errors for the admins: saved here, posted by the bot in #website-exception-logs
            for stmt in ERROR_LOG_TABLES:
                await conn.execute(stmt)
        await refresh_hidden()
        refresher = asyncio.create_task(_hidden_refresh_loop())
        seeder = asyncio.create_task(_seed_new_achievements())
        notifier = asyncio.create_task(_notification_loop())
        tourney = asyncio.create_task(_tournament_loop())
        error_writer = asyncio.create_task(_error_writer_loop())
        asyncio.create_task(_config_check())
    yield
    if pool:
        refresher.cancel()
        notifier.cancel()
        seeder.cancel()
        tourney.cancel()
        error_writer.cancel()
        await pool.close()
    await http_client.aclose()


async def _config_check():
    """Warn the admins (in #website-exception-logs) about missing or weak secret variables, once per start."""
    await asyncio.sleep(5)                           # the error writer is running by now
    problems = security.config_warnings()
    if problems:                                     # one message: the error log groups reports by where they're logged
        log.error("Website settings need attention:\n%s", "\n".join(f"• {p}" for p in problems))


async def refresh_hidden():
    try:
        rows = await fetch("SELECT user_id FROM website_member_settings WHERE hidden")
    except Exception:
        log.exception("Could not load hidden members")
        return
    HIDDEN_IDS.clear()
    HIDDEN_IDS.update(_ENV_HIDDEN | {str(r["user_id"]) for r in rows})


async def _hidden_refresh_loop():
    while True:
        await asyncio.sleep(60)
        await refresh_hidden()


app = FastAPI(title="The Cheese Club API", version="0.2.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------------------
# Error reporting for the admins. Anything that fails (a page or API request, a
# background job, or a script error in a visitor's browser) is saved in
# website_error_log; the Discord bot posts each one in #website-exception-logs.
# (The website has no Discord bot token, so it never talks to Discord itself.)
# Repeats of the same error within 10 minutes only raise a counter on the same
# message, and a burst of different errors is capped, so the channel can't flood.
# ---------------------------------------------------------------------------
import traceback as _traceback
from urllib.parse import urlsplit as _urlsplit
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exception_handlers import http_exception_handler as _default_http_handler

ERROR_LOG_TABLES = [
    """CREATE TABLE IF NOT EXISTS website_error_log (
        id           SERIAL PRIMARY KEY,
        ref          TEXT NOT NULL,
        signature    TEXT NOT NULL,
        kind         TEXT NOT NULL,
        title        TEXT NOT NULL,
        details      TEXT NOT NULL DEFAULT '',
        method       TEXT,
        path         TEXT,
        status       INTEGER,
        user_label   TEXT,
        user_agent   TEXT,
        count        INTEGER NOT NULL DEFAULT 1,
        first_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_seen    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        posted       BOOLEAN NOT NULL DEFAULT FALSE,
        message_id   TEXT,
        posted_count INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS website_error_log_sig ON website_error_log (signature, first_seen)",
]
ERROR_REPEAT_MINUTES = 10        # the same error inside this window is counted, not re-posted
ERROR_NEW_PER_MINUTE = 20        # more different errors than this in a minute are summarised
ERROR_KEEP_DAYS = 14
_error_queue = None
_error_loop = None
_SECRET_PATTERNS = [
    (re.compile(r"postgres(?:ql)?://\S+", re.I), "postgres://***"),
    (re.compile(r"(?i)\b(authorization|cookie|set-cookie)\b\s*[:=]?\s*(?:bearer\s+|bot\s+|basic\s+)?\S+"), r"\1 ***"),
    (re.compile(r"(?i)\b(bearer|bot|basic)\s+[A-Za-z0-9._~+/=\-]{8,}"), r"\1 ***"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-.]+"), "***"),                        # JWT-style tokens
    (re.compile(r"\b[A-Za-z0-9_\-]{23,28}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,}\b"), "***"),  # Discord bot token shape
    (re.compile(r"(?i)\b(cc_session|cc_state|session|token|secret|password|passwd|client_secret|code|state)=([^\s&;\"']+)"), r"\1=***"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "***"),     # long keys and tokens
]
FENCE = "`" * 3


def _scrub(text, limit: int = 3000) -> str:
    """Remove anything that looks like a secret, defuse Discord code fences, and keep the END of long text
    (the end of a traceback is the actual error)."""
    text = str(text or "")
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    text = text.replace(FENCE, "'''")
    return text if len(text) <= limit else "…" + text[-limit:]


def _clean_path(path) -> str:
    return _scrub(_urlsplit(str(path or "")).path, 150)


def _signature(*parts) -> str:
    return hashlib.sha1("|".join(str(x) for x in parts).encode("utf-8", "ignore")).hexdigest()[:16]


def report_error(kind: str, title: str, details: str = "", *, method=None, path=None, status=None,
                 user=None, user_agent=None, signature=None, ref=None) -> str:
    """Queue an error for #website-exception-logs. Never raises, never blocks."""
    ref = ref or secrets.token_hex(3)
    try:
        if _error_queue is None or _error_loop is None:
            return ref
        item = {"ref": ref, "kind": kind, "title": _scrub(title, 200), "details": _scrub(details, 3000),
                "method": method, "path": _clean_path(path) if path else None, "status": status,
                "user": _scrub(user, 80) if user else None, "ua": _scrub(user_agent, 120) if user_agent else None}
        item["signature"] = signature or _signature(kind, item["title"][:80], item["path"] or "")
        _error_loop.call_soon_threadsafe(_enqueue_error, item)
    except Exception:
        pass
    return ref


def _enqueue_error(item):
    if _error_queue is not None and _error_queue.qsize() < 200:
        _error_queue.put_nowait(item)


async def _store_error(item: dict, allow_new: bool = True):
    """True = new row, False = counted on an existing row, None = suppressed (too many new errors)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM website_error_log WHERE signature=$1 AND first_seen > NOW() - make_interval(mins => $2) ORDER BY id DESC LIMIT 1",
            item["signature"], ERROR_REPEAT_MINUTES)
        if row:
            await conn.execute("UPDATE website_error_log SET count=count+1, last_seen=NOW() WHERE id=$1", row["id"])
            return False
        if not allow_new:
            return None
        await conn.execute(
            """INSERT INTO website_error_log (ref, signature, kind, title, details, method, path, status, user_label, user_agent)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
            item["ref"], item["signature"], item["kind"], item["title"], item["details"], item["method"], item["path"],
            item["status"], item["user"], item["ua"])
        return True


async def _prune_errors():
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM website_error_log WHERE first_seen < NOW() - make_interval(days => $1)", ERROR_KEEP_DAYS)


async def _error_writer_loop():
    global _error_queue, _error_loop
    _error_queue = asyncio.Queue()
    _error_loop = asyncio.get_running_loop()
    recent, suppressed, last_prune = [], 0, 0.0
    while True:
        try:
            item = await asyncio.wait_for(_error_queue.get(), timeout=30)
        except asyncio.TimeoutError:
            item = None
        try:
            now = time.monotonic()
            recent = [t for t in recent if now - t < 60]
            if suppressed and len(recent) < ERROR_NEW_PER_MINUTE // 2:
                await _store_error({"ref": secrets.token_hex(3), "signature": "flood", "kind": "server",
                                    "title": f"Error burst: {suppressed} more different errors were not shown",
                                    "details": "Too many different errors in one minute. Check the Railway logs for the full list.",
                                    "method": None, "path": None, "status": None, "user": None, "ua": None})
                suppressed = 0
            if item is not None:
                result = await _store_error(item, allow_new=len(recent) < ERROR_NEW_PER_MINUTE)
                if result is None:
                    suppressed += 1
                elif result:
                    recent.append(now)
            if now - last_prune > 3600:
                last_prune = now
                await _prune_errors()
        except asyncio.CancelledError:
            raise
        except Exception as ex:          # printed, never logged: logging an error here would loop
            print(f"[error-writer] {type(ex).__name__}: {ex}", flush=True)
            await asyncio.sleep(5)


class _SiteErrorHandler(logging.Handler):
    """Everything the site logs at ERROR (log.exception and friends) goes to the admins' channel."""
    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record):
        try:
            if record.name == "uvicorn.access" or record.name == "cheese_club.request":
                return                  # request errors are reported (with more detail) by _catch_unhandled
            if record.name == "uvicorn.error" and "Exception in ASGI application" in record.getMessage():
                return                  # the request error handler reports this one with more detail
            exc = ""
            etype = ""
            if record.exc_info and record.exc_info[0]:
                etype = record.exc_info[0].__name__
                exc = "".join(_traceback.format_exception(*record.exc_info))
            message = record.getMessage()
            where = f"{os.path.basename(record.pathname)}:{record.lineno}"
            report_error("background", message[:200] + (f" ({etype})" if etype else ""),
                         f"{record.name} at {where}\n{message}\n{exc}".strip(),
                         signature=_signature("log", record.name, where, etype))
        except Exception:
            pass


logging.getLogger().addHandler(_SiteErrorHandler())


def _report_request_error(request: Request, exc: Exception, status: int) -> str:
    try:
        user = current_user(request)
        who = f"{user.get('name') or 'Member'} (logged in)" if user else "visitor (not logged in)"
    except Exception:
        who = None
    frames = _traceback.extract_tb(exc.__traceback__)
    where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else ""
    route = request.scope.get("route")
    label = getattr(route, "path", None) or re.sub(r"\d+", "{n}", request.url.path)
    return report_error(
        "server", f"{type(exc).__name__}: {str(exc)[:150]}",
        "".join(_traceback.format_exception(type(exc), exc, exc.__traceback__)),
        method=request.method, path=request.url.path, status=status, user=who,
        user_agent=request.headers.get("user-agent"), signature=_signature("req", type(exc).__name__, where, label))


@app.middleware("http")
async def _catch_unhandled(request: Request, call_next):
    """Turn any unhandled error into a clean 500 for the visitor and a report for the admins.
    (A middleware, not an exception handler: Starlette re-raises after an Exception handler,
    which makes uvicorn drop the connection.) The traceback still goes to the Railway log."""
    try:
        return await call_next(request)
    except Exception as exc:
        ref = _report_request_error(request, exc, 500)
        logging.getLogger("cheese_club.request").error(
            "Unhandled error on %s %s (reference %s)", request.method, request.url.path, ref, exc_info=exc)
        return JSONResponse({"detail": f"Something went wrong on our side. The admins have been told (reference {ref})."},
                            status_code=500)


@app.exception_handler(StarletteHTTPException)
async def _http_exception(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        _report_request_error(request, exc, exc.status_code)
    return await _default_http_handler(request, exc)


_client_error_hits: dict = {}
_client_error_global: list = []


@app.post("/api/client-error", include_in_schema=False)
async def api_client_error(request: Request):
    """Script errors from visitors' browsers (sent by common.js). Same-site only, size-limited and rate-limited."""
    require_same_site(request)
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "?")
    now = time.monotonic()
    mine = [t for t in _client_error_hits.get(ip, []) if now - t < 60]
    everyone = [t for t in _client_error_global if now - t < 60]
    if len(mine) >= 6 or len(everyone) >= 30:
        return JSONResponse({"ok": False}, status_code=429)
    mine.append(now)
    everyone.append(now)
    _client_error_hits[ip] = mine
    _client_error_global[:] = everyone
    if len(_client_error_hits) > 2000:
        _client_error_hits.clear()
    raw = await request.body()
    if len(raw) > 6000:
        return JSONResponse({"ok": False}, status_code=413)
    try:
        b = json.loads(raw)
        message = str(b.get("message") or "").strip()[:300]
        source = _clean_path(b.get("source") or "")
        line = int(b.get("line") or 0)
        col = int(b.get("col") or 0)
        stack = str(b.get("stack") or "")[:1500]
        page = _clean_path(b.get("page") or "")
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False}, status_code=400)
    if not message:
        return JSONResponse({"ok": False}, status_code=400)
    user = current_user(request)
    who = f"{user.get('name') or 'Member'} (logged in)" if user else "visitor (not logged in)"
    report_error("browser", message, f"{message}\nat {source or '?'}:{line}:{col}\n{stack}".strip(),
                 path=page, user=who, user_agent=request.headers.get("user-agent"),
                 signature=_signature("browser", message[:120], source, line))
    return {"ok": True}


@app.get("/api/admin/test-error", include_in_schema=False)
async def api_admin_test_error(request: Request):
    """Admins only: raises a harmless error so you can check it arrives in #website-exception-logs."""
    require_admin(request)
    raise RuntimeError("Test error requested by an admin. Nothing is broken.")


async def fetch(query: str, *args):
    if pool is None:
        raise HTTPException(status_code=503, detail="Database is not configured. Set DATABASE_URL in Railway Variables.")
    async with pool.acquire() as conn:
        return await conn.fetch(query, *args)


async def fetchval(query: str, *args, default=0):
    if pool is None:
        raise HTTPException(status_code=503, detail="Database is not configured. Set DATABASE_URL in Railway Variables.")
    async with pool.acquire() as conn:
        value = await conn.fetchval(query, *args)
        return default if value is None else value


def _str_list(value) -> list:
    """A JSON list from the database as a list of strings; anything else (NULL, JSON null,
    bad data) is an empty list, so one odd value can't break the match pop-up."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(x) for x in value] if isinstance(value, list) else []


def match_summary(row) -> dict:
    """Public fields of a match list entry. Raw Discord IDs are not included."""
    return {
        "id": row["id"],
        "queue_type": row["queue_type"],
        "result": row["result"],
        "player_count": len(row["player_ids"] or []),
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "tournament": bool(row.get("is_tournament")) if hasattr(row, "get") else False,
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@app.get("/api/health")
async def health():
    if pool is None:
        return {"status": "waiting_for_database"}
    try:
        await fetchval("SELECT 1")
        return {"status": "ok", "database": "connected"}
    except Exception:
        return {"status": "degraded", "database": "unavailable"}


@app.get("/api/overview")
async def overview():
    total_aoe_players = await fetchval("SELECT COUNT(DISTINCT user_id) FROM aoe_queue_stats")
    total_matches = await fetchval("SELECT COUNT(*) FROM aoe_matches WHERE result <> 'pending'")
    active_matches = await fetchval(
        "SELECT COUNT(*) FROM aoe_matches WHERE result = 'pending' AND created_at >= NOW() - INTERVAL '6 hours'")
    vc_rows = await fetch(f"""
        WITH {VC_TOTALS_CTE}
        SELECT COUNT(*) FILTER (WHERE total_secs > 0) AS members,
               COALESCE(SUM(total_secs), 0)::float AS seconds
        FROM vc
    """)
    return {
        "vc_players": vc_rows[0]["members"] if vc_rows else 0,
        "aoe_players": total_aoe_players,
        "completed_matches": total_matches,
        "active_matches": active_matches,
        "total_vc_seconds": float(vc_rows[0]["seconds"] or 0) if vc_rows else 0.0,
    }


@app.get("/api/leaderboards/aoe")
async def aoe_leaderboard(queue: str = "all", limit: int = 100, scope: str = "public"):
    limit = max(1, min(limit, 500))
    min_games = 5 if scope == "community" else 1
    name_and_links = """
        COALESCE(
            (SELECT aoe4_name FROM aoe4_links l WHERE l.user_id=aoe_queue_stats.user_id ORDER BY linked_at DESC LIMIT 1),
            (SELECT username FROM discord_member_profiles p WHERE p.user_id=aoe_queue_stats.user_id AND p.is_bot=FALSE ORDER BY updated_at DESC LIMIT 1),
            (SELECT username FROM vc_logs v WHERE v.user_id=aoe_queue_stats.user_id ORDER BY left_at DESC LIMIT 1),
            'Player ' || RIGHT(aoe_queue_stats.user_id,4)
        ) AS aoe4_name,
        (SELECT profile_id FROM aoe4_links l WHERE l.user_id=aoe_queue_stats.user_id ORDER BY linked_at DESC LIMIT 1) AS profile_id,
        (SELECT avatar_url FROM discord_member_profiles p WHERE p.user_id=aoe_queue_stats.user_id AND p.is_bot=FALSE ORDER BY updated_at DESC LIMIT 1) AS avatar_url
    """
    if queue == "all":
        rows = await fetch(f"""
            SELECT user_id, {name_and_links},
                   SUM(wins)::int AS wins,
                   SUM(losses)::int AS losses,
                   SUM(no_results)::int AS no_results,
                   SUM(wins + losses)::int AS games
            FROM aoe_queue_stats
            GROUP BY user_id
            HAVING SUM(wins + losses) >= $2
            ORDER BY SUM(wins)::int DESC, SUM(wins + losses) DESC
            LIMIT $1
        """, limit, min_games)
    else:
        rows = await fetch(f"""
            SELECT user_id, {name_and_links},
                   wins, losses, no_results, (wins + losses)::int AS games
            FROM aoe_queue_stats
            WHERE queue_type = $1 AND (wins + losses) >= $3
            ORDER BY wins DESC, (wins + losses) DESC
            LIMIT $2
        """, queue, limit, min_games)
    return await add_official_ratings(visible(rows))


@app.get("/api/leaderboards/vc")
async def vc_leaderboard(limit: int = 100, scope: str = "public"):
    limit = max(1, min(limit, 500))
    min_seconds = 360000 if scope == "community" else 36000
    rows = await fetch(f"""
        WITH {VC_TOTALS_CTE},
        profile AS (
            SELECT DISTINCT ON (user_id) user_id, username, avatar_url
            FROM discord_member_profiles WHERE is_bot=FALSE
            ORDER BY user_id, updated_at DESC
        ), last_vc_name AS (
            SELECT DISTINCT ON (user_id) user_id, username
            FROM vc_logs ORDER BY user_id, left_at DESC
        )
        SELECT vc.user_id, vc.total_secs,
               COALESCE(profile.username, last_vc_name.username,
                        'Player ' || RIGHT(vc.user_id, 4)) AS username,
               profile.avatar_url
        FROM vc
        LEFT JOIN profile ON profile.user_id=vc.user_id
        LEFT JOIN last_vc_name ON last_vc_name.user_id=vc.user_id
        WHERE vc.total_secs >= $2
        ORDER BY vc.total_secs DESC LIMIT $1
    """, limit, min_seconds)
    return [publicize(r) for r in visible(rows)]


@app.get("/api/members")
async def members(limit: int = 250, search: str = ""):
    limit = max(1, min(limit, 500))
    search = clean_search(search, 80)
    rows = await fetch(f"""
        WITH {VC_TOTALS_CTE},
        aoe AS (
            SELECT user_id, SUM(wins)::int AS wins, SUM(losses)::int AS losses,
                   SUM(no_results)::int AS no_results, ROUND(AVG(elo))::int AS elo,
                   SUM(wins + losses)::int AS games
            FROM aoe_queue_stats GROUP BY user_id
        ),
        profile AS (
            SELECT DISTINCT ON (user_id) user_id, username, avatar_url
            FROM discord_member_profiles WHERE is_bot=FALSE AND is_present=TRUE
            ORDER BY user_id, updated_at DESC
        ),
        last_vc_name AS (
            SELECT DISTINCT ON (user_id) user_id, username
            FROM vc_logs ORDER BY user_id, left_at DESC
        ),
        links AS (
            SELECT DISTINCT ON (user_id) user_id, aoe4_name, profile_id, bypassed
            FROM aoe4_links ORDER BY user_id, linked_at DESC
        ),
        ids AS (
            SELECT user_id FROM aoe
            UNION SELECT user_id FROM vc
            UNION SELECT user_id FROM links
        )
        SELECT ids.user_id,
               COALESCE(profile.username,last_vc_name.username,links.aoe4_name,
                        'Player ' || RIGHT(ids.user_id,4)) AS username,
               profile.avatar_url, links.aoe4_name, links.profile_id,
               COALESCE(links.bypassed,FALSE) AS bypassed,
               COALESCE(aoe.wins,0)::int AS wins, COALESCE(aoe.losses,0)::int AS losses,
               COALESCE(aoe.no_results,0)::int AS no_results, COALESCE(aoe.elo,1000)::int AS elo,
               COALESCE(aoe.games,0)::int AS games, COALESCE(vc.total_secs,0)::float AS vc_seconds,
               (COALESCE(aoe.games,0) >= 5) AS has_aoe,
               (COALESCE(vc.total_secs,0) >= 360000) AS has_vc
        FROM ids
        LEFT JOIN profile ON profile.user_id=ids.user_id
        LEFT JOIN last_vc_name ON last_vc_name.user_id=ids.user_id
        LEFT JOIN links ON links.user_id=ids.user_id
        LEFT JOIN aoe ON aoe.user_id=ids.user_id
        LEFT JOIN vc ON vc.user_id=ids.user_id
        WHERE (COALESCE(aoe.games,0) >= 5 OR COALESCE(vc.total_secs,0) >= 360000)
          AND ($1 = ''
               OR COALESCE(profile.username,last_vc_name.username,links.aoe4_name,'') ILIKE $3
               OR ids.user_id = $1)
        ORDER BY (COALESCE(aoe.games,0)>0) DESC, COALESCE(aoe.elo,0) DESC,
                 COALESCE(vc.total_secs,0) DESC, username ASC
        LIMIT $2
    """, search, limit, like_pattern(search))
    return [publicize(r) for r in visible(rows)]


@app.get("/api/matches/{match_id}")
async def match_detail(match_id: int):
    """Return a complete, JSON-safe match detail record for the website modal."""
    rows = await fetch("""
        SELECT id, queue_type, player_ids, team1_ids, team2_ids,
               result, civ_data, to_jsonb(aoe_matches)->'civ_bans' AS civ_bans,
               CASE WHEN result = 'pending' THEN to_jsonb(aoe_matches)->'active_state' END AS active_state,
               to_jsonb(aoe_matches)->'elo_snapshot' AS elo_snapshot,
               COALESCE((to_jsonb(aoe_matches)->>'is_tournament')::boolean, FALSE) AS is_tournament,
               to_jsonb(aoe_matches)->>'map' AS map, to_jsonb(aoe_matches)->'map_bans' AS map_bans,
               created_at, finished_at
        FROM aoe_matches WHERE id=$1 LIMIT 1
    """, match_id)
    if not rows:
        raise HTTPException(status_code=404, detail="Match not found")
    row = rows[0]

    def json_object(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return {}
        return value if isinstance(value, dict) else {}

    civs = json_object(row["civ_data"])
    civ_bans = json_object(row["civ_bans"])
    team1 = [str(x) for x in (row["team1_ids"] or [])]
    team2 = [str(x) for x in (row["team2_ids"] or [])]
    player_ids = [str(x) for x in (row["player_ids"] or [])]
    pool = []
    # Running match: use the bot's live state, already stripped of anything Discord hasn't revealed
    live = live_view(json_object(row["active_state"])) if row["result"] == "pending" else None
    live_civs = {}
    if live:
        team1, team2, pool = live["team1"], live["team2"], live["pool"]
        live_civs = live["civs"]
        civs = {uid: c["civ"] for uid, c in live_civs.items() if c.get("civ")}
        bans = live["bans"] or {}
        if bans.get("status") == "skipped":
            civ_bans = {"skipped": True}
        elif bans.get("status") == "revealed":
            civ_bans = {"team1": bans.get("team1") or [], "team2": bans.get("team2") or []}
        else:
            civ_bans = {}
    # AoE4World ratings frozen when the queue popped (exact rating at match time)
    snapshot = live["elo_tags"] if live else json_object(row["elo_snapshot"])
    all_ids = list(dict.fromkeys(team1 + team2 + pool + player_ids))

    players = {}
    if all_ids:
        profile_rows = await fetch("""
            SELECT DISTINCT ON (user_id) user_id, username, avatar_url
            FROM discord_member_profiles WHERE user_id = ANY($1::text[])
            ORDER BY user_id, updated_at DESC
        """, all_ids)
        vc_rows = await fetch("""
            SELECT DISTINCT ON (user_id) user_id, username
            FROM vc_logs WHERE user_id = ANY($1::text[])
            ORDER BY user_id, left_at DESC
        """, all_ids)
        # Community rating for this match's queue (the same figure "Biggest upset" uses),
        # falling back to the player's average across queues if they have none for it.
        elo_rows = await fetch("""
            SELECT user_id,
                   ROUND(AVG(elo) FILTER (WHERE LOWER(queue_type) = LOWER($2)))::int AS queue_elo,
                   ROUND(AVG(elo))::int AS any_elo
            FROM aoe_queue_stats WHERE user_id = ANY($1::text[])
            GROUP BY user_id
        """, all_ids, str(row["queue_type"] or ""))
        link_rows = await fetch("""
            SELECT DISTINCT ON (user_id) user_id, profile_id FROM aoe4_links
            WHERE user_id = ANY($1::text[]) ORDER BY user_id, linked_at DESC
        """, all_ids)
        # Official AoE4World rating: Solo for 1v1, Team (TG) for everything else.
        is_solo = str(row["queue_type"] or "").lower() == "1v1"
        official_type = "Solo" if is_solo else "TG"
        profile_ids = {str(r["user_id"]): r["profile_id"] for r in link_rows}
        official = dict(zip(profile_ids, await asyncio.gather(*(aoe4world_ratings(pid) for pid in profile_ids.values()))))
        for uid in all_ids:
            players[uid] = {"user_id": to_public_id(uid), "id_hint": id_hint(uid),
                            "username": None, "avatar_url": None, "elo": None,
                            "official_elo": None, "official_elo_type": official_type}
        for r in profile_rows:
            players[str(r["user_id"])].update(username=r["username"], avatar_url=r["avatar_url"])
        for r in vc_rows:
            item = players[str(r["user_id"])]
            item["username"] = item["username"] or r["username"]
        for r in elo_rows:
            players[str(r["user_id"])]["elo"] = r["queue_elo"] if r["queue_elo"] is not None else r["any_elo"]
        for uid, ratings in official.items():
            players[uid]["official_elo"] = ratings.get("solo_elo" if is_solo else "team_elo")
        for uid, value in snapshot.items():
            if uid in players and _rating_number(value) is not None:
                players[uid]["official_elo"] = _rating_number(value)
                players[uid]["official_elo_at_match"] = True
        for uid, item in players.items():
            item["username"] = item["username"] or f"Player {uid[-4:]}"
            civ_value = civs.get(uid)
            if isinstance(civ_value, dict):
                civ_value = civ_value.get("name") or civ_value.get("civilization") or civ_value.get("civ")
            item["civ"] = str(civ_value) if civ_value else "Not recorded"
            if uid in live_civs and live_civs[uid]["status"] in ("ready", "picking"):
                item["civ"] = "Civ chosen · hidden until reveal" if live_civs[uid]["status"] == "ready" else "Choosing a civ…"
                item["civ_status"] = live_civs[uid]["status"]
            if uid in HIDDEN_IDS:
                item.update(user_id=None, id_hint="", username="Hidden player", avatar_url=None, elo=None, official_elo=None)

    if live:
        for cap in live["captains"]:
            if cap in players and cap not in HIDDEN_IDS:
                players[cap]["captain"] = True

    return {
        "id": row["id"],
        "queue_type": row["queue_type"],
        "result": row["result"],
        "tournament": bool(row["is_tournament"]),
        "map": row["map"] or (_json_obj(row["active_state"]).get("final_map") if row["active_state"] else None),
        "map_bans": _str_list(row["map_bans"]),
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "player_count": len(all_ids),
        "civ_bans": civ_bans,
        "team1": [players[x] for x in team1 if x in players],
        "team2": [players[x] for x in team2 if x in players],
        "players": [players[x] for x in player_ids if x in players],
        "pool": [players[x] for x in pool if x in players],
        "live": {
            "phase": live["phase"], "phase_label": live["phase_label"], "map": live["map"],
            "civs_revealed": live["civs_revealed"], "bans": live["bans"],
            "team1_locked": live["team1_locked"], "team2_locked": live["team2_locked"],
            "captains": [to_public_id(c) for c in live["captains"] if c],
        } if live else None,
    }


@app.get("/api/matches")
async def matches(limit: int = 100, search: str = ""):
    """List matches, optionally searching by match ID, Discord name or AoE4 name."""
    limit = max(1, min(limit, 250))
    search = clean_search(search, 100)
    rows = await fetch("""
        SELECT m.id, m.queue_type, m.player_ids, m.result, m.created_at, m.finished_at,
               COALESCE((to_jsonb(m)->>'is_tournament')::boolean, FALSE) AS is_tournament
        FROM aoe_matches AS m
        WHERE m.result IS DISTINCT FROM 'cancelled'          -- cancelled games aren't listed (they still count as "no result")
          AND ($2 = ''
            OR m.id::text ILIKE $3
            OR EXISTS (
                SELECT 1 FROM discord_member_profiles AS p
                WHERE p.user_id = ANY(m.player_ids) AND p.username ILIKE $3
            )
            OR EXISTS (
                SELECT 1 FROM vc_logs AS v
                WHERE v.user_id = ANY(m.player_ids) AND v.username ILIKE $3
            )
            OR EXISTS (
                SELECT 1 FROM aoe4_links AS l
                WHERE l.user_id = ANY(m.player_ids) AND l.aoe4_name ILIKE $3
            )
        )
        ORDER BY m.created_at DESC
        LIMIT $1
    """, limit, search, like_pattern(search))
    return [match_summary(r) for r in rows]


@app.get("/api/players/{player_id}")
async def player_profile(player_id: str):
    user_id = from_public_id(player_id)
    if user_id is None or user_id in HIDDEN_IDS:
        raise HTTPException(status_code=404, detail="Player not found")
    stats = await fetch("""
        SELECT queue_type, SUM(wins)::int AS wins, SUM(losses)::int AS losses,
               SUM(no_results)::int AS no_results, ROUND(AVG(elo))::int AS elo
        FROM aoe_queue_stats WHERE user_id=$1 GROUP BY queue_type ORDER BY queue_type
    """, user_id)
    vc_seconds = await fetchval(f"""
        WITH {VC_TOTALS_CTE}
        SELECT total_secs FROM vc WHERE user_id=$1
    """, user_id, default=0)
    links = await fetch("""
        SELECT aoe4_name, profile_id, bypassed, linked_at FROM aoe4_links
        WHERE user_id=$1 ORDER BY linked_at DESC LIMIT 1
    """, user_id)
    profile = await fetch("""
        SELECT username, avatar_url FROM discord_member_profiles
        WHERE user_id=$1 AND is_bot=FALSE ORDER BY updated_at DESC LIMIT 1
    """, user_id)
    recent = await fetch("""
        SELECT id, queue_type, player_ids, result, created_at, finished_at FROM aoe_matches
        WHERE $1 = ANY(player_ids) ORDER BY created_at DESC LIMIT 10
    """, user_id)
    official_ratings = await aoe4world_ratings(links[0]["profile_id"] if links else None)
    return {
        "user_id": to_public_id(user_id),
        "id_hint": id_hint(user_id),
        **official_ratings,
        "username": profile[0]["username"] if profile else (links[0]["aoe4_name"] if links else f"Player {user_id[-4:]}"),
        "avatar_url": profile[0]["avatar_url"] if profile else None,
        "aoe4_link": dict(links[0]) if links else None,
        "queue_stats": [dict(r) for r in stats],
        "vc_seconds": float(vc_seconds or 0),
        "recent_matches": [match_summary(r) for r in recent],
    }


# ---------------------------------------------------------------------------
# Match history analysis (player insights, achievements, civ stats, activity)
# ---------------------------------------------------------------------------
MATCH_CACHE_SECONDS = 10
_match_cache = {"at": 0.0, "rows": None}
_match_lock = asyncio.Lock()

CIV_NAMES = [
    "English", "French", "Holy Roman Empire", "Rus", "Abbasid Dynasty", "Chinese", "Delhi Sultanate",
    "Mongols", "Japanese", "Byzantines", "Ottomans", "Malians", "Jeanne d'Arc", "Ayyubids",
    "Order of the Dragon", "Zhu Xi's Legacy", "Tughlaq Dynasty", "Sengoku Daimyo", "Macedonian Dynasty",
    "Knights Templar", "Golden Horde", "House of Lancaster", "Jin Dynasty", "Vikings", "Scots", "Random",
]
_CIV_ALIASES = {name.lower(): name for name in CIV_NAMES}
_CIV_ALIASES.update({
    "hre": "Holy Roman Empire", "roman empire": "Holy Roman Empire", "abbasid": "Abbasid Dynasty",
    "delhi": "Delhi Sultanate", "mongol": "Mongols", "byzantine": "Byzantines", "ottoman": "Ottomans",
    "malian": "Malians", "jeanne darc": "Jeanne d'Arc", "ayyubid": "Ayyubids", "zhu xis legacy": "Zhu Xi's Legacy",
    "tughlaq": "Tughlaq Dynasty", "sengoku": "Sengoku Daimyo", "macedonian": "Macedonian Dynasty",
    "templar": "Knights Templar", "templars": "Knights Templar", "templar knights": "Knights Templar",
    "lancaster": "House of Lancaster", "jin": "Jin Dynasty", "viking": "Vikings", "scottish": "Scots",
})
_CIV_ALIASES_LONGEST_FIRST = sorted(_CIV_ALIASES, key=len, reverse=True)


def canonical_civ(value) -> Optional[str]:
    """Normalise the many ways the bot may have saved a civilization name."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("civilization") or value.get("civ")
    if not value:
        return None
    raw = re.sub(r"\s+", " ", str(value).replace("\u2019", "'").replace("\u2018", "'")).strip()
    key = raw.lower()
    if key in ("", "not recorded", "none", "unknown"):
        return None
    if key in _CIV_ALIASES:
        return _CIV_ALIASES[key]
    words = " " + re.sub(r"[^a-z0-9' ]+", " ", key) + " "
    words = re.sub(r"\s+", " ", words)
    for alias in _CIV_ALIASES_LONGEST_FIRST:
        if len(alias) >= 3 and f" {alias} " in words:
            return _CIV_ALIASES[alias]
    return raw


def _json_obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, (dict, list)) else {}


def _ban_list(bans) -> list:
    """Every civilization named in a match's ban record."""
    if not bans or (isinstance(bans, dict) and bans.get("skipped")):
        return []
    values = bans if isinstance(bans, list) else [v for k, v in bans.items() if k != "skipped"]
    out = []
    for v in values:
        for item in (v if isinstance(v, list) else [v]):
            civ = canonical_civ(item)
            if civ:
                out.append(civ)
    return out


async def load_matches() -> list:
    """All matches, oldest first, cached briefly. Small communities make this cheap."""
    now = time.monotonic()
    if _match_cache["rows"] is not None and now - _match_cache["at"] < MATCH_CACHE_SECONDS:
        return _match_cache["rows"]
    async with _match_lock:
        if _match_cache["rows"] is not None and time.monotonic() - _match_cache["at"] < MATCH_CACHE_SECONDS:
            return _match_cache["rows"]
        rows = await fetch("""
            SELECT id, queue_type, player_ids, team1_ids, team2_ids, result, civ_data,
                   to_jsonb(aoe_matches)->'civ_bans' AS civ_bans,
                   CASE WHEN result = 'pending' THEN to_jsonb(aoe_matches)->'active_state' END AS active_state,
                   to_jsonb(aoe_matches)->'elo_snapshot' AS elo_snapshot,
                   COALESCE((to_jsonb(aoe_matches)->>'is_tournament')::boolean, FALSE) AS is_tournament,
                   created_at, finished_at
            FROM aoe_matches ORDER BY created_at ASC, id ASC
        """)
        matches = []
        for r in rows:
            civs = _json_obj(r["civ_data"])
            matches.append({
                "id": r["id"],
                "queue": str(r["queue_type"] or "").lower(),
                "queue_type": r["queue_type"],
                "team1": [str(x) for x in (r["team1_ids"] or [])],
                "team2": [str(x) for x in (r["team2_ids"] or [])],
                "players": [str(x) for x in (r["player_ids"] or [])],
                "result": str(r["result"] or "").lower(),
                "civs": {str(k): canonical_civ(v) for k, v in civs.items()} if isinstance(civs, dict) else {},
                "bans": _ban_list(_json_obj(r["civ_bans"])),
                "state": _json_obj(r["active_state"]) if r["active_state"] else {},
                "elo_snapshot": _json_obj(r["elo_snapshot"]) if r["elo_snapshot"] else {},
                "created_at": r["created_at"],
                "finished_at": r["finished_at"],
                "tournament": bool(r["is_tournament"]),
            })
        _match_cache.update(at=time.monotonic(), rows=matches)
        return matches


async def load_club_matches() -> list:
    """Matches that count for club stats: tournament games are left out (they
    still appear in match history and live, with a Tournament label)."""
    return [m for m in await load_matches() if not m["tournament"]]


# ---------------------------------------------------------------------------
# Live match state from the Discord bot
# The bot saves each running match's full state, including secret picks. Only
# what Discord has already revealed may leave the server:
#   - civ picks: only after BOTH captains lock in (before that: ready / picking)
#   - civ bans:  only after both sides lock in, or when bans were skipped
# ---------------------------------------------------------------------------
PHASE_LABELS = {
    "team_size_pick": "Choosing team sizes",
    "coin_flip": "Coin flip for first pick",
    "draft": "Drafting teams",
    "teams_confirm": "Confirming teams",
    "map_veto_coinflip": "Coin flip for map veto",
    "map_veto": "Map veto",
    "civ_ban": "Civilization bans",
    "civ_select": "Picking civilizations",
    "pre_match": "Civs revealed, about to start",
    "in_match": "Game in progress",
}


def live_view(state: dict) -> Optional[dict]:
    """Public, spoiler-free view of a running match's state (Discord IDs still raw)."""
    if not state:
        return None
    phase = str(state.get("phase") or "")
    ids = lambda key: [str(x) for x in (state.get(key) or [])]
    is_1v1 = str(state.get("queue_type") or "").lower() == "1v1"

    revealed = bool(state.get("cap1_locked") and state.get("cap2_locked")) or phase in ("pre_match", "in_match")
    picks = {str(k): v for k, v in (state.get("civ_picks") or {}).items()}
    civs = {}
    for uid in ids("team1_ids") + ids("team2_ids"):
        if revealed:
            civs[uid] = {"civ": canonical_civ(picks.get(uid)) or picks.get(uid), "status": "revealed"}
        elif phase == "civ_select":
            civs[uid] = {"civ": None, "status": "ready" if uid in picks else "picking"}

    if state.get("bans_skipped"):
        bans = {"status": "skipped"}
    else:
        if is_1v1:
            locked1, locked2 = bool(state.get("civ_ban_p1_locked")), bool(state.get("civ_ban_p2_locked"))
            lists = ([state["civ_ban_p1_choice"]] if state.get("civ_ban_p1_choice") else [],
                     [state["civ_ban_p2_choice"]] if state.get("civ_ban_p2_choice") else [])
        else:
            locked1, locked2 = bool(state.get("ban_locked_t1")), bool(state.get("ban_locked_t2"))
            lists = (list(state.get("civ_bans_t1") or []), list(state.get("civ_bans_t2") or []))
        if locked1 and locked2:
            bans = {"status": "revealed", "team1": lists[0], "team2": lists[1]}
        elif phase == "civ_ban":
            bans = {"status": "choosing", "team1_locked": locked1, "team2_locked": locked2}
        else:
            bans = None

    pending = state.get("pending_action")
    label = PHASE_LABELS.get(phase, "Setting up")
    if is_1v1 and phase == "coin_flip":
        label = "Setting up the match"          # 1v1 has no draft, so no first-pick flip
    maps_left = len(state.get("map_pool") or [])
    if phase == "map_veto" and maps_left > 1:
        label = f"Map veto · {maps_left} maps left"
    if pending == "victory":
        label = "Result being confirmed"
    elif pending == "cancel":
        label = "Cancellation being confirmed"
    return {
        "phase": phase, "phase_label": label,
        "team1": ids("team1_ids"), "team2": ids("team2_ids"), "pool": ids("remaining_ids"),
        "captains": [str(state.get("captain1_id") or ""), str(state.get("captain2_id") or "")],
        "team1_locked": bool(state.get("cap1_locked")), "team2_locked": bool(state.get("cap2_locked")),
        "civs": civs, "civs_revealed": revealed, "bans": bans,
        "map": state.get("final_map") if is_1v1 else None,
        "elo_tags": {str(k): v for k, v in (state.get("elo_tags") or {}).items()},
    }


def _rating_number(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def decided(m) -> bool:
    return m["result"] in ("team1", "team2")


def player_outcome(m, uid):
    """'win', 'loss', or None if the player is not on a team in a decided match."""
    if not decided(m):
        return None
    side = 1 if uid in m["team1"] else 2 if uid in m["team2"] else 0
    if not side:
        return None
    return "win" if m["result"] == f"team{side}" else "loss"


def _when(m):
    return m["finished_at"] or m["created_at"]


async def people(ids) -> dict:
    """Display details for Discord user IDs: public ID, masked hint, name and avatar."""
    ids = [str(i) for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    profile_rows = await fetch("""
        SELECT DISTINCT ON (user_id) user_id, username, avatar_url FROM discord_member_profiles
        WHERE user_id = ANY($1::text[]) AND is_bot=FALSE ORDER BY user_id, updated_at DESC
    """, ids)
    vc_rows = await fetch("""
        SELECT DISTINCT ON (user_id) user_id, username FROM vc_logs
        WHERE user_id = ANY($1::text[]) ORDER BY user_id, left_at DESC
    """, ids)
    link_rows = await fetch("""
        SELECT DISTINCT ON (user_id) user_id, aoe4_name FROM aoe4_links
        WHERE user_id = ANY($1::text[]) ORDER BY user_id, linked_at DESC
    """, ids)
    names = {}
    for rows, key in ((link_rows, "aoe4_name"), (vc_rows, "username"), (profile_rows, "username")):
        for r in rows:
            if r[key]:
                names[str(r["user_id"])] = r[key]
    avatars = {str(r["user_id"]): r["avatar_url"] for r in profile_rows}
    out = {}
    for uid in ids:
        if uid in HIDDEN_IDS:
            out[uid] = {"user_id": None, "id_hint": "", "username": "Hidden player", "avatar_url": None}
        else:
            out[uid] = {"user_id": to_public_id(uid), "id_hint": id_hint(uid),
                        "username": names.get(uid) or f"Player {uid[-4:]}", "avatar_url": avatars.get(uid)}
    return out


# The 24 achievements, grouped. Progress is worked out from the community match history (tournament games are not counted),
# the voice log, the AoE4 link and the tournament results (see build_player_insights).
ALL_CIVS = len(set(CIV_NAMES) - {"Random"})        # "Master of All": every civilization the site knows
GIANT_KILL_GAP = 150                               # "Comeback King": the other side's rating is at least this far above yours
ACHIEVEMENTS = [
    # id, icon, name, description, metric, target
    # Matches
    ("first_win", "⚔️", "First Blood", "Win your first community match.", "wins", 1),
    ("veteran", "🛡️", "Veteran", "Play 50 community matches.", "games", 50),
    ("centurion", "🏰", "Centurion", "Play 100 community matches.", "games", 100),
    ("battle_hardened", "🗡️", "Battle Hardened", "Play 250 matches.", "games", 250),
    ("legendary_warrior", "🏛️", "Legendary Warrior", "Play 500 matches.", "games", 500),
    ("duelist", "🤺", "Duelist", "Play 25 1v1 matches.", "duels", 25),
    ("team_player", "🤝", "Team Player", "Play 25 team matches (2v2 and up).", "team_games", 25),
    # Streaks
    ("hot_streak", "🌶️", "Hot Streak", "Win 3 matches in a row.", "best_streak", 3),
    ("on_fire", "🔥", "On Fire", "Win 5 matches in a row.", "best_streak", 5),
    ("unstoppable", "⚡", "Unstoppable", "Win 10 matches in a row.", "best_streak", 10),
    ("invincible", "🧱", "Invincible", "Win 15 matches in a row.", "best_streak", 15),
    # Civilizations
    ("specialist", "🎯", "Civ Specialist", "Win 10 matches with one civilization.", "best_civ_wins", 10),
    ("civ_master", "👑", "Civ Master", "Win 25 matches with one civilization.", "best_civ_wins", 25),
    ("well_travelled", "🧭", "Well Travelled", "Play 8 different civilizations.", "civs_played", 8),
    ("master_of_all", "🌍", "Master of All", "Play with every available civilization.", "civs_known", ALL_CIVS),
    # Social
    ("social_butterfly", "🦋", "Social Butterfly", "Play with 10 different teammates.", "teammate_count", 10),
    # Competition
    ("comeback_king", "🤴", "Comeback King", "Win against a significantly higher-rated opponent.", "giant_kills", 1),
    ("tournament_champion", "🏆", "Tournament Champion", "Win a tournament.", "tournaments_won", 1),
    ("tournament_legend", "🏅", "Tournament Legend", "Win 5 tournaments.", "tournaments_won", 5),
    # Club
    ("regular", "🎙️", "Regular", "Spend 100 hours in voice.", "voice_hours", 100),
    ("voice_of_the_club", "📣", "Voice of the Club", "Spend 1,000 hours in voice.", "voice_hours", 1000),
    ("officially_ranked", "✅", "Officially Ranked", "Link your AoE4 account.", "linked", 1),
    # Rough days
    ("bad_day", "🌧️", "Bad Day", "Lose 5 matches in a row.", "worst_streak", 5),
    ("downfall", "📉", "Downfall", "Lose 10 matches in a row.", "worst_streak", 10),
]
ACHIEVEMENT_GROUPS = {"first_win": "Matches", "veteran": "Matches", "centurion": "Matches", "battle_hardened": "Matches", "legendary_warrior": "Matches", "duelist": "Matches", "team_player": "Matches", "hot_streak": "Streaks", "on_fire": "Streaks", "unstoppable": "Streaks", "invincible": "Streaks", "specialist": "Civilizations", "civ_master": "Civilizations", "well_travelled": "Civilizations", "master_of_all": "Civilizations", "social_butterfly": "Social", "comeback_king": "Competition", "tournament_champion": "Competition", "tournament_legend": "Competition", "regular": "Club", "voice_of_the_club": "Club", "officially_ranked": "Club", "bad_day": "Rough days", "downfall": "Rough days"}
SECRET_ACHIEVEMENTS = {"bad_day", "downfall"}      # shown only once earned, so nobody is nudged to chase them
NEW_ACHIEVEMENTS = {"comeback_king", "hot_streak", "downfall", "bad_day", "civ_master", "tournament_legend", "master_of_all", "tournament_champion", "social_butterfly", "battle_hardened", "invincible", "legendary_warrior"}     # added in the Nov 2026 pack: existing members get theirs quietly


def _is_giant_kill(m: dict, uid: str) -> bool:
    """True when the other side was rated clearly above this player when the match started (ratings saved by the bot)."""
    snap = {u: _rating_number(v) for u, v in (m.get("elo_snapshot") or {}).items()}
    mine = snap.get(uid)
    theirs = [snap.get(o) for o in (m["team2"] if uid in m["team1"] else m["team1"]) if snap.get(o) is not None]
    return mine is not None and bool(theirs) and sum(theirs) / len(theirs) - mine >= GIANT_KILL_GAP


def compute_insights(uid: str, matches: list) -> dict:
    """Everything the player page derives from match history for one player."""
    record = []                    # (when, outcome, match) for decided matches, oldest first
    civs, rivals, mates = {}, {}, {}
    duels = team_games = 0
    for m in matches:
        outcome = player_outcome(m, uid)
        if outcome is None:
            continue
        record.append((_when(m), outcome, m))
        if m["queue"] == "1v1":
            duels += 1
        else:
            team_games += 1
        civ = m["civs"].get(uid)
        if civ:
            c = civs.setdefault(civ, {"civ": civ, "games": 0, "wins": 0, "losses": 0})
            c["games"] += 1
            c["wins" if outcome == "win" else "losses"] += 1
        mine, theirs = (m["team1"], m["team2"]) if uid in m["team1"] else (m["team2"], m["team1"])
        for other in theirs:
            r = rivals.setdefault(other, {"games": 0, "wins": 0, "losses": 0})
            r["games"] += 1
            r["wins" if outcome == "win" else "losses"] += 1
        for other in mine:
            if other != uid:
                t = mates.setdefault(other, {"games": 0, "wins": 0, "losses": 0})
                t["games"] += 1
                t["wins" if outcome == "win" else "losses"] += 1

    best = run = 0
    for _, outcome, _m in record:
        run = run + 1 if outcome == "win" else 0
        best = max(best, run)
    worst = run = 0
    for _, outcome, _m in record:
        run = run + 1 if outcome == "loss" else 0
        worst = max(worst, run)
    giant_kills = sum(1 for _, outcome, m in record if outcome == "win" and _is_giant_kill(m, uid))
    current = 0
    current_kind = None
    for _, outcome, _m in reversed(record):
        if current_kind is None:
            current_kind = outcome
        if outcome != current_kind:
            break
        current += 1

    civ_list = sorted(civs.values(), key=lambda c: (-c["games"], -c["wins"], c["civ"]))
    for c in civ_list:
        c["win_rate"] = round(100 * c["wins"] / c["games"], 1) if c["games"] else None
    return {
        "decided_matches": len(record),
        "wins_in_matches": sum(1 for r in record if r[1] == "win"),
        "duels": duels,
        "team_games": team_games,
        "best_streak": best,
        "worst_streak": worst,
        "giant_kills": giant_kills,
        "teammate_count": len(mates),
        "civs_known": len({canonical_civ(c) for c in civs} & (set(CIV_NAMES) - {"Random"})),
        "current_streak": {"type": current_kind, "count": current} if record else None,
        "civs": civ_list,
        "favourite_civ": civ_list[0]["civ"] if civ_list else None,
        "best_civ_wins": max((c["wins"] for c in civ_list), default=0),
        "rivals": rivals,
        "teammates": mates,
        "form": [r[1][0].upper() for r in record[-10:]],   # e.g. W W L W …, oldest to newest
    }


def build_achievements(metrics: dict) -> list:
    out = []
    for key, icon, name, desc, metric, target in ACHIEVEMENTS:
        value = metrics.get(metric, 0) or 0
        out.append({"id": key, "icon": icon, "name": name, "description": desc, "group": ACHIEVEMENT_GROUPS.get(key, "Other"), "metric": metric,
                    "secret": key in SECRET_ACHIEVEMENTS, "earned": value >= target, "progress": min(value, target), "target": target})
    return out


@app.get("/api/players/{player_id}/insights")
async def player_insights(player_id: str):
    user_id = from_public_id(player_id)
    if user_id is None or user_id in HIDDEN_IDS:
        raise HTTPException(status_code=404, detail="Player not found")
    data = await build_player_insights(user_id)
    data["trophies"] = []
    if await fetchval("SELECT to_regclass('tournaments') IS NOT NULL", default=False):
        data["trophies"] = [dict(r) for r in await fetch("""
            WITH mine AS (SELECT 'T' || team_id AS eid FROM tournament_team_members WHERE user_id=$1 AND status='accepted')
            SELECT id, name, finished_at, format,
                   (winner_id=$1 OR winner_id IN (SELECT eid FROM mine)) AS champion,
                   (third_id=$1 OR third_id IN (SELECT eid FROM mine)) AS third FROM tournaments
            WHERE status='finished' AND (winner_id=$1 OR runner_up_id=$1 OR third_id=$1
                  OR winner_id IN (SELECT eid FROM mine) OR runner_up_id IN (SELECT eid FROM mine))
            ORDER BY finished_at DESC
        """, user_id)]
    return data


async def _tournaments_won(user_id: str) -> int:
    """Finished tournaments this member won: on their own (1v1 cups, All Random, free for all) or as a member of the winning team."""
    try:
        return int(await fetchval("""
            WITH mine AS (SELECT 'T' || team_id AS eid FROM tournament_team_members WHERE user_id=$1 AND status='accepted')
            SELECT COUNT(*) FROM tournaments
            WHERE status='finished' AND (winner_id=$1 OR winner_id IN (SELECT eid FROM mine))
        """, user_id, default=0) or 0)
    except Exception:
        return 0


async def build_player_insights(user_id: str) -> dict:
    """Insights for one player (used by public player pages and the member dashboard)."""
    matches = await load_club_matches()
    ins = compute_insights(user_id, matches)

    totals = await fetch("""
        SELECT COALESCE(SUM(wins),0)::int AS wins, COALESCE(SUM(losses),0)::int AS losses
        FROM aoe_queue_stats WHERE user_id=$1
    """, user_id)
    vc_seconds = await fetchval(f"WITH {VC_TOTALS_CTE} SELECT total_secs FROM vc WHERE user_id=$1", user_id, default=0)
    linked = await fetchval("SELECT COUNT(*) FROM aoe4_links WHERE user_id=$1", user_id, default=0)
    wins = max(totals[0]["wins"], ins["wins_in_matches"]) if totals else ins["wins_in_matches"]
    games = (totals[0]["wins"] + totals[0]["losses"]) if totals else 0
    games = max(games, ins["decided_matches"])

    metrics = {"wins": wins, "games": games, "best_streak": ins["best_streak"],
               "best_civ_wins": ins["best_civ_wins"], "civs_played": len(ins["civs"]),
               "duels": ins["duels"], "team_games": ins["team_games"],
               "voice_hours": int(float(vc_seconds or 0) // 3600), "linked": 1 if linked else 0,
               "worst_streak": ins["worst_streak"], "giant_kills": ins["giant_kills"],
               "teammate_count": ins["teammate_count"], "civs_known": ins["civs_known"],
               "tournaments_won": await _tournaments_won(user_id)}

    def top(table, n=5):
        ranked = sorted(table.items(), key=lambda kv: (-kv[1]["games"], -kv[1]["wins"]))
        return [(uid, stats) for uid, stats in ranked if uid not in HIDDEN_IDS][:n]

    top_rivals, top_mates = top(ins["rivals"]), top(ins["teammates"])
    names = await people([u for u, _ in top_rivals + top_mates])
    recent = [m for m in reversed(matches) if user_id in m["players"]][:15]
    return {
        "user_id": to_public_id(user_id),
        "best_streak": ins["best_streak"],
        "current_streak": ins["current_streak"],
        "form": ins["form"],
        "favourite_civ": ins["favourite_civ"],
        "civs": ins["civs"],
        "rivals": [{**names[u], **s} for u, s in top_rivals],
        "teammates": [{**names[u], **s} for u, s in top_mates],
        "achievements": build_achievements(metrics),
        "recent_matches": [{
            "id": m["id"], "queue_type": m["queue_type"], "result": m["result"],
            "outcome": player_outcome(m, user_id), "civ": m["civs"].get(user_id),
            "created_at": m["created_at"], "player_count": len(m["players"]),
        } for m in recent],
    }


@app.get("/api/civs")
async def civ_stats(queue: str = "all"):
    queue = (queue or "all").lower()
    matches = [m for m in await load_club_matches() if decided(m) and (queue == "all" or m["queue"] == queue)]
    stats = {}

    def entry(civ):
        return stats.setdefault(civ, {"civ": civ, "picks": 0, "wins": 0, "losses": 0, "bans": 0})

    counted = 0
    for m in matches:
        if m["civs"]:
            counted += 1
        for uid, civ in m["civs"].items():
            outcome = player_outcome(m, uid)
            if not civ or outcome is None:
                continue
            e = entry(civ)
            e["picks"] += 1
            e["wins" if outcome == "win" else "losses"] += 1
        for civ in m["bans"]:
            entry(civ)["bans"] += 1
    total_picks = sum(e["picks"] for e in stats.values())
    rows = []
    for e in stats.values():
        e["win_rate"] = round(100 * e["wins"] / e["picks"], 1) if e["picks"] else None
        e["pick_share"] = round(100 * e["picks"] / total_picks, 1) if total_picks else 0.0
        rows.append(e)
    rows.sort(key=lambda e: (-e["picks"], -e["wins"], e["civ"]))
    return {"queue": queue, "matches": len(matches), "matches_with_civs": counted,
            "total_picks": total_picks, "min_games_for_win_rate": 5, "civs": rows}


async def voice_now() -> dict:
    """Members in the server's public voice channels right now, grouped by channel.
    Empty until the bot version that records live voice presence is running."""
    exists = await fetchval("SELECT to_regclass('vc_live') IS NOT NULL", default=False)
    if not exists:
        return {"available": False, "total": 0, "channels": []}
    rows = await fetch("""
        SELECT user_id, username, avatar_url, channel_id, channel_name, joined_at
        FROM vc_live WHERE updated_at >= NOW() - INTERVAL '10 minutes'
        ORDER BY channel_name, joined_at
    """)
    channels = {}
    for r in rows:
        uid = str(r["user_id"])
        if uid in HIDDEN_IDS:
            continue
        ch = channels.setdefault(str(r["channel_id"]), {"name": r["channel_name"], "members": []})
        ch["members"].append({"user_id": to_public_id(uid), "username": r["username"],
                              "avatar_url": r["avatar_url"], "joined_at": r["joined_at"]})
    ordered = sorted(channels.values(), key=lambda c: (-len(c["members"]), c["name"].lower()))
    return {"available": True, "total": sum(len(c["members"]) for c in ordered), "channels": ordered}


@app.get("/api/activity")
async def activity():
    all_matches = await load_matches()
    matches = [m for m in all_matches if not m["tournament"]]
    now = datetime.now(timezone.utc)
    live_window, day, week = now - timedelta(hours=6), now - timedelta(days=1), now - timedelta(days=7)

    def aware(dt):
        return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    live = [m for m in all_matches if m["result"] == "pending" and aware(m["created_at"]) and aware(m["created_at"]) >= live_window]
    finished_today = [m for m in matches if decided(m) and aware(_when(m)) and aware(_when(m)) >= day]
    this_week = [m for m in matches if aware(m["created_at"]) and aware(m["created_at"]) >= week]
    active_players = {p for m in this_week for p in m["players"]}

    week_wins, week_civs, week_games, pairs = {}, {}, {}, {}
    week_decided = [m for m in this_week if decided(m)]
    for m in week_decided:
        for uid in m["team1"] + m["team2"]:
            week_games[uid] = week_games.get(uid, 0) + 1
            if player_outcome(m, uid) == "win":
                week_wins[uid] = week_wins.get(uid, 0) + 1
            civ = m["civs"].get(uid)
            if civ:
                week_civs[civ] = week_civs.get(civ, 0) + 1
        # Rivalries: every pair of players who were on opposite teams
        for a in m["team1"]:
            for b in m["team2"]:
                if a in HIDDEN_IDS or b in HIDDEN_IDS:
                    continue
                key = tuple(sorted((a, b)))
                r = pairs.setdefault(key, {"games": 0, "wins": {key[0]: 0, key[1]: 0}, "last": None})
                r["games"] += 1
                winner = a if player_outcome(m, a) == "win" else b
                r["wins"][winner] += 1
                r["last"] = _when(m)

    # Biggest upset: the win with the largest gap between the losing and winning teams'
    # average rating. Uses the AoE4World ratings the bot froze when the queue popped
    # (exact, at match time) when every player has one; otherwise the community rating
    # for that queue (current value, as the bot does not keep its history).
    elo_rows = await fetch("SELECT user_id, LOWER(queue_type) AS queue, ROUND(AVG(elo))::int AS elo FROM aoe_queue_stats GROUP BY user_id, LOWER(queue_type)")
    elo = {(str(r["user_id"]), r["queue"]): r["elo"] for r in elo_rows if r["elo"] is not None}
    upset = None
    for m in week_decided:
        winners, losers = (m["team1"], m["team2"]) if m["result"] == "team1" else (m["team2"], m["team1"])
        snap = {u: _rating_number(v) for u, v in (m["elo_snapshot"] or {}).items()}
        if winners and losers and all(snap.get(u) for u in winners + losers):
            w, l, basis = [snap[u] for u in winners], [snap[u] for u in losers], "aoe4world"
        else:
            w = [elo[(u, m["queue"])] for u in winners if (u, m["queue"]) in elo]
            l = [elo[(u, m["queue"])] for u in losers if (u, m["queue"]) in elo]
            basis = "community"
            if len(w) != len(winners) or len(l) != len(losers):
                continue
        if not w or not l:
            continue
        gap = round(sum(l) / len(l) - sum(w) / len(w))
        if gap >= 50 and (upset is None or gap > upset[1]):
            upset = (m, gap, basis)

    streaks = {}
    for m in matches:            # oldest first, so the final value is the current run of wins
        if not decided(m):
            continue
        for uid in m["team1"] + m["team2"]:
            streaks[uid] = streaks.get(uid, 0) + 1 if player_outcome(m, uid) == "win" else 0

    top_winner = max(((u, w) for u, w in week_wins.items() if u not in HIDDEN_IDS), key=lambda x: x[1], default=None)
    hot = max(((u, s) for u, s in streaks.items() if u not in HIDDEN_IDS and s >= 2), key=lambda x: x[1], default=None)
    top_civ = max(week_civs.items(), key=lambda x: x[1], default=None)
    busiest = max(((u, g) for u, g in week_games.items() if u not in HIDDEN_IDS), key=lambda x: x[1], default=None)
    rivalry = max(((k, v) for k, v in pairs.items() if v["games"] >= 2),
                  key=lambda kv: (kv[1]["games"], kv[1]["last"] or datetime.min.replace(tzinfo=timezone.utc)), default=None)

    live_views = {m["id"]: live_view(m["state"]) for m in live}
    ids = [p for m in live for p in m["team1"] + m["team2"] + m["players"]]
    ids += [p for v in live_views.values() if v for p in v["team1"] + v["team2"] + v["pool"]]
    ids += [u for u in (top_winner[0] if top_winner else None, hot[0] if hot else None) if u]
    ids += [busiest[0]] if busiest else []
    ids += list(rivalry[0]) if rivalry else []
    ids += (upset[0]["team1"] + upset[0]["team2"]) if upset else []
    names = await people(ids)
    return {
        "in_progress": [{
            "id": m["id"], "queue_type": m["queue_type"], "started_at": m["created_at"],
            "team1": [names[u] for u in (live_views[m["id"]] or m)["team1"] if u in names],
            "team2": [names[u] for u in (live_views[m["id"]] or m)["team2"] if u in names],
            "players": [names[u] for u in m["players"] if u in names],
            "player_count": len(m["players"]),
            "phase": live_views[m["id"]]["phase"] if live_views[m["id"]] else None,
            "phase_label": live_views[m["id"]]["phase_label"] if live_views[m["id"]] else None,
            "map": live_views[m["id"]]["map"] if live_views[m["id"]] else None,
            "pool_count": len(live_views[m["id"]]["pool"]) if live_views[m["id"]] else 0,
        } for m in reversed(live)],
        "voice_now": await voice_now(),
        "played_last_24h": len(finished_today),
        "active_players_7d": len(active_players),
        "week": {
            "most_wins": {**names[top_winner[0]], "wins": top_winner[1]} if top_winner else None,
            "hottest_streak": {**names[hot[0]], "streak": hot[1]} if hot else None,
            "most_played_civ": {"civ": top_civ[0], "picks": top_civ[1]} if top_civ else None,
            "most_active": {**names[busiest[0]], "games": busiest[1]} if busiest else None,
            "rivalry": {
                "players": [{**names[u], "wins": rivalry[1]["wins"][u]} for u in rivalry[0]],
                "games": rivalry[1]["games"],
            } if rivalry else None,
            "biggest_upset": {
                "match_id": upset[0]["id"], "queue_type": upset[0]["queue_type"], "rating_gap": upset[1],
                "rating_basis": upset[2],
                "winners": [names[u] for u in (upset[0]["team1"] if upset[0]["result"] == "team1" else upset[0]["team2"]) if u in names],
                "losers": [names[u] for u in (upset[0]["team2"] if upset[0]["result"] == "team1" else upset[0]["team1"]) if u in names],
            } if upset else None,
        },
    }


# ---------------------------------------------------------------------------
# Accounts: "Log in with Discord"
# There are no passwords. Discord confirms who the visitor is and gives us their
# Discord ID, the same ID all bot data uses, so a member's matches, voice time and
# AoE4 link belong to their account automatically. Logging in for the first time
# is the sign-up. Requested scopes: identify (ID, name, avatar) and guilds (only to
# check whether they are in our server; the list is not stored).
# ---------------------------------------------------------------------------
DISCORD_API = "https://discord.com/api/v10"
DISCORD_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
DISCORD_GUILD_ID = os.getenv("DISCORD_GUILD_ID", "").strip()
DISCORD_INVITE_URL = os.getenv("DISCORD_INVITE_URL", "https://discord.gg/thecheeseclub").strip()
SESSION_COOKIE, STATE_COOKIE = "cc_session", "cc_oauth"
SESSION_SECONDS = 30 * 24 * 3600
_session_epochs: dict = {}        # member id -> current session epoch (raised by "Log out everywhere")
_SESSION_KEY = hashlib.sha256(
    b"cheese-club-session:" + (os.getenv("SESSION_SECRET") or _ID_KEY.hex()).encode()).digest()
_search_log: dict = {}           # user id -> recent AoE4 search times (simple rate limit)
_club_guild_cache = {"id": None}


def login_enabled() -> bool:
    return bool(DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET)


def _sign(data: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(_SESSION_KEY, raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{mac}"


def _unsign(token: Optional[str]) -> Optional[dict]:
    if not token or "." not in token:
        return None
    raw, mac = token.rsplit(".", 1)
    if not hmac.compare_digest(mac, hmac.new(_SESSION_KEY, raw.encode(), hashlib.sha256).hexdigest()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) and data.get("exp", 0) > time.time() else None


def _session(token: Optional[str]) -> Optional[dict]:
    data = _unsign(token)
    if data and data.get("uid") and int(data.get("v") or 0) < _session_epochs.get(data["uid"], 0):
        return None                                  # logged out everywhere after this session started
    return data


def current_user(request: Request) -> Optional[dict]:
    return _session(request.cookies.get(SESSION_COOKIE))


def _uid_from_headers(headers: dict) -> Optional[str]:
    """For the rate limiter: the logged-in member behind a request, from its raw headers."""
    from http.cookies import SimpleCookie
    jar = SimpleCookie()
    try:
        jar.load(headers.get("cookie", ""))
    except Exception:
        return None
    morsel = jar.get(SESSION_COOKIE)
    data = _session(morsel.value) if morsel else None
    return data.get("uid") if data else None


def _safe_next(value: Optional[str], default: str = "/dashboard") -> str:
    value = (value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else default


def _cookie_args(request: Request, max_age: int) -> dict:
    return {"max_age": max_age, "httponly": True, "samesite": "lax", "path": "/",
            "secure": site_url(request).startswith("https://")}


def _avatar_url(user: dict) -> str:
    if user.get("avatar"):
        return f"https://cdn.discordapp.com/avatars/{user['id']}/{user['avatar']}.png?size=128"
    return f"https://cdn.discordapp.com/embed/avatars/{(int(user['id']) >> 22) % 6}.png"


async def club_guild_id() -> Optional[str]:
    """The Cheese Club server's ID: DISCORD_GUILD_ID, or the server the bot syncs members from."""
    if DISCORD_GUILD_ID:
        return DISCORD_GUILD_ID
    if not _club_guild_cache["id"]:
        _club_guild_cache["id"] = await fetchval("""
            SELECT guild_id FROM discord_member_profiles GROUP BY guild_id ORDER BY COUNT(*) DESC LIMIT 1
        """, default=None)
    return _club_guild_cache["id"]


def require_login(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please log in first.")
    return user


def require_same_site(request: Request):
    """Block cross-site requests that try to change a member's account (CSRF)."""
    from urllib.parse import urlsplit
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    source_host = urlsplit(source).netloc.lower()
    allowed = {urlsplit(site_url(request)).netloc.lower(),
               request.headers.get("x-forwarded-host", request.headers.get("host", "")).split(",")[0].strip().lower()}
    if not source_host or source_host not in allowed:
        raise HTTPException(status_code=403, detail="This request must come from the website.")


@app.get("/auth/login", include_in_schema=False)
async def auth_login(request: Request, next: str = "/dashboard"):
    if not login_enabled():
        return RedirectResponse("/login?error=unavailable", status_code=302)
    state = secrets.token_urlsafe(24)
    query = httpx.QueryParams({
        "client_id": DISCORD_CLIENT_ID, "response_type": "code", "scope": "identify guilds",
        "redirect_uri": site_url(request) + "/auth/callback", "state": state, "prompt": "none",
    })
    response = RedirectResponse(f"{DISCORD_AUTHORIZE}?{query}", status_code=302)
    response.set_cookie(STATE_COOKIE, _sign({"s": state, "n": _safe_next(next), "exp": time.time() + 600}),
                        **_cookie_args(request, 600))
    return response


@app.get("/auth/callback", include_in_schema=False)
async def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    saved = _unsign(request.cookies.get(STATE_COOKIE))
    if error:
        return RedirectResponse("/login?error=cancelled", status_code=302)
    if not saved or not code or not hmac.compare_digest(saved.get("s", ""), state):
        return RedirectResponse("/login?error=expired", status_code=302)
    try:
        token = await http_client.post(f"{DISCORD_API}/oauth2/token", auth=(DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET), data={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": site_url(request) + "/auth/callback"})
        token.raise_for_status()
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
        me = await http_client.get(f"{DISCORD_API}/users/@me", headers=headers)
        me.raise_for_status()
        user = me.json()
        guild = await club_guild_id()
        in_guild = False
        guilds = await http_client.get(f"{DISCORD_API}/users/@me/guilds", headers=headers)
        if guilds.status_code == 200 and guild:
            in_guild = any(str(g.get("id")) == str(guild) for g in guilds.json())
    except Exception:
        log.exception("Discord login failed")
        return RedirectResponse("/login?error=discord", status_code=302)
    session = {"uid": str(user["id"]), "name": user.get("global_name") or user.get("username") or "Member",
               "avatar": _avatar_url(user), "g": in_guild, "exp": time.time() + SESSION_SECONDS}
    try:
        await mark_website_user(str(user["id"]), force=True)
    except Exception:
        log.exception("Could not record website user")
    session["v"] = _session_epochs.get(str(user["id"]), 0)
    response = RedirectResponse(saved.get("n") or "/dashboard", status_code=302)
    response.set_cookie(SESSION_COOKIE, _sign(session), **_cookie_args(request, SESSION_SECONDS))
    # a readable hint (no personal data) so the header can show the member state before the page has loaded
    response.set_cookie("cc_in", "1", max_age=SESSION_SECONDS, path="/", samesite="lax", secure=_cookie_args(request, 1).get("secure", False))
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


@app.get("/auth/logout", include_in_schema=False)
async def auth_logout(next: str = "/"):
    response = RedirectResponse(_safe_next(next, "/"), status_code=302)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie("cc_in", path="/")
    return response


async def _link_row(user_id: str):
    guild = await club_guild_id()
    rows = await fetch("""
        SELECT profile_id, aoe4_name, bypassed, linked_at FROM aoe4_links
        WHERE user_id=$1 AND ($2::text IS NULL OR guild_id=$2) ORDER BY linked_at DESC LIMIT 1
    """, user_id, guild)
    return rows[0] if rows else None


@app.get("/api/me")
async def api_me(request: Request):
    user = current_user(request)
    if not user:
        return {"logged_in": False, "login_enabled": login_enabled()}
    uid = user["uid"]
    await mark_website_user(uid)
    guild = await club_guild_id()
    present = await fetchval("""
        SELECT COUNT(*) FROM discord_member_profiles
        WHERE user_id=$1 AND is_present AND ($2::text IS NULL OR guild_id=$2)
    """, uid, guild, default=0)
    link = await _link_row(uid)
    hidden = await fetchval("SELECT hidden FROM website_member_settings WHERE user_id=$1", uid, default=False)
    return {
        "logged_in": True, "user_id": to_public_id(uid), "id_hint": id_hint(uid),
        "username": user.get("name"), "avatar_url": user.get("avatar"),
        "in_server": bool(present) or bool(user.get("g")), "invite_url": DISCORD_INVITE_URL,
        "hidden": bool(hidden),
        "aoe4": {"profile_id": link["profile_id"], "name": link["aoe4_name"], "bypassed": link["bypassed"],
                 "linked_at": link["linked_at"]} if link and link["profile_id"] else None,
    }


def _candidate(player: dict) -> dict:
    boards = player.get("leaderboards") or player.get("modes") or {}
    def rating(*keys):
        for k in keys:
            v = boards.get(k)
            if isinstance(v, dict) and v.get("rating"):
                return v["rating"]
        return None
    return {"profile_id": player.get("profile_id"), "name": player.get("name"), "country": player.get("country"),
            "solo_elo": rating("rm_solo", "rm_1v1"), "team_elo": rating("rm_team"),
            "last_game_at": player.get("last_game_at")}


@app.post("/api/me/logout-everywhere")
async def api_logout_everywhere(request: Request):
    """End every session of this member, on every device (this one included)."""
    user = require_login(request)
    require_same_site(request)
    epoch = await fetchval("""
        INSERT INTO website_users (user_id, session_epoch) VALUES ($1, 1)
        ON CONFLICT (user_id) DO UPDATE SET session_epoch = website_users.session_epoch + 1 RETURNING session_epoch
    """, user["uid"], default=None)
    if epoch:
        _session_epochs[user["uid"]] = int(epoch)
    response = JSONResponse({"message": "You've been logged out on every device."})
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie("cc_in", path="/")
    return response


@app.get("/api/me/aoe4/search")
async def api_aoe4_search(request: Request, name: str = ""):
    user = require_login(request)
    name = (name or "").strip()[:60]
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Type at least 2 characters.")
    now = time.time()
    recent = [t for t in _search_log.get(user["uid"], []) if now - t < 60]
    if len(recent) >= 15:
        raise HTTPException(status_code=429, detail="Too many searches. Wait a minute and try again.")
    _search_log[user["uid"]] = recent + [now]
    # A pasted AoE4World profile link or ID
    match = re.search(r"aoe4world\.com/players/(\d+)", name)
    pid = match.group(1) if match else (name if name.isdigit() and 3 <= len(name) <= 12 else None)
    try:
        if pid:
            r = await http_client.get(f"{AOE4WORLD_API}/players/{pid}")
            return {"results": [_candidate(r.json())] if r.status_code == 200 else []}
        # Same approach as the bot's /aoe4link: exact match first, then a wider search,
        # then the name without decorations such as stars or brackets.
        queries = [name]
        stripped = " ".join("".join(ch for ch in name if ch.isalnum() or ch.isspace()).split())
        if stripped and stripped.casefold() != name.casefold():
            queries.append(stripped)
        for q in queries:
            for params in ({"query": q, "exact": "true"}, {"query": q}):
                r = await http_client.get(f"{AOE4WORLD_API}/players/search", params=params)
                if r.status_code == 200 and (r.json().get("players") or []):
                    return {"results": [_candidate(p) for p in r.json()["players"][:8]]}
        return {"results": []}
    except Exception:
        raise HTTPException(status_code=503, detail="AoE4World didn't respond. Try again in a minute.")


@app.post("/api/me/aoe4")
async def api_aoe4_link(request: Request):
    user = require_login(request)
    require_same_site(request)
    body = await request.json()
    try:
        profile_id = int(body.get("profile_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Pick a profile from the list.")
    r = await http_client.get(f"{AOE4WORLD_API}/players/{profile_id}")
    if r.status_code != 200 or not r.json().get("profile_id"):
        raise HTTPException(status_code=404, detail="That AoE4World profile couldn't be found.")
    guild = await club_guild_id()
    if not guild:
        raise HTTPException(status_code=503, detail="Linking isn't available yet. Please try again later.")
    name = r.json().get("name") or "?"
    # Identical to the bot's own link command, so the bot sees it straight away
    await fetch("""
        INSERT INTO aoe4_links (guild_id, user_id, profile_id, aoe4_name, bypassed)
        VALUES ($1, $2, $3, $4, FALSE)
        ON CONFLICT (guild_id, user_id)
        DO UPDATE SET profile_id=$3, aoe4_name=$4, bypassed=FALSE, linked_at=NOW()
    """, guild, user["uid"], profile_id, name)
    _rating_cache.pop(str(profile_id), None)
    return {"ok": True, "profile_id": profile_id, "name": name}


@app.delete("/api/me/aoe4")
async def api_aoe4_unlink(request: Request):
    user = require_login(request)
    require_same_site(request)
    guild = await club_guild_id()
    # Keep an admin's queue bypass if there is one; otherwise remove the link entirely.
    await fetch("""
        UPDATE aoe4_links SET profile_id=NULL, aoe4_name=NULL
        WHERE guild_id=$1 AND user_id=$2 AND bypassed
    """, guild, user["uid"])
    await fetch("DELETE FROM aoe4_links WHERE guild_id=$1 AND user_id=$2 AND NOT bypassed", guild, user["uid"])
    return {"ok": True}


def _week_start(dt: datetime) -> datetime:
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    day = dt.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


@app.get("/api/me/dashboard")
async def api_dashboard(request: Request):
    """Everything on a member's Dashboard. Works even if they hid their public profile."""
    user = require_login(request)
    uid = user["uid"]
    ins = await build_player_insights(uid)
    totals = await fetch("""
        SELECT COALESCE(SUM(wins),0)::int AS wins, COALESCE(SUM(losses),0)::int AS losses
        FROM aoe_queue_stats WHERE user_id=$1
    """, uid)
    wins, losses = (totals[0]["wins"], totals[0]["losses"]) if totals else (0, 0)

    # Club rank: same order as the leaderboard's "All queues" view (wins, then games)
    ranking = await fetch("""
        SELECT user_id FROM aoe_queue_stats GROUP BY user_id
        HAVING SUM(wins + losses) >= 1
        ORDER BY SUM(wins) DESC, SUM(wins + losses) DESC
    """)
    ranked = [str(r["user_id"]) for r in ranking if str(r["user_id"]) not in HIDDEN_IDS or str(r["user_id"]) == uid]
    rank = ranked.index(uid) + 1 if uid in ranked else None

    # Last 10 weeks: wins and losses, and voice hours
    this_week = _week_start(datetime.now(timezone.utc))
    weeks = [this_week - timedelta(weeks=i) for i in range(9, -1, -1)]
    wl = {w: [0, 0] for w in weeks}
    for m in await load_club_matches():
        outcome = player_outcome(m, uid)
        when = _when(m)
        if outcome is None or not when:
            continue
        wk = _week_start(when)
        if wk in wl:
            wl[wk][0 if outcome == "win" else 1] += 1
    voice_rows = await fetch("""
        SELECT date_trunc('week', left_at AT TIME ZONE 'UTC') AS wk, SUM(duration_s)::float AS secs
        FROM vc_logs WHERE user_id=$1 AND left_at >= $2 GROUP BY wk
    """, uid, weeks[0])
    voice = {(r["wk"].replace(tzinfo=timezone.utc) if r["wk"].tzinfo is None else r["wk"]): r["secs"] for r in voice_rows}

    in_voice = None
    if await fetchval("SELECT to_regclass('vc_live') IS NOT NULL", default=False):
        in_voice = await fetchval("""
            SELECT channel_name FROM vc_live
            WHERE user_id=$1 AND updated_at >= NOW() - INTERVAL '10 minutes' LIMIT 1
        """, uid, default=None)

    last = next((m for m in ins["recent_matches"] if m["outcome"] in ("win", "loss")), None)
    in_progress = [a for a in ins["achievements"] if not a["earned"] and not a["secret"]]
    in_progress.sort(key=lambda a: a["progress"] / a["target"], reverse=True)
    return {
        "record": {"wins": wins, "losses": losses, "games": wins + losses},
        "current_streak": ins["current_streak"], "best_streak": ins["best_streak"],
        "rank": rank, "ranked_players": len(ranked),
        "weeks": [{"week": w.date().isoformat(), "wins": wl[w][0], "losses": wl[w][1],
                   "voice_hours": round((voice.get(w) or 0) / 3600, 1)} for w in weeks],
        "civs": ins["civs"],
        "last_match": last,
        "achievements_earned": sum(1 for a in ins["achievements"] if a["earned"]),
        "achievements_total": sum(1 for a in ins["achievements"] if a["earned"] or not a["secret"]),
        "achievements_next": in_progress[:3],
        "in_voice": in_voice,
    }


_history_cache: dict = {}


async def aoe4world_history(profile_id) -> dict:
    """Solo and Team rating history from AoE4World (cached 30 minutes)."""
    key = str(profile_id)
    cached = _history_cache.get(key)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    result = {"solo": [], "team": []}
    try:
        r = await http_client.get(f"{AOE4WORLD_API}/players/{key}")
        if r.status_code == 200:
            modes = r.json().get("modes") or {}
            for name, mode in (("solo", "rm_solo"), ("team", "rm_team")):
                history = (modes.get(mode) or {}).get("rating_history") or {}
                points = []
                for k, entry in history.items():
                    if not isinstance(entry, dict) or entry.get("rating") is None:
                        continue
                    when = None
                    try:
                        when = datetime.fromisoformat(str(k).replace("Z", "+00:00"))
                    except ValueError:
                        if str(k).isdigit() and len(str(k)) == 10:
                            when = datetime.fromtimestamp(int(k), timezone.utc)
                    points.append({"t": when.isoformat() if when else None, "key": str(k), "rating": entry["rating"]})
                # Order by time when the keys are dates, otherwise by game ID
                points.sort(key=lambda p: p["t"] or "") if all(p["t"] for p in points) else \
                    points.sort(key=lambda p: int(p["key"]) if p["key"].isdigit() else 0)
                result[name] = [{"t": p["t"], "rating": p["rating"]} for p in points]
    except Exception:
        log.exception("Could not load AoE4World rating history")
    _history_cache[key] = (time.monotonic() + RATING_CACHE_SECONDS, result)
    return result


@app.get("/api/me/stats")
async def api_my_stats(request: Request, days: int = 90):
    user = require_login(request)
    uid = user["uid"]
    since = datetime.now(timezone.utc) - timedelta(days=days) if days and days > 0 else None
    queues, times = {}, []
    for m in await load_club_matches():
        outcome = player_outcome(m, uid)
        when = _when(m)
        if outcome is None or not when:
            continue
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        if since and when < since:
            continue
        q = queues.setdefault(m["queue"] or "other", {"queue": m["queue_type"], "games": 0, "wins": 0})
        q["games"] += 1
        q["wins"] += outcome == "win"
        times.append(when.isoformat())
    link = await _link_row(uid)
    history = {"solo": [], "team": []}
    if link and link["profile_id"]:
        history = await aoe4world_history(link["profile_id"])
        if since:
            history = {k: [p for p in v if not p["t"] or datetime.fromisoformat(p["t"]) >= since] for k, v in history.items()}
    order = {"1v1": 1, "2v2": 2, "3v3": 3, "4v4": 4, "4v3": 5, "3v2": 6, "5v3": 7, "2v1": 8}
    return {
        "days": days,
        "linked": bool(link and link["profile_id"]),
        "rating_history": history,
        "queues": sorted(queues.values(), key=lambda q: order.get(str(q["queue"]).lower(), 9)),
        "match_times": times[-1000:],
    }


# ---------------------------------------------------------------------------
# Queues. The Discord bot is in charge: it publishes who is waiting
# (aoe_queue_live) and carries out Join/Leave requests made here
# (aoe_queue_requests) with the same code as its Discord queue menu.
# ---------------------------------------------------------------------------
QUEUE_ORDER = ["1v1", "2v2", "3v3", "4v4", "4v3", "3v2", "5v3", "2v1"]   # same order as the Discord queue menu
_queue_request_times: dict = {}


async def _queue_tables_ready() -> bool:
    return bool(await fetchval("SELECT to_regclass('aoe_queue_live') IS NOT NULL AND to_regclass('aoe_queue_requests') IS NOT NULL", default=False))


async def queue_snapshot() -> dict:
    """Live queues as published by the bot, with display names (Discord IDs stay raw here)."""
    if not await _queue_tables_ready():
        return {"available": False}
    guild = await club_guild_id()
    rows = await fetch("""
        SELECT queues, require_voice, updated_at, updated_at >= NOW() - INTERVAL '60 seconds' AS online
        FROM aoe_queue_live WHERE ($1::text IS NULL OR guild_id=$1) ORDER BY updated_at DESC LIMIT 1
    """, guild)
    if not rows:
        return {"available": False}
    data = json_obj_safe(rows[0]["queues"])
    ids = [p["user_id"] for q in data.values() if isinstance(q, dict) for p in q.get("players", [])]
    names = await people(ids)
    queues = []
    for qt in QUEUE_ORDER + [q for q in data if q not in QUEUE_ORDER]:
        q = data.get(qt)
        if not isinstance(q, dict):
            continue
        players = [{**names.get(str(p["user_id"]), {}), "raw_id": str(p["user_id"]), "joined_at": p.get("joined_at")}
                   for p in q.get("players", [])]
        queues.append({"queue": qt, "size": q.get("size"), "players": players})
    return {"available": True, "online": bool(rows[0]["online"]), "require_voice": bool(rows[0]["require_voice"]),
            "updated_at": rows[0]["updated_at"], "queues": queues}


def json_obj_safe(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _public_queues(snap: dict) -> dict:
    out = dict(snap)
    if snap.get("available"):
        out["queues"] = [{**q, "players": [{k: v for k, v in p.items() if k != "raw_id"} for p in q["players"]]}
                         for q in snap["queues"]]
    return out


@app.get("/api/queue")
async def api_queue():
    """Who is waiting in each queue right now (public)."""
    return _public_queues(await queue_snapshot())


@app.get("/api/me/queue")
async def api_my_queue(request: Request):
    user = require_login(request)
    uid = user["uid"]
    snap = await queue_snapshot()
    my_queue = None
    if snap.get("available"):
        for q in snap["queues"]:
            for p in q["players"]:
                if p["raw_id"] == uid:
                    my_queue = {"queue": q["queue"], "joined_at": p["joined_at"], "count": len(q["players"]), "size": q["size"]}
    guild = await club_guild_id()
    present = await fetchval("""
        SELECT COUNT(*) FROM discord_member_profiles
        WHERE user_id=$1 AND is_present AND ($2::text IS NULL OR guild_id=$2)
    """, uid, guild, default=0)
    link = await _link_row(uid)
    in_voice = None
    if await fetchval("SELECT to_regclass('vc_live') IS NOT NULL", default=False):
        in_voice = await fetchval("""
            SELECT channel_name FROM vc_live WHERE user_id=$1 AND updated_at >= NOW() - INTERVAL '10 minutes' LIMIT 1
        """, uid, default=None)
    now = datetime.now(timezone.utc)
    match = next((m for m in reversed(await load_matches())
                  if m["result"] == "pending" and uid in m["players"]
                  and (m["created_at"] if m["created_at"].tzinfo else m["created_at"].replace(tzinfo=timezone.utc)) >= now - timedelta(hours=6)), None)
    pending = None
    if snap.get("available"):
        pending = await fetchval("""
            SELECT id FROM aoe_queue_requests WHERE user_id=$1 AND status='pending' ORDER BY id DESC LIMIT 1
        """, uid, default=None)
    return {
        "available": bool(snap.get("available")), "online": bool(snap.get("online")),
        "require_voice": bool(snap.get("require_voice", True)),
        "in_server": bool(present) or bool(user.get("g")),
        "linked": bool(link and (link["profile_id"] or link["bypassed"])),
        "in_voice": in_voice, "my_queue": my_queue, "pending_request": pending,
        "match": {"id": match["id"], "queue_type": match["queue_type"]} if match else None,
        "invite_url": DISCORD_INVITE_URL,
    }


@app.post("/api/me/queue")
async def api_queue_action(request: Request):
    user = require_login(request)
    require_same_site(request)
    body = await request.json()
    action = str(body.get("action") or "")
    queue_type = str(body.get("queue_type") or "").lower() or None
    if action not in ("join", "leave") or (action == "join" and queue_type not in QUEUE_ORDER):
        raise HTTPException(status_code=400, detail="Choose a queue to join.")
    if not await _queue_tables_ready():
        raise HTTPException(status_code=503, detail="Queueing from the website isn't switched on yet.")
    snap = await queue_snapshot()
    if not snap.get("online"):
        raise HTTPException(status_code=503, detail="The queue bot is offline right now. Please try again shortly.")
    now = time.time()
    if now - _queue_request_times.get(user["uid"], 0) < 2:
        raise HTTPException(status_code=429, detail="One moment, your last request is still being handled.")
    busy = await fetchval("SELECT id FROM aoe_queue_requests WHERE user_id=$1 AND status='pending' LIMIT 1", user["uid"], default=None)
    if busy:
        raise HTTPException(status_code=429, detail="One moment, your last request is still being handled.")
    _queue_request_times[user["uid"]] = now
    guild = await club_guild_id()
    request_id = await fetchval("""
        INSERT INTO aoe_queue_requests (guild_id, user_id, action, queue_type) VALUES ($1, $2, $3, $4) RETURNING id
    """, guild, user["uid"], action, queue_type)
    return {"request_id": request_id}


@app.get("/api/me/queue/requests/{request_id}")
async def api_queue_request_status(request: Request, request_id: int):
    user = require_login(request)
    rows = await fetch("SELECT status, message FROM aoe_queue_requests WHERE id=$1 AND user_id=$2", request_id, user["uid"])
    if not rows:
        raise HTTPException(status_code=404, detail="Request not found")
    return {"status": rows[0]["status"], "message": rows[0]["message"]}


# ---------------------------------------------------------------------------
# Queue alerts (sent by the bot) and the notification bell
# ---------------------------------------------------------------------------
_user_seen_marks: dict = {}
ALERT_WHEN = ("one_away", "two_away", "first_join")
ALERT_DEFAULTS = {"enabled": False, "queues": [], "alert_when": "one_away", "quiet_enabled": False,
                  "quiet_start": 0, "quiet_end": 540, "tz": "UTC", "via_dm": True, "via_web": True,
                  "via_browser": False}


async def mark_website_user(user_id: str, force: bool = False):
    now = time.monotonic()
    last = _user_seen_marks.get(user_id)
    if not force and last is not None and now - last < 300:
        return
    _user_seen_marks[user_id] = now
    await fetch("""
        INSERT INTO website_users (user_id) VALUES ($1)
        ON CONFLICT (user_id) DO UPDATE SET last_seen=NOW()
    """, user_id)


async def notify(user_id: str, kind: str, title: str, body: str = None, link: str = None, ref: str = None):
    await fetch("""
        INSERT INTO member_notifications (user_id, kind, ref, title, body, link)
        VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING
    """, user_id, kind, ref, title, body, link)


@app.get("/api/me/alerts")
async def api_get_alerts(request: Request):
    user = require_login(request)
    rows = await fetch("SELECT * FROM member_alert_settings WHERE user_id=$1", user["uid"])
    s = dict(ALERT_DEFAULTS)
    extra = {"saved": False, "muted_until": None, "last_alert_at": None, "dm_status": None,
             "test_requested_at": None, "test_done_at": None}
    if rows:
        r = dict(rows[0])
        s.update({k: r[k] for k in ALERT_DEFAULTS})
        extra.update({k: r[k] for k in ("muted_until", "last_alert_at", "dm_status", "test_requested_at", "test_done_at")})
        extra["saved"] = True
    return {**s, **extra, "queue_options": QUEUE_ORDER}


@app.post("/api/me/alerts")
async def api_save_alerts(request: Request):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    queues = [q for q in QUEUE_ORDER if q in (b.get("queues") or [])]
    alert_when = b.get("alert_when") if b.get("alert_when") in ALERT_WHEN else "one_away"
    try:
        quiet_start = max(0, min(1439, int(b.get("quiet_start", 0))))
        quiet_end = max(0, min(1439, int(b.get("quiet_end", 540))))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Quiet hours need a start and an end time.")
    tz = str(b.get("tz") or "UTC")[:64]
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except Exception:
        tz = "UTC"
    enabled = bool(b.get("enabled"))
    if enabled and not queues:
        raise HTTPException(status_code=400, detail="Pick at least one queue, or switch alerts off.")
    via = {k: bool(b.get(k)) for k in ("via_dm", "via_web", "via_browser")}
    if enabled and not any(via.values()):
        raise HTTPException(status_code=400, detail="Choose at least one way to get alerts.")
    await fetch("""
        INSERT INTO member_alert_settings (user_id, enabled, queues, alert_when, quiet_enabled, quiet_start,
                                           quiet_end, tz, via_dm, via_web, via_browser, updated_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,NOW())
        ON CONFLICT (user_id) DO UPDATE SET enabled=$2, queues=$3, alert_when=$4, quiet_enabled=$5,
            quiet_start=$6, quiet_end=$7, tz=$8, via_dm=$9, via_web=$10, via_browser=$11, updated_at=NOW()
    """, user["uid"], enabled, queues, alert_when, bool(b.get("quiet_enabled")), quiet_start, quiet_end,
        tz, via["via_dm"], via["via_web"], via["via_browser"])
    return {"ok": True}


@app.post("/api/me/alerts/test")
async def api_test_alert(request: Request):
    user = require_login(request)
    require_same_site(request)
    rows = await fetch("""
        UPDATE member_alert_settings SET test_requested_at=NOW() WHERE user_id=$1 RETURNING test_requested_at
    """, user["uid"])
    if not rows:
        raise HTTPException(status_code=400, detail="Save your alert settings first.")
    return {"ok": True, "requested_at": rows[0]["test_requested_at"]}


@app.post("/api/me/alerts/unmute")
async def api_unmute_alerts(request: Request):
    user = require_login(request)
    require_same_site(request)
    await fetch("UPDATE member_alert_settings SET muted_until=NULL WHERE user_id=$1", user["uid"])
    return {"ok": True}


@app.get("/api/me/notifications")
async def api_notifications(request: Request, limit: int = 20):
    user = require_login(request)
    limit = max(1, min(limit, 50))
    rows = await fetch("""
        SELECT id, kind, title, body, link, created_at, read_at FROM member_notifications
        WHERE user_id=$1 ORDER BY created_at DESC, id DESC LIMIT $2
    """, user["uid"], limit)
    unread = await fetchval("SELECT COUNT(*) FROM member_notifications WHERE user_id=$1 AND read_at IS NULL",
                            user["uid"], default=0)
    browser = await fetchval("""
        SELECT enabled AND via_browser FROM member_alert_settings WHERE user_id=$1
    """, user["uid"], default=False)
    live = await fetch("""SELECT id, to_jsonb(a)->'active_state'->>'queue_type' AS queue_type FROM aoe_matches a
                          WHERE result='pending' AND (to_jsonb(a)->'active_state'->'all_player_ids') ? $1
                            AND NOT COALESCE((to_jsonb(a)->'active_state'->>'is_tournament')::boolean, FALSE)
                            AND created_at > NOW() - INTERVAL '6 hours' ORDER BY id DESC LIMIT 1""", user["uid"])
    return {"items": [dict(r) for r in rows], "unread": unread, "browser_popups": bool(browser),
            "live_match": {"id": live[0]["id"], "queue_type": live[0]["queue_type"]} if live else None}


@app.post("/api/me/notifications/read")
async def api_notifications_read(request: Request):
    user = require_login(request)
    require_same_site(request)
    body = await request.json()
    ids = [int(i) for i in (body.get("ids") or []) if str(i).isdigit()]
    if body.get("all"):
        await fetch("UPDATE member_notifications SET read_at=NOW() WHERE user_id=$1 AND read_at IS NULL", user["uid"])
    elif ids:
        await fetch("""
            UPDATE member_notifications SET read_at=NOW() WHERE user_id=$1 AND id = ANY($2::bigint[]) AND read_at IS NULL
        """, user["uid"], ids)
    return {"ok": True}


_ach_seed_done = asyncio.Event()
ACH_PACK = "pack_2026_11"


async def _seed_new_achievements():
    """When achievements are added, members who already earned them (from old matches) would all get a 'new achievement'
    notice at once. Once, before the notification job starts, record what they already have as seen."""
    try:
        if await fetchval("SELECT 1 FROM member_achievements_seen WHERE user_id='_system' AND achievement_id=$1", ACH_PACK, default=None):
            return
        users = [r["user_id"] for r in await fetch("SELECT DISTINCT user_id FROM member_achievements_seen WHERE user_id <> '_system'")]
        done = 0
        for uid in users:
            try:
                ins = await build_player_insights(uid)
                for a in ins["achievements"]:
                    if a["earned"] and a["id"] in NEW_ACHIEVEMENTS:
                        await fetch("INSERT INTO member_achievements_seen (user_id, achievement_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", uid, a["id"])
                done += 1
            except Exception:
                log.exception("Achievement seeding failed for one member")
            await asyncio.sleep(0.05)
        await fetch("INSERT INTO member_achievements_seen (user_id, achievement_id) VALUES ('_system',$1) ON CONFLICT DO NOTHING", ACH_PACK)
        log.info("Seeded the new achievements quietly for %d members", done)
    except Exception:
        log.exception("Achievement seeding failed")
    finally:
        _ach_seed_done.set()


async def _notification_loop():
    """Every 30 seconds: match-starting, match-result and achievement notices
    for members who use the website. Safe to repeat (each notice is made once)."""
    try:
        await asyncio.wait_for(_ach_seed_done.wait(), timeout=900)      # let the quiet seeding finish first
    except asyncio.TimeoutError:
        pass
    while True:
        await asyncio.sleep(30)
        try:
            await make_match_notifications()
        except Exception:
            log.exception("Notification job failed")


async def make_match_notifications():
    users = {str(r["user_id"]): r["first_login"] for r in await fetch("SELECT user_id, first_login FROM website_users")}
    if not users:
        return
    matches = await load_matches()
    now = datetime.now(timezone.utc)
    aware = lambda d: d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)
    played_recently = set()
    # Tournament games get their own notices (match ready, knocked out, champion)
    tournament_games = set()
    if await fetchval("SELECT to_regclass('tournament_games') IS NOT NULL", default=False):
        tournament_games = {r["aoe_match_id"] for r in await fetch(
            "SELECT aoe_match_id FROM tournament_games WHERE created_at > NOW() - INTERVAL '2 days'")}
    for m in matches:
        if m["id"] in tournament_games or m["tournament"]:
            for uid in set(m["team1"] + m["team2"]) & users.keys():
                played_recently.add(uid)            # still check for new achievements
            continue
        created, finished = aware(m["created_at"]), aware(m["finished_at"])
        if m["result"] == "pending" and created and created >= now - timedelta(hours=6):
            for uid in set(m["players"]) & users.keys():
                if created >= users[uid]:
                    await notify(uid, "match_started", f"🎮 Your {m['queue_type']} match #{m['id']} is starting",
                                 "Head to Discord for the draft, map veto and civ picks.", "/queue", ref=str(m["id"]))
        if decided(m) and finished and finished >= now - timedelta(hours=24):
            for uid in set(m["team1"] + m["team2"]) & users.keys():
                played_recently.add(uid)
                if finished < users[uid]:
                    continue
                won = player_outcome(m, uid) == "win"
                civ = m["civs"].get(uid)
                await notify(uid, "match_result",
                             f"🏆 You won match #{m['id']} ({m['queue_type']})!" if won else f"Match #{m['id']} ({m['queue_type']}): a loss this time",
                             (f"Played as {civ}. " if civ else "") + ("GG! See how your week is going." if won else "Shake it off. See your stats and go again."),
                             "/dashboard", ref=str(m["id"]))
    # New achievements, for members who played in the last day
    for uid in played_recently:
        ins = await build_player_insights(uid)
        earned = {a["id"]: a for a in ins["achievements"] if a["earned"]}
        seen = {r["achievement_id"] for r in await fetch("SELECT achievement_id FROM member_achievements_seen WHERE user_id=$1", uid)}
        first_time = not seen
        for aid, a in earned.items():
            if aid in seen:
                continue
            await fetch("INSERT INTO member_achievements_seen (user_id, achievement_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", uid, aid)
            if not first_time:      # the first check only records what they already had
                await notify(uid, "achievement", f"{a['icon']} Achievement unlocked: {a['name']}", a["description"],
                             "/dashboard", ref=aid)
        if first_time and not earned:
            await fetch("INSERT INTO member_achievements_seen (user_id, achievement_id) VALUES ($1,'_baseline') ON CONFLICT DO NOTHING", uid)


# ---------------------------------------------------------------------------
# Tournaments (version 1: 1v1, single elimination)
# Lifecycle: signup -> checkin (opens automatically) -> live (starts at the
# scheduled time, or earlier by an admin) -> finished. The website seeds the
# bracket, tracks series scores and advances winners. The Discord bot starts
# each game once both players press Ready, and its normal match result is read
# back here.
# ---------------------------------------------------------------------------
_tournament_lock = asyncio.Lock()


def is_admin(user: Optional[dict]) -> bool:
    return bool(user and user.get("uid") in ADMIN_IDS)


def require_admin(request: Request) -> dict:
    user = require_login(request)
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Only Cheese Club admins can do that.")
    return user


def _aware(d):
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _round_name(r: int, rounds: int, size: int) -> str:
    left = rounds - r
    if left == 0:
        return "Final"
    if left == 1:
        return "Semifinal"
    if left == 2:
        return "Quarterfinal"
    return f"Round of {size // (2 ** (r - 1))}"


def _seed_positions(size: int) -> list:
    """Standard bracket order, e.g. 8 -> [1, 8, 4, 5, 2, 7, 3, 6], so top seeds meet last."""
    order = [1, 2]
    while len(order) < size:
        n = len(order) * 2
        order = [x for s in order for x in (s, n + 1 - s)]
    return order


TEAM_QUEUES = ["2v2", "3v3", "4v4", "4v3", "3v2", "5v3", "2v1"]


async def _player_rating(uid: str, kind: str = "solo") -> int:
    """A player's rating for seeding and balancing. kind="team" (All Random, Team Cup): the AoE4World team (TG)
    rating, or the solo rating if they have no team rating, then the club's own team rating, then its 1v1 rating.
    kind="solo" (1v1 Cup, FFA): the solo rating, then the club's 1v1 rating."""
    link = await _link_row(uid)
    if link and link["profile_id"]:
        r = await aoe4world_ratings(link["profile_id"])
        for key in (("team_elo", "solo_elo") if kind == "team" else ("solo_elo",)):
            if r.get(key):
                return int(r[key])
    for queues in ((TEAM_QUEUES, ["1v1"]) if kind == "team" else (["1v1"],)):
        elo = await fetchval("SELECT elo FROM aoe_queue_stats WHERE user_id=$1 AND LOWER(queue_type) = ANY($2::text[]) ORDER BY elo DESC LIMIT 1",
                             uid, queues, default=0)
        if elo:
            return int(elo)
    return 0


async def _tnotify(uid, kind, title, body, tid, ref):
    try:
        await notify(uid, kind, title, body, f"/tournament/{tid}", ref=ref)
    except Exception:
        log.exception("Tournament notification failed")


def is_team_fmt(t: dict) -> bool:
    return t.get("format") == "teamcup"


async def entrant_members(eid) -> list:
    """Discord IDs behind a bracket entrant: a player ID, or "T<team id>" for a team."""
    if not eid:
        return []
    if str(eid).startswith("T"):
        rows = await fetch("SELECT user_id FROM tournament_team_members WHERE team_id=$1 AND status='accepted'", int(str(eid)[1:]))
        return [r["user_id"] for r in rows]
    return [eid]


async def entrant_info(eids, uid=None) -> dict:
    """Display info for entrants: players as people(), teams as name + members."""
    eids = [e for e in eids if e]
    team_ids = [int(e[1:]) for e in eids if str(e).startswith("T")]
    teams, members = {}, {}
    if team_ids:
        for r in await fetch("SELECT id, name FROM tournament_teams WHERE id = ANY($1::int[])", team_ids):
            teams[r["id"]] = r["name"]
        for r in await fetch("SELECT team_id, user_id FROM tournament_team_members WHERE team_id = ANY($1::int[]) AND status='accepted'", team_ids):
            members.setdefault(r["team_id"], []).append(r["user_id"])
    ppl = await people([e for e in eids if not str(e).startswith("T")] + [u for v in members.values() for u in v])
    out = {}
    for e in eids:
        if str(e).startswith("T"):
            tid_ = int(e[1:]); ms = members.get(tid_, [])
            out[e] = {"username": teams.get(tid_, "Team"), "user_id": None, "team": True,
                      "members": [{**ppl[u], "me": u == uid} for u in ms if u in ppl], "me": bool(uid and uid in ms)}
        elif e in ppl:
            out[e] = {**ppl[e], "team": False, "me": e == uid}
    return out


async def _set_entrant_status(t: dict, eid, status: str):
    if str(eid).startswith("T"):
        await fetch("UPDATE tournament_teams SET status=$2 WHERE id=$1", int(str(eid)[1:]), status)
    else:
        await fetch("UPDATE tournament_players SET status=$3 WHERE tournament_id=$1 AND user_id=$2", t["id"], eid, status)


async def _notify_entrant(t: dict, eid, title: str, body: str, ref: str):
    for uid in await entrant_members(eid):
        await _tnotify(uid, "tournament", title, body, t["id"], ref)


async def _correct_bracket(t: dict, m: dict, win: str) -> str:
    """Change the winner of a finished bracket match, as long as the match it fed
    into hasn't been played yet (or it was the final)."""
    if m["winner_id"] == win:
        return "That's already the winner."
    old = m["winner_id"]
    third_m = None
    if m.get("loser_next_match_id"):                 # a semifinal: the loser also sits in the third-place match
        third_m = (await fetch("SELECT * FROM tournament_matches WHERE id=$1", m["loser_next_match_id"]))[0]
        tplayed = await fetchval("SELECT COUNT(*) FROM tournament_games WHERE tmatch_id=$1 AND status IN ('done','playing')", third_m["id"], default=0)
        if third_m["status"] in ("done", "playing", "starting") or tplayed:
            raise HTTPException(status_code=400, detail="The third-place match has already started, so this result can't be changed any more.")
    if m["next_match_id"]:
        nxt = (await fetch("SELECT * FROM tournament_matches WHERE id=$1", m["next_match_id"]))[0]
        played = await fetchval("SELECT COUNT(*) FROM tournament_games WHERE tmatch_id=$1 AND status IN ('done','playing')", nxt["id"], default=0)
        if nxt["status"] in ("done", "playing", "starting") or played:
            raise HTTPException(status_code=400, detail="The next match has already started, so this result can't be changed any more.")
        col = "p1" if m["next_slot"] == 1 else "p2"
        seed = m["p1_seed"] if win == m["p1_id"] else m["p2_seed"]
        await fetch(f"""UPDATE tournament_matches SET {col}_id=$2, {col}_seed=$3, ready_ids='{{}}', p1_ready_at=NULL, p2_ready_at=NULL,
                        announced=FALSE, updated_at=NOW() WHERE id=$1""", nxt["id"], win, seed)
        await _set_entrant_status(t, win, "playing")
        if third_m:                                  # the old winner is now the loser: into the third-place match
            lcol = "p1" if m["loser_next_slot"] == 1 else "p2"
            lseed = m["p1_seed"] if old == m["p1_id"] else m["p2_seed"]
            await fetch(f"""UPDATE tournament_matches SET {lcol}_id=$2, {lcol}_seed=$3, ready_ids='{{}}', p1_ready_at=NULL, p2_ready_at=NULL,
                            announced=FALSE, updated_at=NOW() WHERE id=$1""", third_m["id"], old, lseed)
    elif m.get("is_third"):
        await fetch("UPDATE tournaments SET third_id=$2 WHERE id=$1", t["id"], win)
    else:
        await fetch("UPDATE tournaments SET winner_id=$2, runner_up_id=$3 WHERE id=$1", t["id"], win, old)
        await _set_entrant_status(t, win, "champion")
    await _set_entrant_status(t, old, "eliminated")
    await fetch("UPDATE tournament_matches SET winner_id=$2, note='Result corrected by an admin', updated_at=NOW() WHERE id=$1", m["id"], win)
    return "Result corrected. The bracket is updated."


async def _start_team_cup(t: dict) -> str:
    tid, size = t["id"], int(t["team_size"])
    teams = [dict(r) for r in await fetch("""
        SELECT tt.*, (SELECT COUNT(*) FROM tournament_team_members m WHERE m.team_id=tt.id AND m.status='accepted') AS accepted
        FROM tournament_teams tt WHERE tournament_id=$1 AND status IN ('registered','waitlist')
        ORDER BY (status='registered') DESC, created_at
    """, tid)]
    ok = [tm for tm in teams if tm["checked_in_at"] and tm["accepted"] == size][:t["max_players"]]
    for tm in teams:
        if tm not in ok:
            await fetch("UPDATE tournament_teams SET status='no_show' WHERE id=$1", tm["id"])
    if len(ok) < 2:
        await fetch("UPDATE tournaments SET status='cancelled', finished_at=NOW() WHERE id=$1", tid)
        for tm in ok:
            await _notify_entrant(t, f"T{tm['id']}", f"{t['name']} was cancelled", "Not enough teams checked in.", f"t{tid}-cancel")
        return "Fewer than 2 teams checked in, so the tournament was cancelled."
    ratings = {}
    for tm in ok:
        ms = await entrant_members(f"T{tm['id']}")
        rs = [await _player_rating(u, "team") for u in ms]
        ratings[f"T{tm['id']}"] = round(sum(rs) / len(rs)) if rs else 0
    order = {f"T{tm['id']}": i for i, tm in enumerate(ok)}
    manual = {f"T{r['id']}": r["manual_seed"] for r in await fetch(
        "SELECT id, manual_seed FROM tournament_teams WHERE tournament_id=$1 AND manual_seed IS NOT NULL", tid)}
    seeded = _order_seeds(t, ratings, order, manual)
    for i, e in enumerate(seeded, 1):
        await fetch("UPDATE tournament_teams SET status='playing', seed=$2, rating=$3 WHERE id=$1", int(e[1:]), i, ratings[e])
    return await _build_bracket(t, seeded, "teams")


async def _start_tournament(t: dict) -> str:
    """Seed and build the bracket. Returns a short message."""
    tid = t["id"]
    if t.get("format") == "teamcup":
        return await _start_team_cup(t)
    if t.get("format") == "random3v3" and t.get("roster_locked_at"):
        # the roster and every round's teams already exist: just go live and open the rounds that are due
        await fetch("UPDATE tournaments SET status='live', started_at=NOW(), current_round=0 WHERE id=$1", tid)
        t = {**t, "status": "live", "current_round": 0}
        times = list(t.get("round_times") or [])
        if times and times[0] and times[0] > datetime.now(timezone.utc):
            # started by an admin ahead of the schedule: round 1 opens now (the other rounds keep their times)
            times[0] = datetime.now(timezone.utc)
            await fetch("UPDATE tournaments SET round_times=$2 WHERE id=$1", tid, times)
            t["round_times"] = times
        return "Started with the locked roster. " + await _advance_locked(t)
    rows = await fetch("""
        SELECT user_id, status, checked_in_at FROM tournament_players WHERE tournament_id=$1
        ORDER BY (status='registered') DESC, signed_up_at
    """, tid)
    playing = [r["user_id"] for r in rows if r["checked_in_at"] and r["status"] in ("registered", "waitlist")][:t["max_players"]]
    for r in rows:
        if r["user_id"] not in playing and r["status"] in ("registered", "waitlist"):
            await fetch("UPDATE tournament_players SET status='no_show' WHERE tournament_id=$1 AND user_id=$2", tid, r["user_id"])
    need = 2 * rt_size(t) if t.get("format") == "random3v3" else 2
    if t.get("format") == "ffa":
        playing = playing[:8]
    if len(playing) < need:
        await fetch("UPDATE tournaments SET status='cancelled', finished_at=NOW() WHERE id=$1", tid)
        for uid in playing:
            await _tnotify(uid, "tournament", f"{t['name']} was cancelled", "Not enough players checked in.", tid, f"t{tid}-cancel")
        return f"Fewer than {need} players checked in, so the tournament was cancelled."
    kind = "team" if t.get("format") == "random3v3" else "solo"
    ratings = {uid: await _player_rating(uid, kind) for uid in playing}
    order = {uid: i for i, uid in enumerate(playing)}
    manual = {r["user_id"]: r["manual_seed"] for r in await fetch(
        "SELECT user_id, manual_seed FROM tournament_players WHERE tournament_id=$1 AND manual_seed IS NOT NULL", tid)}
    seeded = _order_seeds(t, ratings, order, manual)
    for i, uid in enumerate(seeded, 1):
        await fetch("UPDATE tournament_players SET status='playing', seed=$3, rating=$4 WHERE tournament_id=$1 AND user_id=$2",
                    tid, uid, i, ratings[uid])
    if t.get("format") == "random3v3":
        await fetch("UPDATE tournaments SET status='live', started_at=NOW(), current_round=0 WHERE id=$1", tid)
        return f"Started with {len(seeded)} players. " + await _generate_round(t, 1)
    if t.get("format") == "ffa":
        await fetch("UPDATE tournaments SET status='live', started_at=NOW(), current_round=0 WHERE id=$1", tid)
        return f"Started with {len(seeded)} players. " + await _ffa_round(t, 1)
    return await _build_bracket(t, seeded, "players")


async def _build_bracket(t: dict, seeded: list, unit: str) -> str:
    """Single-elimination bracket for players or teams (entrant IDs), top seeds get byes."""
    tid = t["id"]
    size = 2
    while size < len(seeded):
        size *= 2
    rounds = size.bit_length() - 1
    ids = {}
    for r in range(rounds, 0, -1):                       # create later rounds first so we know next ids
        for s in range(1, size // (2 ** r) + 1):
            best_of = t["bo_final"] if r == rounds else t["bo_semi"] if r == rounds - 1 else t["bo_default"]
            nxt = ids.get((r + 1, (s + 1) // 2))
            ids[(r, s)] = await fetchval("""
                INSERT INTO tournament_matches (tournament_id, round, slot, round_name, best_of, next_match_id, next_slot)
                VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id
            """, tid, r, s, _round_name(r, rounds, size), best_of, nxt, 1 if s % 2 else 2)
    if t.get("third_place") and size >= 4 and len(seeded) >= 4:
        third = await fetchval("""INSERT INTO tournament_matches (tournament_id, round, slot, round_name, best_of, is_third)
                                  VALUES ($1,$2,2,'Third place',$3,TRUE) RETURNING id""", tid, rounds, t["bo_semi"])
        for sl in (1, 2):
            await fetch("UPDATE tournament_matches SET loser_next_match_id=$2, loser_next_slot=$3 WHERE id=$1",
                        ids[(rounds - 1, sl)], third, sl)
    positions = _seed_positions(size)
    await fetch("UPDATE tournaments SET status='live', started_at=NOW() WHERE id=$1", tid)
    if manual_rounds(t):
        first = _bracket_opens_at(t, 1, rounds)
        if first is None or first <= datetime.now(timezone.utc):
            await fetch("UPDATE tournaments SET bracket_round_open=1 WHERE id=$1", tid)
    for s in range(1, size // 2 + 1):
        a, b = positions[2 * s - 2], positions[2 * s - 1]
        pa = seeded[a - 1] if a <= len(seeded) else None
        pb = seeded[b - 1] if b <= len(seeded) else None
        await fetch("UPDATE tournament_matches SET p1_id=$2, p1_seed=$3, p2_id=$4, p2_seed=$5 WHERE id=$1",
                    ids[(1, s)], pa, a if pa else None, pb, b if pb else None)
        if pa and pb:
            await _make_ready(ids[(1, s)], t)
        elif pa or pb:
            await _finish_match(ids[(1, s)], pa or pb, t, note="Bye")
    return f"Started with {len(seeded)} {unit}."


async def _bracket_total_rounds(tid: int) -> int:
    return int(await fetchval("SELECT MAX(round) FROM tournament_matches WHERE tournament_id=$1", tid, default=0) or 0)


def _bracket_opens_at(t: dict, rnd: int, total: int):
    """When round `rnd` of a bracket opens. The times are set for a full bracket and counted back from the
    final, so a smaller bracket simply skips the earliest ones."""
    times = t.get("round_times") or []
    if not times or not total:
        return None
    idx = rnd - 1 + (len(times) - total)
    return times[idx] if 0 <= idx < len(times) else None


async def _bracket_round_due(t: dict, rnd: int) -> bool:
    opened = int(await fetchval("SELECT bracket_round_open FROM tournaments WHERE id=$1", t["id"], default=0) or 0)
    if rnd <= opened:
        return True                         # already open (or opened early by an admin)
    if manual_rounds(t):
        return False                        # 'admin or timer': only the round gate opens a round
    when = _bracket_opens_at(t, rnd, await _bracket_total_rounds(t["id"]))
    return when is None or datetime.now(timezone.utc) >= when


def _order_seeds(t: dict, ratings: dict, order: dict, manual: dict) -> list:
    """Entrants in seed order: by rating, at random, or by the numbers an admin set (the rest by rating)."""
    ids = list(ratings)
    mode = t.get("seeding") or "rating"
    if mode == "random":
        import random as _random
        _random.shuffle(ids)
        return ids
    if mode == "manual":
        return sorted(ids, key=lambda e: (manual.get(e) is None, manual.get(e) or 0, -ratings[e], order[e]))
    return sorted(ids, key=lambda e: (-ratings[e], order[e]))


async def _maybe_finish_bracket(t: dict):
    """The tournament is over once every match, including a third-place match, is done."""
    if await fetchval("SELECT COUNT(*) FROM tournament_matches WHERE tournament_id=$1 AND status <> 'done'", t["id"], default=1):
        return
    await fetch("UPDATE tournaments SET status='finished', finished_at=NOW() WHERE id=$1 AND status='live'", t["id"])


async def _make_ready(mid: int, t: dict):
    m0 = await fetch("SELECT round, status, p1_id, p2_id FROM tournament_matches WHERE id=$1", mid)
    if not m0 or m0[0]["status"] != "pending" or not (m0[0]["p1_id"] and m0[0]["p2_id"]):
        return
    if not await _bracket_round_due(t, m0[0]["round"]):
        return                              # the round hasn't opened yet: the tick opens it at its time
    mins = int(t.get("noshow_minutes") or 0)
    rows = await fetch("""
        UPDATE tournament_matches SET status='ready', ready_since=NOW(), updated_at=NOW(),
               ready_by=CASE WHEN $2 > 0 THEN NOW() + make_interval(mins => $2) END
        WHERE id=$1 AND status='pending' RETURNING p1_id, p2_id, round_name, best_of
    """, mid, mins)
    if not rows:
        return
    await fetch("UPDATE tournaments SET bracket_round_open=GREATEST(bracket_round_open, $2) WHERE id=$1", t["id"], m0[0]["round"])
    m = rows[0]
    names = await entrant_info([m["p1_id"], m["p2_id"]])
    for eid, other in ((m["p1_id"], m["p2_id"]), (m["p2_id"], m["p1_id"])):
        await _notify_entrant(t, eid, f"🏆 Your {m['round_name']} is ready vs {names.get(other, {}).get('username', 'your opponent')}",
                              f"{t['name']} · best of {m['best_of']}. Press I'm ready on the tournament page.", f"m{mid}-ready")


async def _finish_match(mid: int, winner: str, t: dict, note: str = None):
    rows = await fetch("""
        UPDATE tournament_matches SET status='done', winner_id=$2, note=COALESCE($3, note), finished_at=NOW(), updated_at=NOW()
        WHERE id=$1 AND status <> 'done' RETURNING p1_id, p2_id, next_match_id, next_slot, round_name, p1_seed, p2_seed,
                                                    loser_next_match_id, loser_next_slot, is_third
    """, mid, winner, note)
    if not rows:
        return
    m = rows[0]
    await fetch("UPDATE tournament_games SET status='void' WHERE tmatch_id=$1 AND status='playing'", mid)
    loser = m["p2_id"] if winner == m["p1_id"] else m["p1_id"]
    seed = m["p1_seed"] if winner == m["p1_id"] else m["p2_seed"]
    if loser:
        await _set_entrant_status(t, loser, "eliminated")
    if m["loser_next_match_id"] and loser:        # the semifinal losers play for third place
        lcol = "p1" if m["loser_next_slot"] == 1 else "p2"
        lseed = m["p2_seed"] if winner == m["p1_id"] else m["p1_seed"]
        third = await fetch(f"""UPDATE tournament_matches SET {lcol}_id=$2, {lcol}_seed=$3, updated_at=NOW() WHERE id=$1
                                RETURNING p1_id, p2_id""", m["loser_next_match_id"], loser, lseed)
        if third and third[0]["p1_id"] and third[0]["p2_id"]:
            await _make_ready(m["loser_next_match_id"], t)
    if m["next_match_id"]:
        if loser:
            await _notify_entrant(t, loser, f"Out of the final stage of {t['name']}" if m["loser_next_match_id"] else f"Out of {t['name']}",
                                  f"Lost the {m['round_name']}. You play the third-place match." if m["loser_next_match_id"]
                                  else f"Knocked out in the {m['round_name']}. Thanks for playing, GG!", f"m{mid}-out")
        col = "p1" if m["next_slot"] == 1 else "p2"
        nxt = await fetch(f"""
            UPDATE tournament_matches SET {col}_id=$2, {col}_seed=$3, updated_at=NOW() WHERE id=$1 RETURNING p1_id, p2_id
        """, m["next_match_id"], winner, seed)
        if nxt and nxt[0]["p1_id"] and nxt[0]["p2_id"]:
            await _make_ready(m["next_match_id"], t)
    elif m["is_third"]:
        await fetch("UPDATE tournaments SET third_id=$2 WHERE id=$1", t["id"], winner)
        await _notify_entrant(t, winner, f"🥉 Third place in {t['name']}", "Well played! You're on the podium.", f"t{t['id']}-third")
        await _maybe_finish_bracket(t)
    else:
        await fetch("UPDATE tournaments SET winner_id=$2, runner_up_id=$3 WHERE id=$1", t["id"], winner, loser)
        await _set_entrant_status(t, winner, "champion")
        await _notify_entrant(t, winner, f"🏆 You won {t['name']}!", "Champion! You're in the Hall of Fame.", f"t{t['id']}-champ")
        if loser:
            await _notify_entrant(t, loser, f"🥈 Runner-up in {t['name']}", "So close! A great run. GG!", f"t{t['id']}-second")
        await _maybe_finish_bracket(t)


async def tournament_tick():
    """Advance every tournament: open check-in, start on time, read game results."""
    async with _tournament_lock:
        now = datetime.now(timezone.utc)
        for t in [dict(r) for r in await fetch("SELECT * FROM tournaments WHERE status IN ('signup','checkin','live')")]:
            locked = bool(t.get("roster_locked_at"))
            if locked and t["status"] in ("signup", "checkin") and now >= t["starts_at"]:
                await _start_tournament(t)
                continue
            if t["status"] == "signup" and not locked and now >= t["starts_at"] - timedelta(minutes=t["checkin_minutes"]):
                await fetch("UPDATE tournaments SET status='checkin' WHERE id=$1", t["id"])
                t["status"] = "checkin"
            if t["status"] == "checkin" and not t["checkin_notified"]:
                await fetch("UPDATE tournaments SET checkin_notified=TRUE WHERE id=$1", t["id"])
                for r in await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist')", t["id"]):
                    await _tnotify(r["user_id"], "tournament", f"✅ Check-in is open for {t['name']}",
                                   f"Check in before it starts at {t['starts_at']:%H:%M} UTC, or your spot goes to the waiting list.",
                                   t["id"], f"t{t['id']}-checkin")
            if t["status"] == "checkin" and now >= t["starts_at"]:
                await _start_tournament(t)
                continue
            if t["status"] != "live":
                continue
            if t.get("format") == "random3v3":
                await _tick_random(t)
                continue
            if t.get("format") == "ffa":
                await fetch("""UPDATE tournament_ffa_matches SET status='ready' WHERE tournament_id=$1 AND status='starting'
                               AND updated_at < NOW() - INTERVAL '2 minutes'""", t["id"])
                await _round_gate(t, await _schedule_info(t), lambda n, t=t: _ffa_round(t, n))      # timed rounds, admin reminders
                continue
            # Games played in Discord: read their results
            games = await fetch("""
                SELECT g.id, g.tmatch_id, m.result, m.team1_ids, m.team2_ids
                FROM tournament_games g JOIN aoe_matches m ON m.id = g.aoe_match_id
                JOIN tournament_matches tm ON tm.id = g.tmatch_id
                WHERE tm.tournament_id=$1 AND g.status='playing' AND m.result <> 'pending'
            """, t["id"])
            for g in games:
                tm = (await fetch("SELECT * FROM tournament_matches WHERE id=$1", g["tmatch_id"]))[0]
                if g["result"] in ("team1", "team2"):
                    side = {str(x) for x in ((g["team1_ids"] if g["result"] == "team1" else g["team2_ids"]) or [])}
                    m1, m2 = set(await entrant_members(tm["p1_id"])), set(await entrant_members(tm["p2_id"]))
                    if not side & (m1 | m2):
                        continue
                    winner = tm["p1_id"] if len(side & m1) >= len(side & m2) else tm["p2_id"]
                    await fetch("UPDATE tournament_games SET status='done', winner_id=$2 WHERE id=$1", g["id"], winner)
                    col = "p1_score" if winner == tm["p1_id"] else "p2_score"
                    upd = (await fetch(f"""
                        UPDATE tournament_matches SET {col}={col}+1, updated_at=NOW() WHERE id=$1 RETURNING p1_score, p2_score, best_of
                    """, tm["id"]))[0]
                    need = upd["best_of"] // 2 + 1
                    if max(upd["p1_score"], upd["p2_score"]) >= need:
                        await _finish_match(tm["id"], winner, t)
                    else:   # next game: both are still ready, so the bot starts it straight away
                        await fetch("UPDATE tournament_matches SET status='ready', updated_at=NOW() WHERE id=$1 AND status='playing'", tm["id"])
                else:       # cancelled in Discord: the game doesn't count; both press Ready again
                    await fetch("UPDATE tournament_games SET status='cancelled' WHERE id=$1", g["id"])
                    await fetch("""
                        UPDATE tournament_matches SET status='ready', p1_ready_at=NULL, p2_ready_at=NULL, ready_ids='{}', updated_at=NOW()
                        WHERE id=$1 AND status='playing'
                    """, tm["id"])
            # A start the bot claimed but never finished (e.g. it restarted): try again
            await fetch("""
                UPDATE tournament_matches SET status='ready' WHERE tournament_id=$1 AND status='starting'
                  AND updated_at < NOW() - INTERVAL '2 minutes'
                  AND NOT EXISTS (SELECT 1 FROM tournament_games g WHERE g.tmatch_id=tournament_matches.id AND g.status='playing')
            """, t["id"])
            await _bracket_housekeeping(t)


async def _team_swap(t: dict, team_id: int, out_u: str, in_u: str) -> str:
    """Put another player in a team's roster in place of one of its members (e.g. someone can't make it)."""
    tid = t["id"]
    team = await fetch("SELECT * FROM tournament_teams WHERE id=$1 AND tournament_id=$2", team_id, tid)
    if not team or team[0]["status"] in ("withdrawn", "no_show"):
        raise HTTPException(status_code=400, detail="Pick a team that's still in the tournament.")
    if not out_u or not in_u or out_u == in_u:
        raise HTTPException(status_code=400, detail="Pick the member to replace and who replaces them.")
    members = {r["user_id"]: r["status"] for r in await fetch("SELECT user_id, status FROM tournament_team_members WHERE team_id=$1", team_id)}
    if members.get(out_u) != "accepted":
        raise HTTPException(status_code=400, detail="That player isn't in this team.")
    if members.get(in_u) == "accepted":
        raise HTTPException(status_code=400, detail="That player is already in this team.")
    if await _team_busy(tid, in_u):
        raise HTTPException(status_code=400, detail="That player is already in another team in this tournament.")
    if not await fetchval("SELECT COUNT(*) FROM discord_member_profiles WHERE user_id=$1 AND is_present AND NOT is_bot", in_u, default=0):
        raise HTTPException(status_code=400, detail="The replacement has to be a member of the Discord server.")
    if await fetchval("""SELECT COUNT(*) FROM tournament_matches WHERE tournament_id=$1 AND status IN ('starting','playing')
                         AND $2 IN (p1_id, p2_id)""", tid, f"T{team_id}", default=0):
        raise HTTPException(status_code=400, detail="This team is playing a game right now. Wait for it to finish.")
    await fetch("UPDATE tournament_team_members SET status='removed' WHERE team_id=$1 AND user_id=$2", team_id, out_u)
    await fetch("""INSERT INTO tournament_team_members (team_id, tournament_id, user_id, status, responded_at) VALUES ($1,$2,$3,'accepted',NOW())
                   ON CONFLICT (team_id, user_id) DO UPDATE SET status='accepted', responded_at=NOW()""", team_id, tid, in_u)
    if team[0]["captain_id"] == out_u:
        await fetch("UPDATE tournament_teams SET captain_id=$2 WHERE id=$1", team_id, in_u)
    await fetch("""UPDATE tournament_matches SET ready_ids=array_remove(ready_ids, $2),
                   p1_ready_at=CASE WHEN p1_id=$3 THEN NULL ELSE p1_ready_at END, p2_ready_at=CASE WHEN p2_id=$3 THEN NULL ELSE p2_ready_at END
                   WHERE tournament_id=$1 AND status='ready' AND $3 IN (p1_id, p2_id)""", tid, out_u, f"T{team_id}")
    names = await people([out_u, in_u])
    stamp = int(time.time())
    await _tnotify(in_u, "tournament", f"✅ You joined {team[0]['name']}", f"An admin put you in the team for {t['name']}.", tid, f"t{tid}-swin-{stamp}")
    await _tnotify(out_u, "tournament", f"You were replaced in {team[0]['name']}", f"An admin replaced you in {t['name']}.", tid, f"t{tid}-swout-{stamp}")
    for mate in (u for u, st in members.items() if st == "accepted" and u != out_u):
        await _tnotify(mate, "tournament", f"{names[in_u]['username']} joins your team",
                       f"{names[in_u]['username']} replaces {names[out_u]['username']} in {t['name']}.", tid, f"t{tid}-swmate-{mate}-{stamp}")
    return f"{names[in_u]['username']} replaces {names[out_u]['username']} in {team[0]['name']}."


async def _bracket_housekeeping(t: dict):
    """1v1 Cup / Team Cup: open matches whose round has come, and forfeit no-shows."""
    tid = t["id"]
    if manual_rounds(t):
        await _round_gate(t, await _schedule_info(t), lambda n: _cup_open_round(t, n))
    for r in await fetch("""SELECT id FROM tournament_matches WHERE tournament_id=$1 AND status='pending'
                            AND p1_id IS NOT NULL AND p2_id IS NOT NULL""", tid):
        await _make_ready(r["id"], t)
    mins = int(t.get("noshow_minutes") or 0)
    if mins <= 0:
        return
    for m in await fetch("""SELECT * FROM tournament_matches WHERE tournament_id=$1 AND status='ready'
                            AND ready_by IS NOT NULL AND ready_by < NOW()""", tid):
        if m["p1_ready_at"] and m["p2_ready_at"]:
            continue                                   # both are ready: the bot is about to start the game
        names = await entrant_info([m["p1_id"], m["p2_id"]])
        if not (m["p1_ready_at"] or m["p2_ready_at"]):
            await fetch("UPDATE tournament_matches SET ready_by=NULL WHERE id=$1", m["id"])     # nobody came: an admin decides
            for admin in ADMIN_IDS:
                await _tnotify(admin, "tournament", f"⏰ Nobody showed up: {m['round_name']}",
                               f"{t['name']}: neither side was ready after {mins} minutes. Decide the winner on the tournament page.",
                               tid, f"m{m['id']}-nobody")
            continue
        win = m["p1_id"] if m["p1_ready_at"] else m["p2_id"]
        absent = m["p2_id"] if win == m["p1_id"] else m["p1_id"]
        who = names.get(absent, {}).get("username", "The other side")
        await _finish_match(m["id"], win, t, note=f"No-show: {who} wasn't ready within {mins} minutes")
        await _notify_entrant(t, absent, f"Forfeit in {t['name']}", f"You weren't ready within {mins} minutes of the {m['round_name']} opening.", f"m{m['id']}-noshow")


# ---------------------------------------------------------------------------
# Round start and round times (every format with rounds).
#   round_start 'auto'   : a round opens when the one before it finishes (and, if it has a time, not before that time).
#                          This is how tournaments worked before, and what older tournaments keep.
#   round_start 'manual' : "admin or timer". A round opens only at its scheduled time or when an admin presses
#                          "Start round N now", and never while the round before it is still being played: a late
#                          round waits and opens as soon as that round finishes. Admins get a bell notice when a
#                          round without a time is waiting for them, and when a timed round is running late.
#   Admins can change the round times (and the start, before check-in) after creating the tournament.
# All of this is website-only: the bot simply starts whatever turns 'ready'.
# ---------------------------------------------------------------------------
def manual_rounds(t: dict) -> bool:
    return (t.get("round_start") or "auto") == "manual"


def _round_time(t: dict, r: int):
    """All Random / FFA: when round r opens (None = no time set)."""
    times = t.get("round_times") or []
    return times[r - 1] if 0 < r <= len(times) else None


async def _tell_admins(t: dict, ref: str, title: str, body: str):
    for a in ADMIN_IDS:
        await _tnotify(a, "tournament", title, body, t["id"], f"t{t['id']}-{ref}")


async def _schedule_info(t: dict) -> dict:
    """A tournament's rounds: how many, their names and times, which have opened, and whether the last opened one is
    finished. Used by the ticks, the Start-round button and the schedule editor, so they always agree."""
    tid, fmt = t["id"], t.get("format")
    live = t.get("status") == "live"
    started = t.get("status") in ("live", "finished")
    if fmt in ("random3v3", "ffa"):
        total = int(t.get("rounds") or 1)
        opened = int(t.get("current_round") or 0) if started else 0
        labels = [f"Round {r}" for r in range(1, total + 1)]
        first = (t.get("started_at") if started else None) or t["starts_at"]             # round 1 = the (actual) start
        times = [first] + [_round_time(t, r) for r in range(2, total + 1)]
        if not opened:
            cur_done = False
        elif fmt == "random3v3":
            cur_done = await _round_complete(tid, opened)
        else:
            cur_done = (await fetchval("SELECT status FROM tournament_ffa_matches WHERE tournament_id=$1 AND round=$2",
                                       tid, opened, default=None)) == "done"
    else:
        rows = await fetch("SELECT round, round_name, status, note, is_third FROM tournament_matches WHERE tournament_id=$1 ORDER BY round, slot", tid)
        if rows:
            total = max(r["round"] for r in rows)
            names = {}
            for r in rows:
                if not r["is_third"]:
                    names.setdefault(r["round"], r["round_name"])
            labels = [names.get(r, f"Round {r}") for r in range(1, total + 1)]
            played = [r["round"] for r in rows if r["status"] in ("ready", "starting", "playing")
                      or (r["status"] == "done" and r["note"] != "Bye")]
            opened = max([int(t.get("bracket_round_open") or 0)] + played)
            # a bracket that started with round 1 waiting for its time: "round 0" counts as finished
            cur_done = True if not opened else all(r["status"] == "done" for r in rows if r["round"] == opened)
        else:                                       # before the start: the full bracket for the most entrants
            total = max(1, (int(t["max_players"]) - 1).bit_length())
            labels = [_round_name(r, total, 2 ** total) for r in range(1, total + 1)]
            opened, cur_done = 0, False
        times = [_bracket_opens_at(t, r, total) for r in range(1, total + 1)]
    nxt = opened + 1 if live and opened < total else None
    return {"format": fmt, "total": total, "opened": opened, "cur_done": cur_done, "labels": labels,
            "times": times, "next": nxt}


async def _round_gate(t: dict, info: dict, open_fn) -> bool:
    """Opens the next round if it may open now (see the rules above). Returns True if it did."""
    nxt = info["next"]
    if not nxt or (info["opened"] < 1 and info["format"] in ("random3v3", "ffa")):
        return False
    when = info["times"][nxt - 1]
    now = datetime.now(timezone.utc)
    label = info["labels"][nxt - 1]
    prev = info["labels"][info["opened"] - 1] if info["opened"] >= 1 else "The start"
    if info["cur_done"]:
        if when and now < when:
            return False                            # finished early: wait for the round's time
        if when or not manual_rounds(t):
            await open_fn(nxt)
            return True
        await _tell_admins(t, f"r{nxt}-waiting", f"▶️ {prev} is done: start {label}",
                           f"{t['name']}: press “Start {label} now” on the tournament page when the players are ready.")
        return False
    if manual_rounds(t) and when and now >= when:
        await _tell_admins(t, f"r{nxt}-late", f"⏰ {label} is waiting for {prev}",
                           f"{t['name']}: {label} was due to start, but {prev.lower()} isn't finished. It opens as soon as it is.")
    return False


async def _cup_open_round(t: dict, n: int):
    """1v1 Cup / Team Cup: open round n (its matches whose two sides are known become ready)."""
    await fetch("UPDATE tournaments SET bracket_round_open=GREATEST(bracket_round_open, $2) WHERE id=$1", t["id"], n)
    for r in await fetch("""SELECT id FROM tournament_matches WHERE tournament_id=$1 AND round=$2 AND status='pending'
                            AND p1_id IS NOT NULL AND p2_id IS NOT NULL""", t["id"], n):
        await _make_ready(r["id"], t)


async def _admin_open_round(t: dict) -> str:
    """An admin presses "Start round N now": allowed once the round before it is finished, in either mode."""
    if t["status"] != "live":
        raise HTTPException(status_code=400, detail="Rounds can be started once the tournament is running.")
    info = await _schedule_info(t)
    nxt = info["next"]
    if not nxt:
        raise HTTPException(status_code=400, detail="There's no round left to start.")
    label = info["labels"][nxt - 1]
    if not info["cur_done"]:
        raise HTTPException(status_code=400, detail=f"{info['labels'][info['opened'] - 1]} isn't finished yet, so {label} can't start.")
    now = datetime.now(timezone.utc)
    when = info["times"][nxt - 1]
    fmt = t.get("format")
    if when and when > now and (t.get("round_times") or []):        # started early: the schedule shows when it really opened
        times = list(t["round_times"])
        idx = nxt - 1 if fmt in ("random3v3", "ffa") else nxt - 1 + (len(times) - info["total"])
        if 0 <= idx < len(times):
            times[idx] = now
            await fetch("UPDATE tournaments SET round_times=$2 WHERE id=$1", t["id"], times)
            t = {**t, "round_times": times}
    if fmt == "random3v3":
        await (_open_round(t, nxt) if t.get("roster_locked_at") else _generate_round(t, nxt))
    elif fmt == "ffa":
        await _ffa_round(t, nxt)
    else:
        await _cup_open_round(t, nxt)
    return f"{label} has started. The players have been notified."


def _when_text(d) -> str:
    return f"{d:%a %d %b %H:%M} UTC" if d else "no set time"


async def _participant_ids(t: dict) -> list:
    if is_team_fmt(t):
        rows = await fetch("""SELECT DISTINCT m.user_id FROM tournament_team_members m JOIN tournament_teams tt ON tt.id = m.team_id
                              WHERE m.tournament_id=$1 AND m.status='accepted' AND tt.status IN ('forming','registered','waitlist','playing')""", t["id"])
    else:
        rows = await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist','playing')", t["id"])
    return [r["user_id"] for r in rows]


async def _save_schedule(t: dict, b: dict) -> str:
    """Admin: change how rounds start, the round times (rounds that haven't opened) and the start (before check-in).
    b = {"round_start": "auto"|"manual", "starts_at": iso, "times": [iso or null, ...]}  (times[0] = round 1)."""
    if t["status"] not in ("signup", "checkin", "live"):
        raise HTTPException(status_code=400, detail="This tournament is over, so its schedule can't change.")
    mode = b.get("round_start") or t.get("round_start") or "auto"
    if mode not in ("auto", "manual"):
        raise HTTPException(status_code=400, detail="Choose how rounds start.")
    info = await _schedule_info(t)
    total, labels, old = info["total"], info["labels"], info["times"]
    first_is_start = t.get("format") in ("random3v3", "ffa")
    now = datetime.now(timezone.utc)

    def parse(v, what):
        if v in (None, ""):
            return None
        try:
            return _aware(datetime.fromisoformat(str(v).replace("Z", "+00:00")))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{what}: that isn't a valid date and time.")

    same = lambda a, c: (a is None and c is None) or (a is not None and c is not None and abs((a - c).total_seconds()) < 60)
    start = t["starts_at"]
    asked = parse(b.get("starts_at"), "Start") if b.get("starts_at") else None
    if asked and not same(asked, start):
        if t["status"] != "signup":
            raise HTTPException(status_code=400, detail="The start time can only be changed before check-in opens.")
        if asked < now + timedelta(minutes=5):
            raise HTTPException(status_code=400, detail="The start time must be at least 5 minutes from now.")
        start = asked
    began = t.get("started_at") if t["status"] == "live" else None     # started (perhaps early): round 1 opened then
    sent = list(b.get("times") or [])
    new, changed = [], []
    for r in range(1, total + 1):
        if first_is_start and r == 1:
            new.append(began or start)
            continue
        if r <= info["opened"] or r - 1 >= len(sent):          # opened rounds keep their time; rounds not sent are unchanged
            new.append(old[r - 1])
            continue
        v = parse(sent[r - 1], labels[r - 1])
        if not same(v, old[r - 1]):
            if v is not None and v < now + timedelta(minutes=1):
                raise HTTPException(status_code=400, detail=f"{labels[r - 1]}: pick a time in the future.")
            changed.append((labels[r - 1], v))
        new.append(v)
    seq = [(r, x) for r, x in enumerate(new, 1) if x]
    for (a, x), (c, y) in zip(seq, seq[1:]):
        if y <= x:
            raise HTTPException(status_code=400, detail=f"{labels[c - 1]} has to start after {labels[a - 1]}.")
    if not first_is_start and seq and seq[0][1] < (began or start) and seq[0][0] > info["opened"]:
        raise HTTPException(status_code=400, detail=f"{labels[seq[0][0] - 1]} can't start before the tournament does.")
    keep = new if any(x for x in (new[1:] if first_is_start else new)) else []
    await fetch("UPDATE tournaments SET round_times=$2::timestamptz[], starts_at=$3, round_start=$4 WHERE id=$1",
                t["id"], keep, start, mode)
    if not same(start, t["starts_at"]):
        changed.insert(0, ("Start", start))
    if changed:
        body = " · ".join(f"{lbl}: {_when_text(v)}" for lbl, v in changed)
        ref = f"t{t['id']}-sched-{int(time.time())}"
        for uid in await _participant_ids(t):
            await _tnotify(uid, "tournament", f"🕒 Schedule changed: {t['name']}", body, t["id"], ref)
    out = "Schedule saved."
    if mode != (t.get("round_start") or "auto"):
        out += " Rounds now start " + ("only at their time or when an admin starts them." if mode == "manual"
                                       else "automatically when the round before finishes.")
    if changed:
        out += " Players were notified of the new times."
    return out


async def _schedule_public(t: dict) -> Optional[dict]:
    """For the tournament page: every round with its time, what has opened, and the next round."""
    if t["status"] == "cancelled":
        return None
    info = await _schedule_info(t)
    nxt = info["next"]
    manual = manual_rounds(t)
    out = {"round_start": t.get("round_start") or "auto", "first_is_start": t.get("format") in ("random3v3", "ffa"),
           "start_editable": t["status"] == "signup", "opened": info["opened"],
           "rounds": [{"round": i + 1, "label": info["labels"][i], "time": info["times"][i], "opened": i + 1 <= info["opened"]}
                      for i in range(info["total"])], "next": None}
    if nxt:
        when = info["times"][nxt - 1]
        out["next"] = {"round": nxt, "label": info["labels"][nxt - 1], "time": when, "prev_done": info["cur_done"],
                       "prev_label": info["labels"][info["opened"] - 1] if info["opened"] >= 1 else None,
                       "waiting_admin": bool(manual and info["cur_done"] and not when)}
    return out


async def _tournament_loop():
    while True:
        await asyncio.sleep(10)
        try:
            await tournament_tick()
        except Exception:
            log.exception("Tournament job failed")


# ---------------------------------------------------------------------------
# Random Team 3v3: individual players, new random teammates every round,
# individual points. Teams are random but balanced by rating, avoid repeating
# teammates (and, less strongly, opponents), and sit-outs (byes) rotate fairly.
# Standings are always calculated from the saved results, so a corrected result
# updates everything automatically.
# ---------------------------------------------------------------------------
DEFAULT_MAPS = ["African Waters", "Archipelago", "Dry Arabia", "Forts", "Gorge",
                "Hedgemaze", "Land Mega Random", "Rocky River", "Sunkenlands", "West Lake"]
FFA_CIVS = [c for c in CIV_NAMES if c != "Random"]
TEAM_BALANCE_TOLERANCE = 60


def _rt_cost(teams, mates, opps, rating):
    import itertools as _it
    c = 0.0
    for i in range(0, len(teams), 2):
        a, b = teams[i], teams[i + 1]
        for t in (a, b):
            for x, y in _it.combinations(t, 2):
                c += 10 * mates.get(frozenset((x, y)), 0) ** 2
        for x in a:
            for y in b:
                c += opps.get(frozenset((x, y)), 0)
        gap = abs(sum(rating[p] for p in a) - sum(rating[p] for p in b)) / len(a)
        c += max(0, gap - TEAM_BALANCE_TOLERANCE) / 10
    return c


def make_random_teams(players, mates, opps, rating, rng, iterations=4000, size=3):
    """Shuffle, then try random swaps that lower the cost (several restarts).
    Returns a list of teams of `size`; consecutive pairs play each other."""
    best, best_cost = None, float("inf")
    for _ in range(6):
        pl = list(players)
        rng.shuffle(pl)
        teams = [pl[i:i + size] for i in range(0, len(pl), size)]
        c = _rt_cost(teams, mates, opps, rating)
        if len(teams) > 1:
            for _ in range(iterations // 6):
                i, j = rng.sample(range(len(teams)), 2)
                a, b = rng.randrange(size), rng.randrange(size)
                teams[i][a], teams[j][b] = teams[j][b], teams[i][a]
                nc = _rt_cost(teams, mates, opps, rating)
                if nc <= c:
                    c = nc
                else:
                    teams[i][a], teams[j][b] = teams[j][b], teams[i][a]
        if c < best_cost:
            best, best_cost = [t[:] for t in teams], c
    return best


def pick_byes(players, bye_counts, last_round_byes, n, rng):
    """Fewest sit-outs first; not twice in a row if avoidable; ties at random."""
    return set(sorted(players, key=lambda p: (bye_counts.get(p, 0), p in last_round_byes, rng.random()))[:n])


def rt_size(t: dict) -> int:
    """Players per team in an All Random tournament (2, 3 or 4)."""
    n = int(t.get("team_size") or 0)
    return n if n in (2, 3, 4) else 3


async def _log_admin(tid, admin_id, action, detail):
    await fetch("INSERT INTO tournament_admin_log (tournament_id, admin_id, action, detail) VALUES ($1,$2,$3,$4)",
                tid, admin_id, action, json.dumps(detail, default=str))


async def _generate_round(t: dict, r: int, pregen: bool = False) -> str:
    """Make round r's teams. pregen = created ahead of time (status 'scheduled', nobody is told yet)."""
    import random as _random
    rng = _random.Random()
    tid = t["id"]
    rows = await fetch("SELECT user_id, rating FROM tournament_players WHERE tournament_id=$1 AND status='playing'", tid)
    rating = {x["user_id"]: int(x["rating"] or 0) for x in rows}
    active = list(rating)
    size = rt_size(t)
    if len(active) < 2 * size:
        if pregen:
            raise HTTPException(status_code=400, detail="Not enough players for another round.")
        await _finish_random(t, note="Not enough players left for another round.")
        return "Not enough players left, so the tournament was finished."
    mates, opps = {}, {}
    for m in await fetch("SELECT team1, team2 FROM tournament_team_matches WHERE tournament_id=$1 AND status <> 'void'", tid):
        for team in (m["team1"], m["team2"]):
            for i in range(len(team)):
                for j in range(i + 1, len(team)):
                    k = frozenset((team[i], team[j])); mates[k] = mates.get(k, 0) + 1
        for x in m["team1"]:
            for y in m["team2"]:
                k = frozenset((x, y)); opps[k] = opps.get(k, 0) + 1
    bye_rows = await fetch("SELECT round, user_id FROM tournament_round_byes WHERE tournament_id=$1 AND substituted_into IS NULL", tid)
    bye_counts, last = {}, set()
    for b in bye_rows:
        bye_counts[b["user_id"]] = bye_counts.get(b["user_id"], 0) + 1
        if b["round"] == r - 1:
            last.add(b["user_id"])
    byes = pick_byes(active, bye_counts, last, len(active) % (2 * size), rng)
    teams = make_random_teams([u for u in active if u not in byes], mates, opps, rating, rng, size=size)
    maps = list(t.get("round_maps") or [])
    chosen = maps[r - 1] if len(maps) >= r and maps[r - 1] and maps[r - 1] != "random" else None
    map_name = chosen or rng.choice(list(t.get("map_pool") or []) or DEFAULT_MAPS)
    for n, i in enumerate(range(0, len(teams), 2), 1):
        a = sorted(teams[i], key=lambda u: -rating[u])          # highest rating first = captain
        b = sorted(teams[i + 1], key=lambda u: -rating[u])
        await fetch("""
            INSERT INTO tournament_team_matches (tournament_id, round, match_no, team1, team2, team1_avg, team2_avg, map, status)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
        """, tid, r, n, a, b, round(sum(rating[u] for u in a) / size), round(sum(rating[u] for u in b) / size), map_name,
            "scheduled" if pregen else "ready")
    for uid in byes:
        await fetch("INSERT INTO tournament_round_byes (tournament_id, round, user_id) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING", tid, r, uid)
    if not pregen:
        await _notify_round(t, r)
        await fetch("UPDATE tournaments SET current_round=$2 WHERE id=$1", tid, r)
    return f"Round {r}: {len(teams) // 2} matches, {len(byes)} sitting out."


async def random_standings(t: dict) -> list:
    tid, pw, pb = t["id"], float(t["points_win"]), float(t["points_bye"])
    players = await fetch("""
        SELECT user_id, rating, status FROM tournament_players WHERE tournament_id=$1
          AND status IN ('playing','removed','champion','eliminated')
    """, tid)
    st = {p["user_id"]: {"user_id": p["user_id"], "rating": int(p["rating"] or 0), "status": p["status"], "played": 0,
                         "wins": 0, "losses": 0, "byes": 0, "form": {}} for p in players}
    done = await fetch("SELECT round, team1, team2, winner_team FROM tournament_team_matches WHERE tournament_id=$1 AND status='done'", tid)
    for m in done:
        win, lose = (m["team1"], m["team2"]) if m["winner_team"] == 1 else (m["team2"], m["team1"])
        for uid in win:
            if uid in st:
                st[uid]["played"] += 1; st[uid]["wins"] += 1; st[uid]["form"][m["round"]] = "w"
        for uid in lose:
            if uid in st:
                st[uid]["played"] += 1; st[uid]["losses"] += 1; st[uid]["form"][m["round"]] = "l"
    opened = int(t.get("current_round") or 0)       # a sit-out only counts once its round has opened
    for b in await fetch("SELECT round, user_id FROM tournament_round_byes WHERE tournament_id=$1 AND substituted_into IS NULL AND round <= $2", tid, opened):
        if b["user_id"] in st:
            st[b["user_id"]]["byes"] += 1; st[b["user_id"]]["form"][b["round"]] = "b"
    for s in st.values():
        s["points"] = s["wins"] * pw + s["byes"] * pb
    for s in st.values():
        s["opp_points"] = 0.0
    for m in done:
        for side, other in ((m["team1"], m["team2"]), (m["team2"], m["team1"])):
            opp = sum(st[u]["points"] for u in other if u in st)
            for uid in side:
                if uid in st:
                    st[uid]["opp_points"] += opp
    rows = sorted(st.values(), key=lambda s: (-s["points"], -s["opp_points"], s["byes"], -s["rating"]))
    rounds = int(t.get("current_round") or 0)
    for i, s in enumerate(rows, 1):
        s["rank"] = i
        s["win_rate"] = round(100 * s["wins"] / s["played"]) if s["played"] else None
        s["form"] = [s["form"].get(r, "-") for r in range(1, rounds + 1)]
    return rows


async def _finish_random(t: dict, note: str = None):
    rows = await random_standings(t)
    top = [r["user_id"] for r in rows[:3]]
    await fetch("""
        UPDATE tournaments SET status='finished', finished_at=NOW(), winner_id=$2, runner_up_id=$3, third_id=$4 WHERE id=$1
    """, t["id"], top[0] if top else None, top[1] if len(top) > 1 else None, top[2] if len(top) > 2 else None)
    if top:
        await fetch("UPDATE tournament_players SET status='champion' WHERE tournament_id=$1 AND user_id=$2", t["id"], top[0])
    medals = ["🏆 You won", "🥈 Runner-up in", "🥉 Third place in"]
    for r in rows:
        if r["rank"] <= 3:
            await _tnotify(r["user_id"], "tournament", f"{medals[r['rank'] - 1]} {t['name']}!",
                           f"{r['points']:g} points from {r['wins']} wins. GG!", t["id"], f"t{t['id']}-place")
        else:
            await _tnotify(r["user_id"], "tournament", f"{t['name']} is over: you finished #{r['rank']}",
                           f"{r['points']:g} points from {r['wins']} wins. Thanks for playing!", t["id"], f"t{t['id']}-place")


# ---------------------------------------------------------------------------
# All Random with a locked roster. An admin locks the players, the teams for
# EVERY round are created and shown at once, each round opens at its scheduled
# time (or when the one before it finishes, if no times were set), and the
# admin can replace a player for all their remaining rounds or put in a
# stand-in for a single round.
# ---------------------------------------------------------------------------
def _round_due(t: dict, r: int) -> bool:
    """Has round r's scheduled time come? (Rounds without a time are always due.)"""
    times = t.get("round_times") or []
    if r - 1 >= len(times) or times[r - 1] is None:
        return True
    return datetime.now(timezone.utc) >= times[r - 1]


async def _round_complete(tid: int, r: int) -> bool:
    left = await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2 AND status NOT IN ('done','void')",
                          tid, r, default=1)
    total = await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2", tid, r, default=0)
    return bool(total) and not left


async def _notify_round(t: dict, r: int):
    """Tell everyone in round r their teammate, opponents and map (when the round opens)."""
    tid = t["id"]
    ms = [dict(x) for x in await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2 ORDER BY match_no", tid, r)]
    byes = [x["user_id"] for x in await fetch(
        "SELECT user_id FROM tournament_round_byes WHERE tournament_id=$1 AND round=$2 AND substituted_into IS NULL", tid, r)]
    names = await people(list({u for m in ms for u in m["team1"] + m["team2"]} | set(byes)))
    for m in ms:
        for side, other in ((m["team1"], m["team2"]), (m["team2"], m["team1"])):
            for uid in side:
                mates_txt = " and ".join(names[u]["username"] for u in side if u != uid)
                await _tnotify(uid, "tournament", f"🎲 Round {r}: you're with {mates_txt}",
                               f"vs {', '.join(names[u]['username'] for u in other)} · Map: {m['map']}. Press I'm ready when you're in voice.",
                               tid, f"r{r}-team")
    for uid in byes:
        await _tnotify(uid, "tournament", f"🪑 You sit out round {r}",
                       f"You get {float(t['points_bye']):g} points and may be called in as a substitute.", tid, f"r{r}-bye")


async def _open_round(t: dict, r: int):
    """Round r goes live: its matches become 'ready' (the bot DMs the players) and everyone is told."""
    tid = t["id"]
    await fetch("""UPDATE tournament_team_matches SET status='ready', announced=FALSE, ready_ids='{}', updated_at=NOW()
                   WHERE tournament_id=$1 AND round=$2 AND status='scheduled'""", tid, r)
    await fetch("UPDATE tournaments SET current_round=GREATEST(current_round, $2) WHERE id=$1", tid, r)
    await _notify_round(t, r)


async def _advance_locked(t: dict) -> str:
    """Open every round that is due, and finish the tournament after the last one."""
    tid, rounds = t["id"], int(t["rounds"])
    cur = int(await fetchval("SELECT current_round FROM tournaments WHERE id=$1", tid, default=0) or 0)
    scheduled = bool(t.get("round_times"))
    opened = []
    while cur < rounds:
        nxt = cur + 1
        if nxt > 1 and manual_rounds(t):
            # 'admin or timer': the gate opens it (or tells the admins it's waiting), one round at a time
            info = await _schedule_info({**t, "status": "live", "current_round": cur})
            if await _round_gate(t, info, lambda n: _open_round(t, n)):
                cur = nxt
                opened.append(nxt)
            break
        when = _round_time(t, nxt) if scheduled else None
        due = nxt == 1 or (datetime.now(timezone.utc) >= when if when else await _round_complete(tid, cur))
        if not due:
            break
        await _open_round(t, nxt)
        cur = nxt
        opened.append(nxt)
    if cur >= rounds:
        unfinished = await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND status NOT IN ('done','void')",
                                    tid, default=1)
        if not unfinished:
            await _finish_random({**t, "current_round": cur})
            return "The tournament is finished."
    return f"Round {', '.join(map(str, opened))} is open." if opened else ""


async def _notify_schedule(t: dict, title: str):
    """One notification per player with their whole schedule: teammate, opponents, map and when."""
    tid = t["id"]
    ms = [dict(x) for x in await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 ORDER BY round, match_no", tid)]
    byes = [dict(x) for x in await fetch("SELECT round, user_id FROM tournament_round_byes WHERE tournament_id=$1 AND substituted_into IS NULL", tid)]
    uids = {u for m in ms for u in m["team1"] + m["team2"]} | {b["user_id"] for b in byes}
    names = await people(list(uids))
    times = t.get("round_times") or []
    when = lambda r: f" {times[r - 1]:%a %d %b %H:%M} UTC" if r - 1 < len(times) and times[r - 1] else ""
    stamp = int(time.time())
    for uid in uids:
        lines = []
        for r in range(1, int(t["rounds"]) + 1):
            m = next((x for x in ms if x["round"] == r and uid in x["team1"] + x["team2"]), None)
            if m:
                mine, other = (m["team1"], m["team2"]) if uid in m["team1"] else (m["team2"], m["team1"])
                lines.append(f"R{r}{when(r)}: with {' & '.join(names[u]['username'] for u in mine if u != uid)} vs "
                             f"{' & '.join(names[u]['username'] for u in other)} ({m['map']})")
            elif any(b["round"] == r and b["user_id"] == uid for b in byes):
                lines.append(f"R{r}{when(r)}: sitting out")
        await _tnotify(uid, "tournament", f"{title}: {t['name']}", " · ".join(lines)[:900], tid, f"t{tid}-sched-{stamp}")


async def _lock_roster(t: dict, reshuffle: bool = False) -> str:
    """Lock the players and create the teams for every round (or, with reshuffle, make them again)."""
    tid, size = t["id"], rt_size(t)
    if not reshuffle:
        rows = await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status='registered' ORDER BY signed_up_at", tid)
        players = [r["user_id"] for r in rows][: t["max_players"]]
        if len(players) < 2 * size:
            raise HTTPException(status_code=400, detail=f"Locking needs at least {2 * size} players; {len(players)} have signed up so far.")
        ratings = {uid: await _player_rating(uid, "team") for uid in players}
        order = {uid: i for i, uid in enumerate(players)}
        for i, uid in enumerate(sorted(players, key=lambda u: (-ratings[u], order[u])), 1):
            await fetch("""UPDATE tournament_players SET status='playing', seed=$3, rating=$4, checked_in_at=COALESCE(checked_in_at, NOW())
                           WHERE tournament_id=$1 AND user_id=$2""", tid, uid, i, ratings[uid])
        await fetch("UPDATE tournaments SET roster_locked_at=NOW(), status='signup', checkin_notified=TRUE WHERE id=$1", tid)
        t = {**t, "roster_locked_at": datetime.now(timezone.utc), "status": "signup"}
    else:
        for table in ("tournament_team_matches", "tournament_round_byes", "tournament_standins"):
            await fetch(f"DELETE FROM {table} WHERE tournament_id=$1", tid)
    try:
        for r in range(1, int(t["rounds"]) + 1):
            await _generate_round(t, r, pregen=True)
    except Exception:
        if not reshuffle:                    # nothing is half-locked
            await _unlock_roster(t)
        raise
    await _notify_schedule(t, "🔀 Teams were reshuffled" if reshuffle else "🔒 Teams are set")
    n_matches = await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=1", tid, default=0)
    return (f"Teams reshuffled for all {t['rounds']} rounds." if reshuffle else
            f"Roster locked with {len(players)} players. Teams for all {t['rounds']} rounds are created ({n_matches} matches per round).")


async def _unlock_roster(t: dict) -> str:
    tid = t["id"]
    for table in ("tournament_team_matches", "tournament_round_byes", "tournament_standins"):
        await fetch(f"DELETE FROM {table} WHERE tournament_id=$1", tid)
    await fetch("UPDATE tournament_players SET status='registered' WHERE tournament_id=$1 AND status='playing'", tid)
    await fetch("UPDATE tournaments SET roster_locked_at=NULL, current_round=0 WHERE id=$1", tid)
    return "Roster unlocked. The teams were removed and sign-ups work as before."


async def _ordered_teams(tid: int, team1: list, team2: list):
    """Highest-rated player first (the captain) in each team, plus the teams' average ratings."""
    users = list(team1) + list(team2)
    rows = await fetch("SELECT user_id, rating FROM tournament_players WHERE tournament_id=$1 AND user_id = ANY($2::text[])", tid, users)
    rate = {r["user_id"]: int(r["rating"]) for r in rows if r["rating"]}
    for u in users:
        if u not in rate:
            rate[u] = await _player_rating(u, "team")
    t1, t2 = sorted(team1, key=lambda u: -rate[u]), sorted(team2, key=lambda u: -rate[u])
    return t1, t2, round(sum(rate[u] for u in t1) / len(t1)), round(sum(rate[u] for u in t2) / len(t2))


async def _tell_affected(t: dict, ids: set, skip: set, title: str, body: str):
    for uid in ids - skip:
        await _tnotify(uid, "tournament", title, body, t["id"], f"t{t['id']}-chg-{uid}-{int(time.time())}")


async def _replace_player(t: dict, out_u: str, in_u: str) -> str:
    """A candidate takes a player's place in every round that hasn't been played yet."""
    tid = t["id"]
    outp = await fetch("SELECT * FROM tournament_players WHERE tournament_id=$1 AND user_id=$2", tid, out_u)
    inp = await fetch("SELECT * FROM tournament_players WHERE tournament_id=$1 AND user_id=$2", tid, in_u)
    if not outp or outp[0]["status"] != "playing":
        raise HTTPException(status_code=400, detail="Pick a player who is in the roster.")
    if not inp or inp[0]["status"] != "waitlist":
        raise HTTPException(status_code=400, detail="The replacement has to be a candidate from the waiting list.")
    busy = await fetchval("""SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND status IN ('starting','playing')
                             AND $2 = ANY(team1 || team2)""", tid, out_u, default=0)
    if busy:
        raise HTTPException(status_code=400, detail="That player is in a match being played right now. Wait for it to finish.")
    rating = await _player_rating(in_u, "team")
    await fetch("UPDATE tournament_players SET status='removed' WHERE tournament_id=$1 AND user_id=$2", tid, out_u)
    await fetch("""UPDATE tournament_players SET status='playing', seed=$3, rating=$4, checked_in_at=COALESCE(checked_in_at, NOW())
                   WHERE tournament_id=$1 AND user_id=$2""", tid, in_u, outp[0]["seed"], rating)
    affected, rounds_changed = set(), []
    for m in await fetch("""SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND status IN ('scheduled','ready')
                            AND $2 = ANY(team1 || team2)""", tid, out_u):
        t1, t2, a1, a2 = await _ordered_teams(tid, [in_u if u == out_u else u for u in m["team1"]], [in_u if u == out_u else u for u in m["team2"]])
        await fetch("""UPDATE tournament_team_matches SET team1=$2, team2=$3, team1_avg=$4, team2_avg=$5,
                       ready_ids=array_remove(ready_ids, $6), announced=CASE WHEN status='ready' THEN FALSE ELSE announced END,
                       updated_at=NOW() WHERE id=$1""", m["id"], t1, t2, a1, a2, out_u)
        affected |= set(t1) | set(t2)
        rounds_changed.append(m["round"])
    await fetch("""UPDATE tournament_round_byes SET user_id=$3 WHERE tournament_id=$1 AND user_id=$2 AND round IN (
                       SELECT DISTINCT round FROM tournament_team_matches WHERE tournament_id=$1 AND status IN ('scheduled','ready'))""",
                tid, out_u, in_u)
    names = await people([out_u, in_u])
    stamp = int(time.time())
    await _tnotify(in_u, "tournament", f"✅ You're in {t['name']}", "An admin placed you in the roster. Open the tournament page to see your teams and rounds.", tid, f"t{tid}-in-{stamp}")
    await _tnotify(out_u, "tournament", f"You were replaced in {t['name']}", "An admin gave your place to another player.", tid, f"t{tid}-out-{stamp}")
    await _tell_affected(t, affected, {in_u, out_u}, f"🔁 A player changed in {t['name']}",
                         f"{names[in_u]['username']} replaces {names[out_u]['username']} in round {', '.join(map(str, sorted(set(rounds_changed))))}. Check your schedule.")
    return f"{names[in_u]['username']} replaces {names[out_u]['username']} in {len(rounds_changed)} remaining match{'es' if len(rounds_changed) != 1 else ''}."


async def _standin(t: dict, rnd: int, out_u: str, in_u: str) -> str:
    """Someone plays in an absent player's slot for ONE round. The absent player scores nothing for it."""
    tid = t["id"]
    if not out_u or not in_u or out_u == in_u:
        raise HTTPException(status_code=400, detail="Pick the absent player and who stands in.")
    rows = await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2 AND $3 = ANY(team1 || team2)", tid, rnd, out_u)
    if not rows:
        raise HTTPException(status_code=400, detail="That player has no match in this round.")
    m = dict(rows[0])
    if m["status"] not in ("scheduled", "ready"):
        raise HTTPException(status_code=400, detail="A stand-in can only be set before the match starts.")
    if await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2 AND $3 = ANY(team1 || team2)", tid, rnd, in_u, default=0):
        raise HTTPException(status_code=400, detail="That player already plays in this round.")
    if not await fetchval("SELECT COUNT(*) FROM discord_member_profiles WHERE user_id=$1 AND is_present AND NOT is_bot", in_u, default=0):
        raise HTTPException(status_code=400, detail="The stand-in has to be a member of the Discord server.")
    t1, t2, a1, a2 = await _ordered_teams(tid, [in_u if u == out_u else u for u in m["team1"]], [in_u if u == out_u else u for u in m["team2"]])
    names = await people([out_u, in_u])
    await fetch("""UPDATE tournament_team_matches SET team1=$2, team2=$3, team1_avg=$4, team2_avg=$5, ready_ids=array_remove(ready_ids, $6),
                   announced=CASE WHEN status='ready' THEN FALSE ELSE announced END, note=$7, updated_at=NOW() WHERE id=$1""",
                m["id"], t1, t2, a1, a2, out_u, f"Stand-in: {names[in_u]['username']} for {names[out_u]['username']}")
    await fetch("""UPDATE tournament_round_byes SET substituted_into=$4 WHERE tournament_id=$1 AND round=$2 AND user_id=$3
                   AND substituted_into IS NULL""", tid, rnd, in_u, m["id"])
    await fetch("INSERT INTO tournament_standins (tournament_id, round, match_id, absent_user, standin_user) VALUES ($1,$2,$3,$4,$5)",
                tid, rnd, m["id"], out_u, in_u)
    stamp = int(time.time())
    await _tnotify(in_u, "tournament", f"🔁 You're standing in for round {rnd}", f"You play in {names[out_u]['username']}'s place in {t['name']}.", tid, f"t{tid}-si-{stamp}")
    await _tnotify(out_u, "tournament", f"A stand-in plays for you in round {rnd}", f"{names[in_u]['username']} takes your slot in {t['name']}. You score nothing for this round.", tid, f"t{tid}-so-{stamp}")
    await _tell_affected(t, set(t1) | set(t2), {in_u, out_u}, f"🔁 Stand-in in round {rnd}",
                         f"{names[in_u]['username']} replaces {names[out_u]['username']} in {t['name']}. Check your schedule.")
    return f"{names[in_u]['username']} stands in for {names[out_u]['username']} in round {rnd}."


async def _swap_players(t: dict, rnd: int, a_u: str, b_u: str) -> str:
    """Two players trade places in ONE round: across two matches, across the two teams of one match, or a player
    in a match with a player sitting that round out (who takes the slot, while the other gets the sit-out)."""
    tid = t["id"]
    if t["status"] not in ("signup", "checkin", "live"):
        raise HTTPException(status_code=400, detail="This tournament is over.")
    if not a_u or not b_u or a_u == b_u:
        raise HTTPException(status_code=400, detail="Pick two different players.")
    ms = {m["id"]: dict(m) for m in await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2", tid, rnd)}
    if not ms:
        raise HTTPException(status_code=400, detail="That round hasn't been made yet.")
    find = lambda u: next((m for m in ms.values() if u in m["team1"] + m["team2"]), None)
    ma, mb = find(a_u), find(b_u)
    byes = {r["user_id"] for r in await fetch("SELECT user_id FROM tournament_round_byes WHERE tournament_id=$1 AND round=$2 AND substituted_into IS NULL", tid, rnd)}
    if (ma is None and a_u not in byes) or (mb is None and b_u not in byes):
        raise HTTPException(status_code=400, detail="Both players have to be playing or sitting out in this round.")
    if ma is None and mb is None:
        raise HTTPException(status_code=400, detail="Both of them are sitting this round out.")
    for m in (ma, mb):
        if m and m["status"] not in ("scheduled", "ready"):
            raise HTTPException(status_code=400, detail="A match that has started or finished can't be changed.")
    repl = lambda lst, old, new: [new if u == old else u for u in lst]
    changed = {}
    if ma and mb:
        if ma["id"] == mb["id"]:
            if (a_u in ma["team1"]) == (b_u in ma["team1"]):
                raise HTTPException(status_code=400, detail="They're already on the same team.")
            sw = lambda lst: [b_u if u == a_u else a_u if u == b_u else u for u in lst]
            changed[ma["id"]] = (sw(ma["team1"]), sw(ma["team2"]))
        else:
            changed[ma["id"]] = (repl(ma["team1"], a_u, b_u), repl(ma["team2"], a_u, b_u))
            changed[mb["id"]] = (repl(mb["team1"], b_u, a_u), repl(mb["team2"], b_u, a_u))
    else:
        playing, benched = (a_u, b_u) if ma else (b_u, a_u)
        m = ma or mb
        changed[m["id"]] = (repl(m["team1"], playing, benched), repl(m["team2"], playing, benched))
        await fetch("UPDATE tournament_round_byes SET user_id=$4 WHERE tournament_id=$1 AND round=$2 AND user_id=$3 AND substituted_into IS NULL",
                    tid, rnd, benched, playing)
    names = await people([a_u, b_u])
    label = f"Swap: {names[a_u]['username']} and {names[b_u]['username']}"
    final, affected = {}, set()
    for mid, (t1, t2) in changed.items():
        t1, t2, a1, a2 = await _ordered_teams(tid, t1, t2)
        await fetch("""UPDATE tournament_team_matches SET team1=$2, team2=$3, team1_avg=$4, team2_avg=$5, ready_ids='{}',
                       announced=CASE WHEN status='ready' THEN FALSE ELSE announced END,
                       note=CASE WHEN note IS NULL OR note='' THEN $6 ELSE note || ' · ' || $6 END, updated_at=NOW() WHERE id=$1""",
                    mid, t1, t2, a1, a2, label)
        final[mid] = (t1, t2)
        affected |= set(t1) | set(t2)
    allnames = await people(list(affected))
    stamp = int(time.time())
    for u in (a_u, b_u):
        mine = next(((t1, t2) for t1, t2 in final.values() if u in t1 + t2), None)
        if mine:
            side, other = (mine[0], mine[1]) if u in mine[0] else (mine[1], mine[0])
            body = f"Round {rnd}: you're now with {' & '.join(allnames[x]['username'] for x in side if x != u) or 'nobody else'} vs {' & '.join(allnames[x]['username'] for x in other)}."
        else:
            body = f"Round {rnd}: you now sit this round out."
        await _tnotify(u, "tournament", f"🔀 You were moved in {t['name']}", body, tid, f"t{tid}-swp-{u}-{stamp}")
    await _tell_affected(t, affected, {a_u, b_u}, f"🔀 Teams changed in round {rnd}",
                         f"{names[a_u]['username']} and {names[b_u]['username']} swapped places in {t['name']}. Check your schedule.")
    return f"{names[a_u]['username']} and {names[b_u]['username']} swapped places in round {rnd}."


async def _roster_admin(t: dict, action: str, b: dict) -> dict:
    """Admin actions for a locked (or lockable) All Random roster."""
    locked = bool(t.get("roster_locked_at"))
    if action == "lock":
        if t["status"] not in ("signup", "checkin") or locked:
            raise HTTPException(status_code=400, detail="The roster can only be locked once, before the tournament starts.")
        return {"message": await _lock_roster(t)}
    if not locked:
        raise HTTPException(status_code=400, detail="Lock the roster first.")
    if action in ("unlock", "reshuffle"):
        if t["status"] not in ("signup", "checkin") or int(t.get("current_round") or 0) > 0:
            raise HTTPException(status_code=400, detail="The teams can only be changed before the first round opens.")
        return {"message": await (_unlock_roster(t) if action == "unlock" else _lock_roster(t, reshuffle=True))}
    if t["status"] not in ("signup", "checkin", "live"):
        raise HTTPException(status_code=400, detail="This tournament is over.")
    out_u, in_u = from_public_id(str(b.get("out_user") or "")), from_public_id(str(b.get("in_user") or ""))
    if action == "replace":
        return {"message": await _replace_player(t, out_u, in_u)}
    if action == "standin":
        return {"message": await _standin(t, int(b.get("round") or 0), out_u, in_u)}
    raise HTTPException(status_code=400, detail="Unknown action.")


async def _tick_random(t: dict):
    tid = t["id"]
    games = await fetch("""
        SELECT tm.id, tm.round, tm.team1, tm.team2, a.result, a.team1_ids, a.team2_ids
        FROM tournament_team_matches tm JOIN aoe_matches a ON a.id = tm.aoe_match_id
        WHERE tm.tournament_id=$1 AND tm.status='playing' AND a.result <> 'pending'
    """, tid)
    pw = float(t["points_win"])
    for g in games:
        if g["result"] in ("team1", "team2"):
            won = {str(x) for x in ((g["team1_ids"] if g["result"] == "team1" else g["team2_ids"]) or [])}
            side = 1 if len(won & set(g["team1"])) >= len(won & set(g["team2"])) else 2
            await fetch("""
                UPDATE tournament_team_matches SET status='done', winner_team=$2, finished_at=NOW(), updated_at=NOW()
                WHERE id=$1 AND status='playing'
            """, g["id"], side)
            for uid in (g["team1"] if side == 1 else g["team2"]):
                await _tnotify(uid, "tournament", f"✅ Round {g['round']} win: +{pw:g} point{'s' if pw != 1 else ''}",
                               t["name"], tid, f"tm{g['id']}-res")
        else:   # cancelled in Discord: doesn't count, everyone presses Ready again
            await fetch("""
                UPDATE tournament_team_matches SET status='ready', ready_ids='{}', aoe_match_id=NULL, updated_at=NOW()
                WHERE id=$1 AND status='playing'
            """, g["id"])
    await fetch("""
        UPDATE tournament_team_matches SET status='ready' WHERE tournament_id=$1 AND status='starting'
          AND updated_at < NOW() - INTERVAL '2 minutes'
    """, tid)
    if t.get("roster_locked_at"):
        await _advance_locked(t)
        return
    r = int(t["current_round"] or 0)
    if r >= 1:
        left = await fetchval("""
            SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2 AND status NOT IN ('done','void')
        """, tid, r, default=1)
        total = await fetchval("SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2", tid, r, default=0)
        if total and not left and r >= int(t["rounds"]):
            await _finish_random(t)
        elif manual_rounds(t):
            await _round_gate(t, await _schedule_info(t), lambda n: _generate_round(t, n))
        elif total and not left and _round_due(t, r + 1):       # rounds with a scheduled time wait for it
            await _generate_round(t, r + 1)


def _t_public(t: dict) -> dict:
    keys = ("id", "name", "description", "mode", "format", "max_players", "starts_at", "checkin_minutes",
            "bo_default", "bo_semi", "bo_final", "rules", "prizes", "status", "started_at", "finished_at", "created_at",
            "rounds", "current_round", "round_maps", "map_pool", "team_size", "ffa_points", "min_rating", "max_rating",
            "ffa_unique_civs", "ffa_civ_bans", "roster_locked_at", "round_times",
            "map_mode", "map_bans", "game_maps", "civ_bans", "civ_unique", "noshow_minutes", "seeding", "third_place",
            "round_start")
    out = {k: t.get(k) for k in keys}
    out["points_win"] = float(t.get("points_win") or 1)
    out["locked"] = bool(t.get("roster_locked_at"))
    out["points_bye"] = float(t.get("points_bye") or 0)
    out["checkin_opens_at"] = t["starts_at"] - timedelta(minutes=t["checkin_minutes"])
    return out


@app.get("/api/tournaments")
async def api_tournaments(request: Request):
    rows = [dict(r) for r in await fetch("""
        SELECT t.*, CASE WHEN t.format='teamcup'
                    THEN (SELECT COUNT(*) FROM tournament_teams tt WHERE tt.tournament_id=t.id AND tt.status IN ('registered','playing','eliminated','champion'))
                    ELSE (SELECT COUNT(*) FROM tournament_players p WHERE p.tournament_id=t.id AND p.status IN ('registered','playing','eliminated','champion')) END AS players,
               (SELECT COUNT(*) FROM tournament_players p WHERE p.tournament_id=t.id AND p.status='waitlist') AS waitlist
        FROM tournaments t WHERE t.status <> 'cancelled' OR t.finished_at > NOW() - INTERVAL '2 days'
        ORDER BY t.starts_at DESC LIMIT 60
    """)] if await fetchval("SELECT to_regclass('tournaments') IS NOT NULL", default=False) else []
    ids = [r[k] for r in rows for k in ("winner_id", "runner_up_id", "third_id") if r.get(k)]
    avatars = [r["user_id"] for t in rows if t["status"] in ("signup", "checkin")
               for r in await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist') ORDER BY signed_up_at LIMIT 8", t["id"])]
    names = await people([i for i in ids if not str(i).startswith("T")] + avatars)
    names.update(await entrant_info([i for i in ids if str(i).startswith("T")]))
    out = []
    for t in rows:
        item = {**_t_public(t), "players": t["players"], "waitlist": t["waitlist"],
                "winner": names.get(t["winner_id"]) if t["winner_id"] else None,
                "runner_up": names.get(t["runner_up_id"]) if t["runner_up_id"] else None,
                "third": names.get(t["third_id"]) if t.get("third_id") else None}
        if t["status"] in ("signup", "checkin"):
            first = await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist') ORDER BY signed_up_at LIMIT 8", t["id"])
            item["faces"] = [names[r["user_id"]] for r in first if r["user_id"] in names]
        if t["status"] == "live" and t.get("format") == "random3v3":
            item["current_round"] = f"Round {t['current_round']} of {t['rounds']}"
        elif t["status"] == "live":
            cur = await fetch("SELECT round_name FROM tournament_matches WHERE tournament_id=$1 AND status <> 'done' ORDER BY round LIMIT 1", t["id"])
            item["current_round"] = cur[0]["round_name"] if cur else None
        out.append(item)
    return {"tournaments": out, "is_admin": is_admin(current_user(request))}


async def _tournament_or_404(tid: int) -> dict:
    rows = await fetch("SELECT * FROM tournaments WHERE id=$1", tid)
    if not rows:
        raise HTTPException(status_code=404, detail="Tournament not found")
    return dict(rows[0])


@app.get("/api/tournaments/config/maps")
async def api_tournament_maps():
    return {"maps": DEFAULT_MAPS, "civs": CIV_NAMES}


@app.get("/api/tournaments/rankings")
async def api_tournament_rankings():
    """All-time tournament rankings over every finished tournament (kept apart from queue stats):
    titles, runner-up and third places, tournaments played, and the tournament game record.
    Team results count for every member of the team. Hidden players are left out."""
    if not await fetchval("SELECT to_regclass('tournaments') IS NOT NULL", default=False):
        return {"rankings": []}
    fin = await fetch("SELECT id, winner_id, runner_up_id, third_id FROM tournaments WHERE status='finished'")
    if not fin:
        return {"rankings": []}
    ids = [r["id"] for r in fin]
    team_members: dict = {}
    for r in await fetch("SELECT team_id, user_id FROM tournament_team_members WHERE tournament_id = ANY($1::int[]) AND status='accepted'", ids):
        team_members.setdefault(str(r["team_id"]), []).append(r["user_id"])

    def users(entrant) -> list:
        if not entrant:
            return []
        e = str(entrant)
        return team_members.get(e[1:], []) if e.startswith("T") else [e]

    stats: dict = {}
    def s(u):
        return stats.setdefault(u, {"titles": 0, "second": 0, "third": 0, "played": 0, "wins": 0, "losses": 0})
    for r in fin:
        for u in users(r["winner_id"]):
            s(u)["titles"] += 1
        for u in users(r["runner_up_id"]):
            s(u)["second"] += 1
        for u in users(r["third_id"]):
            s(u)["third"] += 1
    for r in await fetch("""SELECT user_id FROM tournament_players WHERE tournament_id = ANY($1::int[])
                            AND status IN ('playing','eliminated','champion','removed')""", ids):
        s(r["user_id"])["played"] += 1
    for r in await fetch("""SELECT m.user_id FROM tournament_team_members m JOIN tournament_teams tt ON tt.id = m.team_id
                            WHERE m.tournament_id = ANY($1::int[]) AND m.status='accepted'
                              AND tt.status IN ('playing','eliminated','champion')""", ids):
        s(r["user_id"])["played"] += 1
    for g in await fetch("""SELECT g.winner_id, m.p1_id, m.p2_id FROM tournament_games g JOIN tournament_matches m ON m.id = g.tmatch_id
                            WHERE m.tournament_id = ANY($1::int[]) AND g.status='done' AND g.winner_id IS NOT NULL""", ids):
        loser = g["p2_id"] if g["winner_id"] == g["p1_id"] else g["p1_id"]
        for u in users(g["winner_id"]):
            s(u)["wins"] += 1
        for u in users(loser):
            s(u)["losses"] += 1
    for m in await fetch("""SELECT team1, team2, winner_team FROM tournament_team_matches
                            WHERE tournament_id = ANY($1::int[]) AND status='done' AND winner_team IN (1,2)""", ids):
        win, lose = (m["team1"], m["team2"]) if m["winner_team"] == 1 else (m["team2"], m["team1"])
        for u in win:
            s(u)["wins"] += 1
        for u in lose:
            s(u)["losses"] += 1
    names = await people(list(stats))
    rows = [{"username": names[u]["username"], **v} for u, v in stats.items()
            if u in names and names[u]["user_id"] and v["played"] > 0]
    rows.sort(key=lambda r: (-r["titles"], -r["second"], -r["third"], -r["wins"], r["losses"], r["username"].lower()))
    return {"rankings": rows[:25]}


@app.get("/api/tournaments/{tid}")
async def api_tournament(request: Request, tid: int):
    t = await _tournament_or_404(tid)
    user = current_user(request)
    uid = user["uid"] if user else None
    adm = bool(user and is_admin(user))
    players = [dict(r) for r in await fetch("""
        SELECT * FROM tournament_players WHERE tournament_id=$1 AND status <> 'withdrawn'
        ORDER BY seed NULLS LAST, (status='waitlist'), signed_up_at
    """, tid)]
    matches = [dict(r) for r in await fetch("SELECT * FROM tournament_matches WHERE tournament_id=$1 ORDER BY round, slot", tid)]
    games = [dict(r) for r in await fetch("""
        SELECT g.tmatch_id, g.game_no, g.winner_id, g.status, g.aoe_match_id, a.civ_data,
               to_jsonb(a)->>'map' AS map, CASE WHEN a.result='pending' THEN to_jsonb(a)->'active_state'->>'final_map' END AS live_map,
               CASE WHEN a.result='pending' THEN to_jsonb(a)->'active_state' END AS live_state
        FROM tournament_games g JOIN tournament_matches m ON m.id=g.tmatch_id
        LEFT JOIN aoe_matches a ON a.id = g.aoe_match_id WHERE m.tournament_id=$1 ORDER BY g.id
    """, tid)]
    ids = [p["user_id"] for p in players] + [m[k] for m in matches for k in ("p1_id", "p2_id") if m[k]]
    names = await people(ids)
    pub = lambda u: {**names[u], "me": u == uid} if u and u in names else None
    ent_ids = list({m[k] for m in matches for k in ("p1_id", "p2_id", "winner_id") if m[k]}
                   | {t[k] for k in ("winner_id", "runner_up_id", "third_id") if t.get(k)})
    ents = await entrant_info(ent_ids, uid)
    pe = lambda e: ents.get(e) if e else None
    mem = {e: await entrant_members(e) for e in ent_ids}
    my = next((p for p in players if p["user_id"] == uid), None)
    my_match = next((m for m in matches if uid and (uid in mem.get(m["p1_id"], []) or uid in mem.get(m["p2_id"], []))
                     and m["status"] != "done" and m["p1_id"] and m["p2_id"]), None)
    eligible = None
    if user:
        link = await _link_row(uid)
        present = await fetchval("SELECT COUNT(*) FROM discord_member_profiles WHERE user_id=$1 AND is_present", uid, default=0)
        eligible = {"in_server": bool(present) or bool(user.get("g")), "linked": bool(link and (link["profile_id"] or link["bypassed"]))}
    rooms = {}
    if uid:
        for m in matches:
            if m["status"] in ("starting", "playing") and (adm or uid in (mem.get(m["p1_id"], []) + mem.get(m["p2_id"], []))):
                st = next((json_obj_safe(g.get("live_state")) for g in games if g["tmatch_id"] == m["id"] and g["status"] == "playing" and g.get("live_state")), None)
                if st:
                    ids_in = [str(x) for x in (st.get("team1_ids") or []) + (st.get("team2_ids") or []) + [st.get("pending_by_id"), st.get("map_flip_winner")] if x]
                    rooms[m["id"]] = _room_view(st, uid, await people(ids_in), admin=adm)
    def match_out(m):
        gs = [g for g in games if g["tmatch_id"] == m["id"]]
        civs = []
        for g in gs:
            data = json_obj_safe(g["civ_data"])
            civs.append({"game": g["game_no"], "status": g["status"], "aoe_match_id": g["aoe_match_id"],
                         "map": g["map"] or g["live_map"],
                         "winner_side": (1 if g["winner_id"] == m["p1_id"] else 2) if g["winner_id"] else None,
                         "winner_me": g["winner_id"] == uid if uid else False,
                         "p1_civ": canonical_civ(data.get(m["p1_id"])) if m["p1_id"] else None,
                         "p2_civ": canonical_civ(data.get(m["p2_id"])) if m["p2_id"] else None})
        pending = None
        for g in gs:
            st = json_obj_safe(g.get("live_state")) if g["status"] == "playing" else None
            if st and st.get("pending_action") in ("victory", "cancel"):
                win_ids = {str(x) for x in (st.get(f"team{st.get('pending_winner')}_ids") or [])}
                side1 = set(mem.get(m["p1_id"], []))
                pending = {"action": st["pending_action"], "by": names.get(str(st.get("pending_by_id")), {}).get("username") or "Your opponent",
                           "by_me": bool(uid and str(st.get("pending_by_id")) == uid),
                           "winner_slot": (1 if win_ids & side1 else 2) if st["pending_action"] == "victory" and win_ids else None}
        return {"id": m["id"], "round": m["round"], "slot": m["slot"], "round_name": m["round_name"], "best_of": m["best_of"], "pending": pending,
                "p1": pe(m["p1_id"]), "p2": pe(m["p2_id"]), "p1_seed": m["p1_seed"], "p2_seed": m["p2_seed"],
                "p1_entrant": m["p1_id"] if is_team_fmt(t) else None, "p2_entrant": m["p2_id"] if is_team_fmt(t) else None,
                "p1_score": m["p1_score"], "p2_score": m["p2_score"], "winner": pe(m["winner_id"]),
                "p1_ready_n": len(set(m["ready_ids"]) & set(mem.get(m["p1_id"], []))) if m["p1_id"] else 0,
                "p2_ready_n": len(set(m["ready_ids"]) & set(mem.get(m["p2_id"], []))) if m["p2_id"] else 0,
                "p1_size": len(mem.get(m["p1_id"], [])), "p2_size": len(mem.get(m["p2_id"], [])),
                "me_ready": bool(uid and uid in m["ready_ids"]),
                "winner_slot": 1 if m["winner_id"] and m["winner_id"] == m["p1_id"] else 2 if m["winner_id"] else None,
                "status": m["status"], "note": m["note"], "p1_ready": bool(m["p1_ready_at"]), "p2_ready": bool(m["p2_ready_at"]),
                "games": civs, "room": rooms.get(m["id"]), "is_third": bool(m.get("is_third")), "ready_by": m.get("ready_by"),
                "opens_at": _bracket_opens_at(t, m["round"], max((x["round"] for x in matches), default=0))}
    random_data = None
    if t.get("format") == "random3v3":
        tms = [dict(r) for r in await fetch("""
            SELECT tm.*, a.civ_data, to_jsonb(a)->'civ_bans' AS civ_bans,
                   CASE WHEN a.result='pending' THEN to_jsonb(a)->'active_state' END AS live_state
            FROM tournament_team_matches tm LEFT JOIN aoe_matches a ON a.id = tm.aoe_match_id
            WHERE tm.tournament_id=$1 ORDER BY round, match_no
        """, tid)]
        byes = [dict(r) for r in await fetch("SELECT * FROM tournament_round_byes WHERE tournament_id=$1 ORDER BY round", tid)]
        more = await people(list({u for m in tms for u in m["team1"] + m["team2"]} | {b["user_id"] for b in byes}))
        names.update(more)
        standings = await random_standings(t)
        rooms_t = {}
        if uid:
            for m in tms:
                if m["status"] in ("starting", "playing") and (adm or uid in m["team1"] + m["team2"]) and m.get("live_state"):
                    st = json_obj_safe(m["live_state"])
                    ids_in = [str(x) for x in (st.get("team1_ids") or []) + (st.get("team2_ids") or []) + [st.get("pending_by_id"), st.get("map_flip_winner")] if x]
                    rooms_t[m["id"]] = _room_view(st, uid, await people(ids_in), admin=adm)
        def tm_out(m):
            team_ids = m["team1"] + m["team2"]
            civs = json_obj_safe(m.get("civ_data"))
            side = lambda ids: [{**(pub(u) or {}), "civ": canonical_civ(civs.get(u)) if civs else None, "ready": u in m["ready_ids"]} for u in ids]
            return {"id": m["id"], "round": m["round"], "match_no": m["match_no"], "map": m["map"], "room": rooms_t.get(m["id"]),
                    "team1": side(m["team1"]), "team2": side(m["team2"]), "team1_avg": m["team1_avg"], "team2_avg": m["team2_avg"],
                    "status": m["status"], "winner_team": m["winner_team"], "note": m["note"], "aoe_match_id": m["aoe_match_id"],
                    "ready_count": len(set(m["ready_ids"]) & set(team_ids)), "me_in": uid in team_ids if uid else False,
                    "me_ready": uid in m["ready_ids"] if uid else False,
                    "my_team": (1 if uid in m["team1"] else 2) if uid and uid in team_ids else None}
        cur = int(t.get("current_round") or 0)
        times = t.get("round_times") or []
        opens = lambda r: times[r - 1] if r - 1 < len(times) else None
        standins = [dict(r) for r in await fetch("SELECT * FROM tournament_standins WHERE tournament_id=$1 ORDER BY id", tid)]
        names.update(await people(list({x["absent_user"] for x in standins} | {x["standin_user"] for x in standins})))
        rounds = []
        for r in range(1, int(t.get("rounds") or 0) + 1):
            rm = [tm_out(m) for m in tms if m["round"] == r]
            if not rm:
                continue                      # a tournament without a locked roster only has the rounds made so far
            for o in rm:
                o["standins"] = [{"out": pub(x["absent_user"]), "in": pub(x["standin_user"])} for x in standins if x["match_id"] == o["id"]]
            state = ("done" if all(o["status"] in ("done", "void") for o in rm)
                     else "scheduled" if all(o["status"] == "scheduled" for o in rm) else "open")
            rounds.append({"round": r, "map": rm[0]["map"], "matches": rm, "state": state, "opens_at": opens(r),
                           "byes": [{**(pub(b["user_id"]) or {}), "substituted_into": b["substituted_into"]} for b in byes if b["round"] == r]})
        mine = next((tm_out(m) for m in tms if uid and uid in m["team1"] + m["team2"] and m["status"] in ("ready", "starting", "playing")), None)
        my_bye = bool(uid and any(b["round"] == cur and b["user_id"] == uid and not b["substituted_into"] for b in byes))
        my_schedule = []
        if uid:
            for r in range(1, int(t.get("rounds") or 0) + 1):
                mm = next((m for m in tms if m["round"] == r and uid in m["team1"] + m["team2"]), None)
                if mm:
                    mine_t, other_t = (mm["team1"], mm["team2"]) if uid in mm["team1"] else (mm["team2"], mm["team1"])
                    won = ((uid in mm["team1"]) == (mm["winner_team"] == 1)) if mm["status"] == "done" and mm["winner_team"] in (1, 2) else None
                    my_schedule.append({"round": r, "opens_at": opens(r), "map": mm["map"], "status": mm["status"], "match_no": mm["match_no"],
                                        "with": [pub(u) for u in mine_t if u != uid], "against": [pub(u) for u in other_t], "won": won})
                elif any(b["round"] == r and b["user_id"] == uid and not b["substituted_into"] for b in byes):
                    my_schedule.append({"round": r, "opens_at": opens(r), "bye": True})
        random_data = {
            "rounds": rounds, "my_match": mine, "my_bye": my_bye, "my_schedule": my_schedule,
            "standings": [{**(pub(s["user_id"]) or {}), **{k: s[k] for k in ("rank", "points", "played", "wins", "losses",
                          "byes", "win_rate", "form", "opp_points", "status")}} for s in standings],
            "third": pe(t.get("third_id")) or pub(t.get("third_id")),
        }
    return {
        "random": random_data,
        "tournament": _t_public(t),
        "teams": await _teams_out(t, uid) if is_team_fmt(t) else None,
        "ffa": await _ffa_out(t, uid) if t.get("format") == "ffa" else None,
        "winner": pe(t["winner_id"]) or pub(t["winner_id"]), "runner_up": pe(t["runner_up_id"]) or pub(t["runner_up_id"]),
        "third": pe(t.get("third_id")) or pub(t.get("third_id")),
        "players": [{**(pub(p["user_id"]) or {}), "status": p["status"], "seed": p["seed"], "rating": p["rating"],
                     "checked_in": bool(p["checked_in_at"]), "manual_seed": p.get("manual_seed")} for p in players],
        "matches": [match_out(m) for m in matches],
        "me": {"logged_in": bool(user), "status": my["status"] if my else None, "checked_in": bool(my and my["checked_in_at"]),
               "match": match_out(my_match) if my_match else None,
               "my_slot": (1 if uid in mem.get(my_match["p1_id"], []) else 2) if my_match else None,
               "eligible": eligible},
        "is_admin": is_admin(user), "now": datetime.now(timezone.utc),
        "schedule": await _schedule_public(t),
    }


def _clean_int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


async def _save_bracket_settings(tid: int, fmt: str, b: dict, starts, max_players: int, pool: list, games: int):
    """The 1v1 Cup / Team Cup rules: which maps, civ bans, unique civs, seeding, third place, no-show forfeit
    and round times. Raises a 400 (and removes the half-made tournament) if something doesn't add up."""
    team = fmt == "teamcup"
    try:
        mode = str(b.get("map_mode") or ("ban" if team else "veto"))
        allowed = ("free", "veto", "ban", "fixed", "random") if team else ("veto", "ban", "fixed", "random")
        if mode not in allowed:
            raise HTTPException(status_code=400, detail="Pick how the maps are chosen.")
        map_bans = _clean_int(b.get("map_bans"), 0, 3, 1)
        if mode == "veto" and len(pool) < 2:
            raise HTTPException(status_code=400, detail="Put at least 2 maps in the map pool.")
        if mode == "ban" and len(pool) < 2 * map_bans + 1:
            raise HTTPException(status_code=400, detail=f"Each captain bans {map_bans} map(s), so the map pool needs at least {2 * map_bans + 1} maps.")
        game_maps = [m if m in DEFAULT_MAPS else "random" for m in (b.get("game_maps") or [])][:7]
        game_maps = (game_maps + ["random"] * games)[:games]
        civ_bans = _clean_int(b.get("civ_bans"), 0, 3 if team else 1, 2 if team else 1)
        civ_unique = b.get("civ_unique") if b.get("civ_unique") in ("off", "won", "all") else "off"
        seeding = b.get("seeding") if b.get("seeding") in ("rating", "random", "manual") else "rating"
        noshow = _clean_int(b.get("noshow_minutes"), 0, 120, 0)
        third = bool(b.get("third_place")) and max_players >= 4
        cap = max(1, (max_players - 1).bit_length())            # rounds in a full bracket
        times = []
        if b.get("round_times"):
            try:
                times = [datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in b["round_times"]]
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="One of the round times isn't a valid date.")
            if len(times) != cap:
                raise HTTPException(status_code=400, detail=f"Give a time for each of the {cap} rounds.")
            if times[0] < starts or any(times[i] <= times[i - 1] for i in range(1, cap)):
                raise HTTPException(status_code=400, detail="Each round has to start after the one before it, and the first not before the tournament.")
    except HTTPException:
        await fetch("DELETE FROM tournaments WHERE id=$1", tid)
        raise
    await fetch("""UPDATE tournaments SET map_mode=$2, map_bans=$3, game_maps=$4, civ_bans=$5, civ_unique=$6, seeding=$7,
                   noshow_minutes=$8, third_place=$9, round_times=$10 WHERE id=$1""",
                tid, mode, map_bans, game_maps, civ_bans, civ_unique, seeding, noshow, third, times)


# ── Tournament settings: one reading of the create / edit form ───────────────────────────────────────────────────────
# Every column the create form sets, worked out exactly as creating a tournament always has. Columns a format doesn't
# use get the table's default, so switching format (before anyone signs up) leaves nothing behind. Raises a 400.
T_SETTING_COLS = ("name", "description", "max_players", "starts_at", "checkin_minutes", "bo_default", "bo_semi",
                  "bo_final", "rules", "prizes", "format", "mode", "rounds", "points_win", "points_bye", "round_maps",
                  "map_pool", "round_times", "civ_bans", "civ_unique", "map_mode", "map_bans", "game_maps", "seeding",
                  "noshow_minutes", "third_place", "team_size", "min_rating", "max_rating", "ffa_points",
                  "ffa_unique_civs", "ffa_civ_bans", "round_start")


def _tournament_settings(b: dict, keep_start=None) -> dict:
    """keep_start: the current start (editing). An unchanged start is kept even if it is now less than 5 min away."""
    name = security.clean_text(b.get("name"), 80)
    if len(name) < 3:
        raise HTTPException(status_code=400, detail="Give the tournament a name.")
    try:
        starts = datetime.fromisoformat(str(b.get("starts_at")).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Pick a start date and time.")
    starts = _aware(starts)
    if keep_start is not None and abs((starts - keep_start).total_seconds()) < 60:
        starts = keep_start
    elif starts < datetime.now(timezone.utc) + timedelta(minutes=5):
        raise HTTPException(status_code=400, detail="The start time must be in the future.")

    def num(k, lo, hi, d):
        try:
            return max(lo, min(hi, int(b.get(k, d))))
        except (TypeError, ValueError):
            return d
    bo = lambda k, d: num(k, 1, 7, d) if num(k, 1, 7, d) % 2 else d
    fmt = b.get("format") if b.get("format") in ("random3v3", "teamcup", "ffa") else "single"
    if fmt == "ffa" and not 2 <= num("max_players", 2, 64, 8) <= 8:
        raise HTTPException(status_code=400, detail="An FFA lobby holds 2 to 8 players.")
    if fmt == "random3v3" and num("max_players", 2, 64, 8) < 2 * num("team_size", 2, 4, 3):
        raise HTTPException(status_code=400, detail="All Random needs room for at least two full teams.")

    def pts(k, lo, hi, d):
        try:
            v = float(b.get(k, d))
        except (TypeError, ValueError):
            return d
        return max(lo, min(hi, round(v * 2) / 2))
    rounds = num("rounds", 1, 10, 5)
    round_maps = [m if m in DEFAULT_MAPS else "random" for m in (b.get("round_maps") or [])][:rounds]
    pool = [m for m in (b.get("map_pool") or []) if m in DEFAULT_MAPS] or list(DEFAULT_MAPS)
    max_players = num("max_players", 2, 64, 8)
    c = {"name": name, "description": str(b.get("description") or "")[:600], "max_players": max_players,
         "starts_at": starts, "checkin_minutes": num("checkin_minutes", 10, 120, 30),
         "bo_default": bo("bo_default", 1), "bo_semi": bo("bo_semi", 3), "bo_final": bo("bo_final", 5),
         "rules": str(b.get("rules") or "")[:3000], "prizes": str(b.get("prizes") or "")[:500],
         "format": fmt,
         "mode": {"random3v3": "3v3", "ffa": "FFA"}.get(fmt, f"{num('team_size', 2, 4, 2)}v{num('team_size', 2, 4, 2)}" if fmt == "teamcup" else "1v1"),
         "rounds": num("rounds", 1, 5, 1) if fmt == "ffa" else rounds,
         "points_win": pts("points_win", 0.5, 5, 1.0), "points_bye": pts("points_bye", 0, 2, 0.5),
         "round_maps": round_maps, "map_pool": pool,
         # the table's defaults, replaced below for the formats that use them
         "round_times": [], "civ_bans": None, "civ_unique": "off", "map_mode": None, "map_bans": 1, "game_maps": [],
         "seeding": "rating", "noshow_minutes": 0, "third_place": False, "team_size": 1,
         "ffa_points": [8, 6, 4, 3, 2, 1, 0, 0], "ffa_unique_civs": False, "ffa_civ_bans": False}
    if fmt == "random3v3" and b.get("round_times"):
        try:
            rt = [datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in b["round_times"]][:rounds]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="One of the round times isn't a valid date.")
        if len(rt) != rounds:
            raise HTTPException(status_code=400, detail=f"Give a date and time for each of the {rounds} rounds.")
        rt[0] = starts                                   # round 1 starts when the tournament does
        if any(rt[i] <= rt[i - 1] for i in range(1, len(rt))):
            raise HTTPException(status_code=400, detail="Each round has to start after the one before it.")
        c["round_times"] = rt
    if fmt == "random3v3":
        c["civ_bans"] = _clean_int(b.get("civ_bans"), 0, 3, 2)
        c["civ_unique"] = b.get("civ_unique") if b.get("civ_unique") in ("off", "won", "all") else "off"
    if fmt not in ("random3v3", "ffa"):                  # 1v1 Cup / Team Cup rules (as _save_bracket_settings)
        team = fmt == "teamcup"
        games = max(bo("bo_default", 1), bo("bo_semi", 3), bo("bo_final", 5))
        mode = str(b.get("map_mode") or ("ban" if team else "veto"))
        if mode not in (("free", "veto", "ban", "fixed", "random") if team else ("veto", "ban", "fixed", "random")):
            raise HTTPException(status_code=400, detail="Pick how the maps are chosen.")
        map_bans = _clean_int(b.get("map_bans"), 0, 3, 1)
        if mode == "veto" and len(pool) < 2:
            raise HTTPException(status_code=400, detail="Put at least 2 maps in the map pool.")
        if mode == "ban" and len(pool) < 2 * map_bans + 1:
            raise HTTPException(status_code=400, detail=f"Each captain bans {map_bans} map(s), so the map pool needs at least {2 * map_bans + 1} maps.")
        game_maps = [m if m in DEFAULT_MAPS else "random" for m in (b.get("game_maps") or [])][:7]
        cap = max(1, (max_players - 1).bit_length())
        times = []
        if b.get("round_times"):
            try:
                times = [datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in b["round_times"]]
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="One of the round times isn't a valid date.")
            if len(times) != cap:
                raise HTTPException(status_code=400, detail=f"Give a time for each of the {cap} rounds.")
            if times[0] < starts or any(times[i] <= times[i - 1] for i in range(1, cap)):
                raise HTTPException(status_code=400, detail="Each round has to start after the one before it, and the first not before the tournament.")
        c.update(map_mode=mode, map_bans=map_bans, game_maps=(game_maps + ["random"] * games)[:games],
                 civ_bans=_clean_int(b.get("civ_bans"), 0, 3 if team else 1, 2 if team else 1),
                 civ_unique=b.get("civ_unique") if b.get("civ_unique") in ("off", "won", "all") else "off",
                 seeding=b.get("seeding") if b.get("seeding") in ("rating", "random", "manual") else "rating",
                 noshow_minutes=_clean_int(b.get("noshow_minutes"), 0, 120, 0),
                 third_place=bool(b.get("third_place")) and max_players >= 4, round_times=times)
    if fmt in ("teamcup", "random3v3"):
        size = num("team_size", 2, 4, 3 if fmt == "random3v3" else 2)
        c.update(team_size=size, mode=f"{size}v{size}")

    def rating_or_none(k):
        try:
            v = int(b.get(k)) if str(b.get(k) or "").strip() else None
        except (TypeError, ValueError):
            return None
        return max(0, min(3000, v)) if v is not None else None
    lo, hi = rating_or_none("min_rating"), rating_or_none("max_rating")
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    c.update(min_rating=lo, max_rating=hi)
    if fmt == "ffa":
        try:
            table = [max(0, min(100, int(x))) for x in str(b.get("ffa_points") or "8,6,4,3,2,1,0,0").replace(" ", "").split(",") if x != ""][:8]
        except ValueError:
            table = [8, 6, 4, 3, 2, 1, 0, 0]
        c.update(ffa_points=(table + [0] * 8)[:8], ffa_unique_civs=bool(b.get("ffa_unique_civs")),
                 ffa_civ_bans=bool(b.get("ffa_civ_bans")))
    c["round_start"] = b.get("round_start") if b.get("round_start") in ("auto", "manual") else "auto"
    return c


async def _save_tournament_settings(tid: int, c: dict, cols=None):
    """Write settings from _tournament_settings() (all of them, or just `cols`)."""
    cols = [k for k in (T_SETTING_COLS if cols is None else cols) if k in c]
    if not cols:
        return
    sets = ", ".join(f"{k}=${i}" + ("::timestamptz[]" if k == "round_times" else "") for i, k in enumerate(cols, 2))
    await fetch(f"UPDATE tournaments SET {sets} WHERE id=$1", tid, *[c[k] for k in cols])


@app.post("/api/tournaments")
async def api_create_tournament(request: Request):
    user = require_admin(request)
    require_same_site(request)
    b = await request.json()
    c = _tournament_settings(b)                          # everything checked before anything is saved
    tid = await fetchval("""
        INSERT INTO tournaments (guild_id, name, description, max_players, starts_at, checkin_minutes,
                                 bo_default, bo_semi, bo_final, rules, prizes, created_by)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING id
    """, await club_guild_id(), c["name"], c["description"], c["max_players"], c["starts_at"], c["checkin_minutes"],
        c["bo_default"], c["bo_semi"], c["bo_final"], c["rules"], c["prizes"], user["uid"])
    await _save_tournament_settings(tid, c)
    await _log_admin(tid, user["uid"], "create", {k: v for k, v in b.items()})
    return {"id": tid}


# ── Editing a tournament (✏️ Edit on the tournament page → the create form, filled in) ───────────────────────────────
# What can change when (the server decides; the form greys out the same fields):
#   always                         name, description, rules, prizes
#   until it's over                map pool / map mode / map bans / game & round maps, civ bans, unique civs,
#                                  no-show forfeit (they apply to games that haven't started yet), and the schedule:
#                                  round times of rounds that haven't opened, how rounds start (_save_schedule's rules)
#   until check-in opens           start time, how long before the start check-in opens
#   until it starts / teams drawn  max players, rating limits, best-of, seeding, 3rd-place match, rounds, points,
#                                  FFA points table, FFA unique civs / civ bans
#   while nobody has signed up     format, team size
T_EDIT_LABELS = {"name": "Name", "description": "Description", "rules": "Rules", "prizes": "Prizes",
                 "map_pool": "Map pool", "map_mode": "Map choice", "map_bans": "Map bans", "game_maps": "Game maps",
                 "round_maps": "Round maps", "civ_bans": "Civ bans", "civ_unique": "Unique civs",
                 "noshow_minutes": "No-show forfeit", "starts_at": "Start time", "round_times": "Round times",
                 "round_start": "How rounds start", "checkin_minutes": "Check-in time", "max_players": "Max players",
                 "min_rating": "Minimum rating", "max_rating": "Maximum rating", "bo_default": "Best of (early rounds)",
                 "bo_semi": "Best of (semifinals)", "bo_final": "Best of (final)", "seeding": "Seeding",
                 "third_place": "Third-place match", "rounds": "Rounds", "points_win": "Points for a win",
                 "points_bye": "Points for a sit-out", "ffa_points": "FFA points", "ffa_unique_civs": "FFA unique civs",
                 "ffa_civ_bans": "FFA civ bans", "format": "Format", "team_size": "Team size", "mode": "Team size"}
T_EDIT_ALWAYS = {"name", "description", "rules", "prizes"}
T_EDIT_RULES = {"map_pool", "map_mode", "map_bans", "game_maps", "round_maps", "civ_bans", "civ_unique", "noshow_minutes"}
T_EDIT_SCHEDULE = {"starts_at", "round_times", "round_start"}
T_EDIT_PRESTART = {"max_players", "min_rating", "max_rating", "bo_default", "bo_semi", "bo_final", "seeding",
                   "third_place", "rounds", "points_win", "points_bye", "ffa_points", "ffa_unique_civs", "ffa_civ_bans"}
T_EDIT_FORMAT = {"format", "team_size", "mode"}


def _t_same(a, b) -> bool:
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        a, b = list(a or []), list(b or [])
        return len(a) == len(b) and all(_t_same(x, y) for x, y in zip(a, b))
    if isinstance(a, datetime) and isinstance(b, datetime):
        return abs((_aware(a) - _aware(b)).total_seconds()) < 60
    if isinstance(a, (int, float, Decimal)) and isinstance(b, (int, float, Decimal)) and not isinstance(a, bool) and not isinstance(b, bool):
        return float(a) == float(b)
    if a in (None, "") and b in (None, ""):
        return True
    return a == b


async def _t_entrants(t: dict) -> int:
    """Sign-ups that are still in (players, or teams for a Team Cup), waiting list included."""
    if is_team_fmt(t):
        return await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status IN ('forming','registered','waitlist','playing')", t["id"], default=0)
    return await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist','playing')", t["id"], default=0)


async def _t_edit_locks(t: dict) -> dict:
    """{group: reason it can't change now, or None}. Groups: always, rules, schedule, start, prestart, format."""
    st = t["status"]
    over = st in ("finished", "cancelled")
    built = st == "live" or bool(t.get("roster_locked_at")) or bool(
        await fetchval("SELECT EXISTS(SELECT 1 FROM tournament_matches WHERE tournament_id=$1)", t["id"], default=False))
    entrants = await _t_entrants(t)
    end = "The tournament is over."
    return {
        "always": None,
        "rules": end if over else None,
        "schedule": end if over else None,
        "start": end if over else None if st == "signup" else ("The tournament has started." if st == "live" else
                                                               "Check-in has opened, so the start time is fixed."),
        "prestart": end if over else ("The tournament has started." if st == "live" else
                                      "The teams / bracket are already drawn." if built else None),
        "format": end if over else ("Only possible before check-in opens." if st != "signup" else
                                    f"{entrants} {'team' if is_team_fmt(t) else 'player'}{'s have' if entrants != 1 else ' has'} signed up. "
                                    "The format and team size can only change while nobody has signed up." if entrants else None),
        "entrants": entrants,
    }


def _t_group(col: str) -> str:
    if col in T_EDIT_ALWAYS:
        return "always"
    if col in T_EDIT_RULES:
        return "rules"
    if col in ("starts_at", "checkin_minutes"):
        return "start"
    if col in T_EDIT_SCHEDULE:
        return "schedule"
    if col in T_EDIT_FORMAT:
        return "format"
    return "prestart"


@app.get("/api/tournaments/{tid}/edit")
async def api_tournament_edit_info(request: Request, tid: int):
    require_admin(request)
    t = await _tournament_or_404(tid)
    locks = await _t_edit_locks(t)
    return {"tournament": _t_public(t), "locks": locks, "groups": {k: _t_group(k) for k in T_SETTING_COLS}}


@app.post("/api/tournaments/{tid}/edit")
async def api_tournament_edit(request: Request, tid: int):
    admin = require_admin(request)
    require_same_site(request)
    b = await request.json()
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        locks = await _t_edit_locks(t)
        if locks["format"]:                           # format / team size fixed: read the rest of the form with them
            b = {**b, "format": t.get("format") or "single", "team_size": t.get("team_size")}
        c = _tournament_settings(b, keep_start=t["starts_at"])
        differs = [k for k in T_SETTING_COLS if not (_t_same(sorted(c[k]), sorted(t.get(k) or [])) if k == "map_pool"
                                                     else _t_same(c[k], t.get(k)))]          # pool: order doesn't matter
        # Settings that are locked at this stage keep their current value (the form greys them out; anything sent for
        # them anyway, or an older tournament whose stored value reads slightly differently, is left alone).
        changed = [k for k in differs if not locks[_t_group(k)]]
        if not changed:
            return {"message": "Nothing changed.", "changed": [], "warnings": []}
        if "max_players" in changed and not is_team_fmt(t):
            taken = await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status='registered'", tid, default=0)
            if c["max_players"] < taken:
                raise HTTPException(status_code=400, detail=f"{taken} players are already in. Max players can't go below that (they would have to withdraw first).")
        if "max_players" in changed and is_team_fmt(t):
            taken = await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status='registered'", tid, default=0)
            if c["max_players"] < taken:
                raise HTTPException(status_code=400, detail=f"{taken} teams are already in. Max teams can't go below that.")

        before = {k: t.get(k) for k in changed}
        sched = [k for k in changed if k in T_EDIT_SCHEDULE]
        plain = [k for k in changed if k not in T_EDIT_SCHEDULE]
        await _save_tournament_settings(tid, c, plain)
        msgs = []
        if sched:
            t2 = await _tournament_or_404(tid)
            old_times = t2.get("round_times") or []
            try:
                if not c["round_times"] and old_times and locks["prestart"] is None:
                    await fetch("UPDATE tournaments SET round_times='{}' WHERE id=$1", tid)   # per-round times turned off
                    t2 = await _tournament_or_404(tid)
                start = c["starts_at"] if "starts_at" in changed else t2["starts_at"]
                msgs.append(await _save_schedule(t2, {"round_start": c["round_start"], "starts_at": start.isoformat(),
                                                      "times": [x.isoformat() if x else None for x in c["round_times"]]}))
            except HTTPException:                     # the schedule was refused: undo the rest, so nothing half-saves
                await _save_tournament_settings(tid, {**before, "round_times": old_times}, plain + ["round_times"])
                raise
        t = await _tournament_or_404(tid)
        await _log_admin(tid, admin["uid"], "edit", {k: [str(before[k]), str(c[k])] for k in changed})
        try:
            warnings = await _t_after_edit(t, changed, before, c, admin)
        except Exception:
            log.exception("Tournament %s: edit saved, but a follow-up step failed", tid)
            warnings = ["Saved. (Telling players about it went wrong; the error was logged.)"]
        labels = list(dict.fromkeys(T_EDIT_LABELS.get(k, k) for k in changed if k != "mode"))
        msg = "Saved: " + ", ".join(labels) + "."
        return {"message": " ".join([msg] + [m for m in msgs if m and m != "Schedule saved."]), "changed": changed,
                "warnings": warnings}


async def _t_after_edit(t: dict, changed: list, before: dict, c: dict, admin: dict) -> list:
    """After a saved edit: the waiting list moves up, rating warnings, the admin log, players told. Returns warnings."""
    tid, warnings = t["id"], []
    if "max_players" in changed and not t.get("roster_locked_at"):           # more room: the waiting list moves up
        if is_team_fmt(t):
            for _ in range(64):
                n = await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status='waitlist'", tid, default=0)
                if not n:
                    break
                before_n = n
                await _promote_waitlist_team(t)
                if await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status='waitlist'", tid, default=0) == before_n:
                    break
        else:
            taken = await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status='registered'", tid, default=0)
            room = max(0, t["max_players"] - taken)
            if room:
                for r in await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status='waitlist' ORDER BY signed_up_at LIMIT $2", tid, room):
                    await fetch("UPDATE tournament_players SET status='registered' WHERE tournament_id=$1 AND user_id=$2", tid, r["user_id"])
                    await _tnotify(r["user_id"], "tournament", f"🎉 You're in {t['name']}!", "More spots opened up and you've moved off the waiting list.", tid, f"t{tid}-promoted")
                if room:
                    moved = await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status='registered'", tid, default=0) - taken
                    if moved:
                        warnings.append(f"{moved} player{'s' if moved != 1 else ''} moved up from the waiting list.")
    if {"min_rating", "max_rating"} & set(changed) and not is_team_fmt(t):
        outside = []
        for r in await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status IN ('registered','waitlist')", tid):
            if await _division_problem(t, r["user_id"]):
                outside.append(r["user_id"])
        if outside:
            names = await people(outside)
            listed = ", ".join((names.get(u) or {}).get("username", "?") for u in outside[:10])
            warnings.append(f"Already signed up but now outside the rating limits (they stay in; remove them if needed): {listed}"
                            + (f" and {len(outside) - 10} more" if len(outside) > 10 else "") + ".")

    shown = [k for k in changed if k not in ("description", "mode") and k not in T_EDIT_SCHEDULE]
    if shown:                                     # schedule changes are announced by _save_schedule
        labels = list(dict.fromkeys(T_EDIT_LABELS.get(k, k) for k in shown))
        body = "Changed: " + ", ".join(labels) + ". Open the tournament page for the details."
        ref = f"t{tid}-edit-{time.time_ns()}"
        for uid in await _participant_ids(t):
            await _tnotify(uid, "tournament", f"📝 {t['name']} was updated", body, tid, ref)
    return warnings


@app.post("/api/tournaments/{tid}/signup")
async def api_tournament_signup(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        if t["status"] not in ("signup", "checkin"):
            raise HTTPException(status_code=400, detail="Sign-ups for this tournament are closed.")
        if is_team_fmt(t):
            raise HTTPException(status_code=400, detail="This is a team tournament: register a team instead.")
        uid = user["uid"]
        link = await _link_row(uid)
        present = await fetchval("SELECT COUNT(*) FROM discord_member_profiles WHERE user_id=$1 AND is_present", uid, default=0)
        if not (present or user.get("g")):
            raise HTTPException(status_code=400, detail="Join The Cheese Club Discord server first.")
        if not (link and (link["profile_id"] or link["bypassed"])):
            raise HTTPException(status_code=400, detail="Link your AoE4 account first.")
        problem = await _division_problem(t, uid)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        taken = await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status='registered'", tid, default=0)
        # once an admin has locked the roster, new sign-ups are candidates (the waiting list)
        status = "registered" if taken < t["max_players"] and not t.get("roster_locked_at") else "waitlist"
        await fetch("""
            INSERT INTO tournament_players (tournament_id, user_id, status) VALUES ($1,$2,$3)
            ON CONFLICT (tournament_id, user_id) DO UPDATE SET status=$3, signed_up_at=NOW(), checked_in_at=NULL
            WHERE tournament_players.status IN ('withdrawn','no_show')
        """, tid, uid, status)
        return {"status": status}


@app.post("/api/tournaments/{tid}/withdraw")
async def api_tournament_withdraw(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        if t["status"] not in ("signup", "checkin"):
            raise HTTPException(status_code=400, detail="You can't withdraw once the tournament has started.")
        if is_team_fmt(t):
            uid = user["uid"]
            tm = await fetch("""SELECT tt.* FROM tournament_teams tt JOIN tournament_team_members m ON m.team_id=tt.id
                                WHERE tt.tournament_id=$1 AND m.user_id=$2 AND m.status='accepted'
                                  AND tt.status IN ('forming','registered','waitlist') LIMIT 1""", tid, uid)
            if not tm:
                raise HTTPException(status_code=400, detail="You're not in a team for this tournament.")
            tm = tm[0]
            if tm["captain_id"] == uid:
                await fetch("UPDATE tournament_teams SET status='withdrawn' WHERE id=$1", tm["id"])
                await _notify_entrant(t, f"T{tm['id']}", f"{tm['name']} withdrew from {t['name']}", "Your captain withdrew the team.", f"team{tm['id']}-withdrawn")
                await _promote_waitlist_team(t)
                return {"ok": True}
            await fetch("UPDATE tournament_team_members SET status='declined', responded_at=NOW() WHERE team_id=$1 AND user_id=$2", tm["id"], uid)
            await fetch("UPDATE tournament_teams SET status='forming', checked_in_at=NULL WHERE id=$1", tm["id"])
            me = (await people([uid]))[uid]["username"]
            await _tnotify(tm["captain_id"], "tournament", f"{me} left {tm['name']}", "Invite someone else on the tournament page.", tid, f"team{tm['id']}-{uid}-left")
            await _promote_waitlist_team(t)
            return {"ok": True}
        if t.get("roster_locked_at") and await fetchval(
                "SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND user_id=$2 AND status='playing'", tid, user["uid"], default=0):
            raise HTTPException(status_code=400, detail="The roster is locked. Ask an admin to replace you if you can't play.")
        was = await fetchval("""
            UPDATE tournament_players SET status='withdrawn' WHERE tournament_id=$1 AND user_id=$2
              AND status IN ('registered','waitlist') RETURNING 'x'
        """, tid, user["uid"], default=None)
        if was and not t.get("roster_locked_at"):   # the first person on the waiting list moves up
            nxt = await fetch("""
                SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status='waitlist' ORDER BY signed_up_at LIMIT 1
            """, tid)
            taken = await fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND status='registered'", tid, default=0)
            if nxt and taken < t["max_players"]:
                await fetch("UPDATE tournament_players SET status='registered' WHERE tournament_id=$1 AND user_id=$2", tid, nxt[0]["user_id"])
                await _tnotify(nxt[0]["user_id"], "tournament", f"🎉 You're in {t['name']}!", "A spot opened up and you've moved off the waiting list.", tid, f"t{tid}-promoted")
        return {"ok": True}


@app.post("/api/tournaments/{tid}/checkin")
async def api_tournament_checkin(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    t = await _tournament_or_404(tid)
    if t.get("roster_locked_at"):
        raise HTTPException(status_code=400, detail="The roster is locked, so there's no check-in. Just press I'm ready when your round opens.")
    if t["status"] != "checkin":
        raise HTTPException(status_code=400, detail="Check-in isn't open right now.")
    if is_team_fmt(t):
        tm = await fetch("SELECT * FROM tournament_teams WHERE tournament_id=$1 AND captain_id=$2 AND status IN ('registered','waitlist')", tid, user["uid"])
        if not tm:
            raise HTTPException(status_code=400, detail="Only the captain of a complete team can check in.")
        await fetch("UPDATE tournament_teams SET checked_in_at=NOW() WHERE id=$1", tm[0]["id"])
        return {"ok": True}
    done = await fetchval("""
        UPDATE tournament_players SET checked_in_at=NOW() WHERE tournament_id=$1 AND user_id=$2
          AND status IN ('registered','waitlist') RETURNING 'x'
    """, tid, user["uid"], default=None)
    if not done:
        raise HTTPException(status_code=400, detail="Sign up first.")
    return {"ok": True}


ROOM_ACTIONS = ("veto_flip", "veto_order", "veto_ban", "civ_ban", "civ_pick", "civ_lock", "skip_bans", "start", "victory", "cancel")


ADMIN_ROOM_ACTIONS = ("civ_lock", "start")           # what an admin may do for a match they are not captain of


def _room_view(state: dict, uid: str, names: dict, admin: bool = False) -> Optional[dict]:
    """The live match room (map veto, civ bans, civ picks, start) as `uid` may see it. Like in Discord, a side's bans
    stay hidden until both have locked in. Civ picks are visible to the player's own team (so teammates can plan together)
    and to the other team only once both teams have locked in. An admin who is not playing gets the controls but no secrets."""
    if not state or state.get("phase") not in ("map_veto_coinflip", "map_veto", "civ_ban", "civ_select", "pre_match", "in_match"):
        return None
    t1 = [str(x) for x in state.get("team1_ids") or []]
    t2 = [str(x) for x in state.get("team2_ids") or []]
    me = 1 if uid in t1 else 2 if uid in t2 else None
    if me is None and not admin:
        return None
    nm = lambda i: (names.get(str(i)) or {}).get("username") or "A player"
    phase = state["phase"]
    cap = {1: str(state.get("captain1_id")), 2: str(state.get("captain2_id"))}
    rules = state.get("series_rules") or {}
    one = state.get("queue_type") == "1v1"
    n_bans = 1 if one else int(rules.get("civ_bans") if rules.get("civ_bans") is not None else 2)
    civ = lambda c: canonical_civ(c)
    picks = {str(k): v for k, v in (state.get("civ_picks") or {}).items()}
    pick_locked = {1: bool(state.get("cap1_locked")), 2: bool(state.get("cap2_locked"))}
    picks_revealed = pick_locked[1] and pick_locked[2]

    def side(team, ids):
        see = picks_revealed or me == team          # your own team's civs, or everybody's once both teams are locked in
        return {"team": team, "mine": me == team, "locked": pick_locked[team], "captain": nm(cap[team]),
                "players": [{"name": nm(i), "me": i == uid, "captain": i == cap[team], "picked": i in picks,
                             "civ": civ(picks[i]) if i in picks and see else None} for i in ids]}
    teams = [side(1, t1), side(2, t2)]
    pa = state.get("pending_action")
    pending = ({"action": pa, "by": nm(state.get("pending_by_id")), "by_me": str(state.get("pending_by_id")) == uid,
                "winner_team": state.get("pending_winner") if pa == "victory" else None} if pa in ("victory", "cancel") else None)
    adm = ({"phase": phase, "teams": [{"team": k, "locked": pick_locked[k], "size": len(ids), "picked": sum(1 for i in ids if i in picks),
                                       "all_picked": all(i in picks for i in ids)} for k, ids in ((1, t1), (2, t2))]} if admin else None)
    if me is None:                                   # an admin who is not in this match: controls only
        return {"phase": phase, "me_team": None, "spectator": True, "captain": False, "one_v_one": one,
                "map": {"final": state.get("final_map")}, "teams": teams, "pending": pending, "admin": adm}
    # map veto
    pool, bans = list(state.get("map_pool") or []), state.get("map_bans") or []
    banner = None
    if phase == "map_veto" and not state.get("final_map") and len(pool) > 1 and state.get("map_ban_order") in (1, 2):
        limit = state.get("map_ban_limit")
        if not (limit and len(bans) >= limit):
            banner = cap[1 if (state["map_ban_order"] - 1 + len(bans)) % 2 == 0 else 2]
    fw = str(state.get("map_flip_winner")) if state.get("map_flip_winner") else None
    out = {
        "phase": phase, "me_team": me, "captain": uid == cap[me], "captain_name": nm(cap[me]), "one_v_one": one,
        "map": {"final": state.get("final_map"), "pool": pool, "bans": [{"map": m, "by": nm(i)} for i, m in bans],
                "banner": nm(banner) if banner else None, "banner_me": banner == uid},
        "flip": {"flipper": nm(cap[1]), "flipper_me": uid == cap[1], "winner": nm(fw) if fw else None, "winner_me": fw == uid},
        "teams": teams, "admin": adm,
    }
    # civ bans
    if one:
        lists = {1: [state.get("civ_ban_p1_choice")] if state.get("civ_ban_p1_choice") else [], 2: [state.get("civ_ban_p2_choice")] if state.get("civ_ban_p2_choice") else []}
        locked = {1: bool(state.get("civ_ban_p1_locked")), 2: bool(state.get("civ_ban_p2_locked"))}
    else:
        lists = {1: list(state.get("civ_bans_t1") or []), 2: list(state.get("civ_bans_t2") or [])}
        locked = {1: bool(state.get("ban_locked_t1")), 2: bool(state.get("ban_locked_t2"))}
    skipped = bool(state.get("bans_skipped"))
    bans_revealed = skipped or (locked[1] and locked[2]) or phase in ("civ_select", "pre_match", "in_match")
    opp = 2 if me == 1 else 1
    mine = t1 if me == 1 else t2
    unavailable = ([civ(c) for c in lists[opp]] if bans_revealed and not skipped else []) + \
                  [civ(c) for c in (state.get("civ_exclusions") or {}).get(uid, []) if civ(c) not in [civ(x) for x in lists[opp]]]
    out["civ"] = {
        "ban_count": n_bans, "my_bans": [civ(c) for c in lists[me]], "my_ban_locked": locked[me], "opp_ban_locked": locked[opp],
        "bans": {"team1": [civ(c) for c in lists[1]], "team2": [civ(c) for c in lists[2]]} if bans_revealed else None, "skipped": skipped,
        "unavailable": unavailable, "my_pick": civ(picks[uid]) if uid in picks else None,
        "my_locked": pick_locked[me], "opp_locked": pick_locked[opp], "revealed": picks_revealed,
        "team": [{"name": nm(i), "me": i == uid, "picked": i in picks, "civ": civ(picks[i]) if i in picks else None} for i in mine],
        "all": ([{"name": nm(i), "team": 1 if i in t1 else 2, "civ": civ(picks.get(i, "?"))} for i in t1 + t2] if picks_revealed else None),
        "all_picked": all(i in picks for i in mine),
    }
    out["pending"] = pending
    return out


async def _close_live_match(admin_uid: str, aoe_match_id, winner_user=None):
    """An admin decided a match on the website: ask the bot to close its live Discord match too (the bot does it as
    soon as it sees this; we don't make the admin wait for it)."""
    if not aoe_match_id:
        return
    await fetch("""INSERT INTO aoe_match_actions (guild_id, match_id, user_id, action, winner_user, payload)
                   VALUES ($1,$2,$3,'admin_close',$4,'{}'::jsonb)""", await club_guild_id(), aoe_match_id, admin_uid, winner_user)


async def _queue_match_action(uid: str, aoe_match_id: int, action: str, winner_user=None, payload=None) -> dict:
    """Hand a step of a running match to the bot and wait a few seconds for its answer."""
    if await fetchval("SELECT COUNT(*) FROM aoe_match_actions WHERE user_id=$1 AND status IN ('pending','working') AND created_at > NOW() - INTERVAL '15 seconds'",
                      uid, default=0):
        raise HTTPException(status_code=429, detail="Hold on, your last step is still being processed.")
    aid = await fetchval("""INSERT INTO aoe_match_actions (guild_id, match_id, user_id, action, winner_user, payload)
                            VALUES ($1,$2,$3,$4,$5,$6::jsonb) RETURNING id""",
                         await club_guild_id(), aoe_match_id, uid, action, winner_user, json.dumps(payload or {}))
    for _ in range(30):                               # the bot answers within a few seconds
        await asyncio.sleep(0.5)
        row = await fetch("SELECT status, message FROM aoe_match_actions WHERE id=$1", aid)
        if row and row[0]["status"] not in ("pending", "working"):
            if row[0]["status"] == "done":
                return {"ok": True, "message": row[0]["message"] or "Done."}
            raise HTTPException(status_code=400, detail=row[0]["message"] or "That didn't work. Use the buttons in the Discord thread.")
    raise HTTPException(status_code=504, detail="The bot is taking a while. Check the Discord thread, or try again in a moment.")


@app.post("/api/tournaments/{tid}/room")
async def api_room(request: Request, tid: int):
    """A step of the match room: map veto, civ bans, civ picks, lock-in, start, result. The bot applies it with the
    same rules as the buttons in the Discord thread."""
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    action, uid = str(b.get("action") or ""), user["uid"]
    if action not in ROOM_ACTIONS:
        raise HTTPException(status_code=400, detail="Unknown action.")
    is_adm = is_admin(user)
    if b.get("kind") == "team":                          # All Random
        rows = await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
        playing = bool(rows) and uid in rows[0]["team1"] + rows[0]["team2"]
        if not rows or not (playing or (is_adm and action in ADMIN_ROOM_ACTIONS)):
            raise HTTPException(status_code=404, detail="That isn't your match.")
        if rows[0]["status"] not in ("starting", "playing") or not rows[0]["aoe_match_id"]:
            raise HTTPException(status_code=400, detail="This match isn't being played right now.")
        aoe_id, sides = rows[0]["aoe_match_id"], {1: rows[0]["team1"], 2: rows[0]["team2"]}
    else:                                                # 1v1 Cup / Team Cup
        rows = await fetch("SELECT * FROM tournament_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
        if not rows:
            raise HTTPException(status_code=404, detail="That isn't your match.")
        m1, m2 = await entrant_members(rows[0]["p1_id"]), await entrant_members(rows[0]["p2_id"])
        playing = uid in m1 + m2
        if not (playing or (is_adm and action in ADMIN_ROOM_ACTIONS)):
            raise HTTPException(status_code=404, detail="That isn't your match.")
        game = await fetch("SELECT * FROM tournament_games WHERE tmatch_id=$1 AND status='playing' AND aoe_match_id IS NOT NULL ORDER BY id DESC LIMIT 1", rows[0]["id"])
        if rows[0]["status"] not in ("starting", "playing") or not game:
            raise HTTPException(status_code=400, detail="There's no game being played in this match right now.")
        aoe_id, sides = game[0]["aoe_match_id"], {1: m1, 2: m2}
    winner_user = None
    if action == "victory":
        slot = int(b.get("winner") or 0)
        if slot not in (1, 2) or not sides[slot]:
            raise HTTPException(status_code=400, detail="Say who won.")
        winner_user = sides[slot][0]
    payload = {k: b.get(k) for k in ("choice", "order", "map", "civs", "civ")}
    if is_adm and action in ADMIN_ROOM_ACTIONS and (b.get("as_admin") or not playing):
        payload["as_admin"] = True                        # only ever set here, for a website admin
        if action == "civ_lock":
            team = int(b.get("team") or 0)
            if team not in (1, 2):
                raise HTTPException(status_code=400, detail="Say which team's civs to lock in.")
            payload["team"] = team
    return await _queue_match_action(uid, aoe_id, action, winner_user, payload)


# ---------------------------------------------------------------------------
# A running queue match on the website (the Queue page): see queue_room.py for what each player may see.
# Every step goes to the bot through aoe_match_actions, like the tournament match room.
# ---------------------------------------------------------------------------
async def _queue_match_row(uid: str, match_id: Optional[int], admin: bool):
    if match_id and admin:
        rows = await fetch("""SELECT id, to_jsonb(a)->'active_state' AS state FROM aoe_matches a
                              WHERE id=$1 AND result='pending' AND to_jsonb(a)->'active_state' IS NOT NULL""", match_id)
    else:
        rows = await fetch("""SELECT id, to_jsonb(a)->'active_state' AS state FROM aoe_matches a
                              WHERE result='pending' AND to_jsonb(a)->'active_state' IS NOT NULL
                                AND (to_jsonb(a)->'active_state'->'all_player_ids') ? $1
                                AND NOT COALESCE((to_jsonb(a)->'active_state'->>'is_tournament')::boolean, FALSE)
                                AND ($2::bigint IS NULL OR id=$2)
                              ORDER BY id DESC LIMIT 1""", uid, match_id)
    if not rows:
        return None, None
    state = _json_obj(rows[0]["state"])
    if not isinstance(state, dict) or state.get("is_tournament"):
        return None, None
    state.setdefault("match_id", rows[0]["id"])
    return rows[0]["id"], state


@app.get("/api/me/match")
async def api_my_match(request: Request, id: Optional[int] = None):
    """Your running queue match, as you may see it (admins may pass ?id= to watch and help any queue match)."""
    user = require_login(request)
    uid, admin = user["uid"], is_admin(user)
    mid, state = await _queue_match_row(uid, id, admin)
    if not state:
        return {"match": None}
    names = await people([str(x) for x in state.get("all_player_ids") or []])
    guild = await club_guild_id()
    thread = f"https://discord.com/channels/{guild}/{state['thread_id']}" if guild and state.get("thread_id") else None
    view = queue_room.queue_room_view(state, uid, names, admin, _room_view, to_public_id, thread)
    return {"match": view, "civs": [c for c in CIV_NAMES if c != "Random"] + ["Random"] if view else []}


@app.post("/api/me/match/action")
async def api_my_match_action(request: Request):
    """A step of your queue match (draft, teams, map veto, civs, start, result). The bot checks it with the same
    rules as the Discord buttons and answers within a few seconds."""
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    action, uid, admin = str(b.get("action") or ""), user["uid"], is_admin(user)
    if action not in queue_room.QUEUE_ACTIONS:
        raise HTTPException(status_code=400, detail="Unknown action.")
    try:
        mid = int(b.get("match_id") or 0)
    except (TypeError, ValueError):
        mid = 0
    mid, state = await _queue_match_row(uid, mid or None, admin)
    if not state:
        raise HTTPException(status_code=404, detail="That match isn't running any more.")
    ids = [str(x) for x in state.get("all_player_ids") or []]
    playing = uid in ids
    if not playing and not admin:
        raise HTTPException(status_code=404, detail="That isn't your match.")
    payload = {k: b.get(k) for k in ("choice", "order", "map", "civs", "civ", "big", "team") if b.get(k) is not None}
    for key in queue_room.PLAYER_KEYS:
        if b.get(key) is not None:
            did = from_public_id(str(b[key]))
            if not did or did not in ids:
                raise HTTPException(status_code=400, detail="That player isn't in this match.")
            payload[key] = did
    winner_user = None
    if action == "victory":
        slot = int(b.get("winner") or 0)
        team_ids = [str(x) for x in state.get("team1_ids" if slot == 1 else "team2_ids") or []] if slot in (1, 2) else []
        if not team_ids:
            raise HTTPException(status_code=400, detail="Say which team won.")
        winner_user = team_ids[0]
    if admin and not playing:
        payload["as_admin"] = True                       # only ever set here, for a website admin
        if action in ("victory", "cancel"):              # an admin's result is final, like "Set result" on a tournament match
            await _close_live_match(uid, mid, winner_user)
            return {"ok": True, "message": "The match is being closed." if action == "cancel" else "Result recorded."}
    return await _queue_match_action(uid, mid, action, winner_user, payload)


@app.post("/api/tournaments/{tid}/report-game")
async def api_report_game(request: Request, tid: int):
    """A player reports the result of the game being played (or asks to cancel it). The bot applies it with the
    same rules as the buttons in the Discord thread: the captains, and the opposing captain confirms."""
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    rows = await fetch("SELECT * FROM tournament_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
    if not rows:
        raise HTTPException(status_code=404, detail="That isn't your match.")
    m = rows[0]
    m1, m2 = await entrant_members(m["p1_id"]), await entrant_members(m["p2_id"])
    if user["uid"] not in m1 + m2:
        raise HTTPException(status_code=404, detail="That isn't your match.")
    game = await fetch("SELECT * FROM tournament_games WHERE tmatch_id=$1 AND status='playing' AND aoe_match_id IS NOT NULL ORDER BY id DESC LIMIT 1", m["id"])
    if m["status"] not in ("playing", "starting") or not game:
        raise HTTPException(status_code=400, detail="There's no game being played in this match right now.")
    if b.get("cancel"):
        action, winner_user = "cancel", None
    else:
        slot = int(b.get("winner") or 0)
        if slot not in (1, 2):
            raise HTTPException(status_code=400, detail="Say who won.")
        members = m1 if slot == 1 else m2
        action, winner_user = "victory", (members[0] if members else None)
    return await _queue_match_action(user["uid"], game[0]["aoe_match_id"], action, winner_user)


@app.post("/api/tournaments/{tid}/ready")
async def api_tournament_ready(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    ready = bool(b.get("ready", True))
    rows = await fetch("SELECT * FROM tournament_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
    if not rows or user["uid"] not in (await entrant_members(rows[0]["p1_id"])) + (await entrant_members(rows[0]["p2_id"])):
        raise HTTPException(status_code=404, detail="That isn't your match.")
    m = rows[0]
    if m["status"] == "pending" and m["p1_id"] and m["p2_id"]:
        t_row = await _tournament_or_404(tid)
        when = _bracket_opens_at(t_row, m["round"], await _bracket_total_rounds(tid))
        if when and when > datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail=f"This round opens {when:%a %d %b %H:%M} UTC. You'll get a notification when your match is ready.")
    if m["status"] != "ready":
        raise HTTPException(status_code=400, detail="This match isn't waiting for players right now.")
    uid = user["uid"]
    ids = [x for x in m["ready_ids"] if x != uid] + ([uid] if ready else [])
    m1, m2 = await entrant_members(m["p1_id"]), await entrant_members(m["p2_id"])
    # A side is ready when every one of its players is ready (one player in a 1v1 Cup)
    r1 = datetime.now(timezone.utc) if m1 and set(m1) <= set(ids) else None
    r2 = datetime.now(timezone.utc) if m2 and set(m2) <= set(ids) else None
    await fetch("UPDATE tournament_matches SET ready_ids=$2, p1_ready_at=$3, p2_ready_at=$4, updated_at=NOW() WHERE id=$1 AND status='ready'",
                m["id"], ids, r1, r2)
    return {"ok": True}


async def _random_admin(t: dict, action: str, b: dict) -> dict:
    tid = t["id"]
    if action == "swap":
        return {"message": await _swap_players(t, int(b.get("round") or 0), from_public_id(str(b.get("a_user") or "")),
                                               from_public_id(str(b.get("b_user") or "")))}
    if action in ("lock", "unlock", "reshuffle", "replace", "standin"):
        return await _roster_admin(t, action, b)
    if t["status"] != "live" and action != "remove_player":
        raise HTTPException(status_code=400, detail="The tournament isn't running.")
    m = None
    if b.get("match_id"):
        rows = await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND id=$2", tid, int(b["match_id"]))
        m = dict(rows[0]) if rows else None
    if action == "team_result":
        if not m:
            raise HTTPException(status_code=404, detail="Match not found.")
        if m["status"] == "scheduled":
            raise HTTPException(status_code=400, detail="This round hasn't opened yet.")
        w = int(b.get("winner_team") or 0)
        if w not in (0, 1, 2):
            raise HTTPException(status_code=400, detail="Pick Team 1, Team 2 or No result.")
        if m["aoe_match_id"] and m["status"] in ("starting", "playing"):
            await _close_live_match(b.get("_by"), m["aoe_match_id"], (m["team1"] if w == 1 else m["team2"])[0] if w in (1, 2) else None)
        await fetch("""
            UPDATE tournament_team_matches SET status=$2, winner_team=$3, note=$4, finished_at=NOW(), updated_at=NOW() WHERE id=$1
        """, m["id"], "done" if w else "void", w or None,
            ("Result corrected by an admin" if m["status"] == "done" else "Result set by an admin") if w else "No result (admin)")
        return {"message": "Result saved. Standings are updated."}
    if action == "substitute":
        if not m or m["status"] != "ready":
            raise HTTPException(status_code=400, detail="Substitutes can only be made before a match starts.")
        out_u, in_u = from_public_id(str(b.get("out_user") or "")), from_public_id(str(b.get("in_user") or ""))
        if out_u not in m["team1"] + m["team2"]:
            raise HTTPException(status_code=400, detail="Pick a player who is in this match.")
        bye = await fetch("""SELECT 1 FROM tournament_round_byes WHERE tournament_id=$1 AND round=$2 AND user_id=$3
                             AND substituted_into IS NULL""", tid, m["round"], in_u)
        if not bye:
            raise HTTPException(status_code=400, detail="The substitute must be someone sitting out this round.")
        t1 = [in_u if u == out_u else u for u in m["team1"]]
        t2 = [in_u if u == out_u else u for u in m["team2"]]
        await fetch("""UPDATE tournament_team_matches SET team1=$2, team2=$3, ready_ids=array_remove(ready_ids, $4),
                       note=$5, announced=FALSE, updated_at=NOW() WHERE id=$1""",
                    m["id"], t1, t2, out_u, "Substitute in")
        await fetch("UPDATE tournament_round_byes SET substituted_into=$4 WHERE tournament_id=$1 AND round=$2 AND user_id=$3",
                    tid, m["round"], in_u, m["id"])
        await _tnotify(in_u, "tournament", f"🔁 You're subbing in for round {m['round']}!", "Press I'm ready on the tournament page.",
                       tid, f"r{m['round']}-sub")
        return {"message": "Substitute made. The new player has been notified."}
    if action == "regenerate_round":
        if t.get("roster_locked_at"):
            raise HTTPException(status_code=400, detail="The roster is locked, and every round's teams were made together. Use Reshuffle before the tournament starts, or replace a player or add a stand-in.")
        r = int(t["current_round"] or 0)
        busy = await fetchval("""SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2
                                 AND (status <> 'ready' OR cardinality(ready_ids) > 0)""", tid, r, default=0)
        if busy:
            raise HTTPException(status_code=400, detail="Some players already pressed Ready or a match has started, so this round can't be redone.")
        await fetch("DELETE FROM tournament_team_matches WHERE tournament_id=$1 AND round=$2", tid, r)
        await fetch("DELETE FROM tournament_round_byes WHERE tournament_id=$1 AND round=$2", tid, r)
        await fetch("DELETE FROM member_notifications WHERE kind='tournament' AND ref = ANY($1::text[]) AND link=$2",
                    [f"r{r}-team", f"r{r}-bye"], f"/tournament/{tid}")
        t["current_round"] = r - 1
        return {"message": "New teams: " + await _generate_round(t, r)}
    if action == "remove_player":
        uid = from_public_id(str(b.get("user") or ""))
        if t.get("roster_locked_at") and await fetchval(
                "SELECT COUNT(*) FROM tournament_players WHERE tournament_id=$1 AND user_id=$2 AND status='playing'", tid, uid, default=0):
            if await fetchval("""SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND status NOT IN ('done','void')
                                 AND $2 = ANY(team1 || team2)""", tid, uid, default=0):
                raise HTTPException(status_code=400, detail="This player still has matches to play. Replace them with a candidate (or add a stand-in) instead.")
        elif t["status"] in ("signup", "checkin"):
            await fetch("UPDATE tournament_players SET status='withdrawn' WHERE tournament_id=$1 AND user_id=$2", tid, uid)
            return {"message": "Player removed."}
        pending = await fetchval("""SELECT COUNT(*) FROM tournament_team_matches WHERE tournament_id=$1 AND status NOT IN ('done','void')
                                    AND $2 = ANY(team1 || team2)""", tid, uid, default=0)
        if pending:
            raise HTTPException(status_code=400, detail="This player is in a match that hasn't finished. Make a substitute or set that match's result first.")
        await fetch("UPDATE tournament_players SET status='removed' WHERE tournament_id=$1 AND user_id=$2", tid, uid)
        return {"message": "Player removed from the remaining rounds. Their points so far are kept."}
    raise HTTPException(status_code=400, detail="Unknown action.")


async def _teams_out(t: dict, uid) -> dict:
    teams = [dict(r) for r in await fetch("""
        SELECT * FROM tournament_teams WHERE tournament_id=$1 AND status NOT IN ('withdrawn')
        ORDER BY seed NULLS LAST, (status='waitlist'), created_at
    """, t["id"])]
    members = [dict(r) for r in await fetch("""
        SELECT * FROM tournament_team_members WHERE tournament_id=$1 AND status <> 'removed' ORDER BY invited_at
    """, t["id"])]
    names = await people(list({m["user_id"] for m in members} | {tm["captain_id"] for tm in teams}))
    out, mine, invites = [], None, []
    for tm in teams:
        ms = [m for m in members if m["team_id"] == tm["id"]]
        item = {"id": tm["id"], "name": tm["name"], "status": tm["status"], "checked_in": bool(tm["checked_in_at"]),
                "seed": tm["seed"], "rating": tm["rating"], "manual_seed": tm.get("manual_seed"),
                "captain": {**names.get(tm["captain_id"], {}), "me": tm["captain_id"] == uid},
                "members": [{**names.get(m["user_id"], {}), "status": m["status"], "me": m["user_id"] == uid,
                             "captain": m["user_id"] == tm["captain_id"]} for m in ms]}
        out.append(item)
        if uid and any(m["user_id"] == uid and m["status"] == "accepted" for m in ms) and tm["status"] not in ("no_show",):
            mine = item
        if uid and any(m["user_id"] == uid and m["status"] == "invited" for m in ms) and tm["status"] in ("forming", "registered", "waitlist"):
            invites.append(item)
    return {"size": int(t["team_size"]), "list": out, "mine": mine, "invites": invites}


async def _division_problem(t: dict, uid: str, who: str = "Your") -> Optional[str]:
    lo, hi = t.get("min_rating"), t.get("max_rating")
    if lo is None and hi is None:
        return None
    r = await _player_rating(uid, "team" if t.get("format") in ("random3v3", "teamcup") else "solo")
    if lo is not None and r < lo:
        return f"{who} rating ({r}) is below this tournament's minimum of {lo}."
    if hi is not None and r > hi:
        return f"{who} rating ({r}) is above this tournament's limit of {hi}."
    return None


async def _eligible(user: dict) -> Optional[str]:
    uid = user["uid"]
    present = await fetchval("SELECT COUNT(*) FROM discord_member_profiles WHERE user_id=$1 AND is_present", uid, default=0)
    if not (present or user.get("g")):
        return "Join The Cheese Club Discord server first."
    link = await _link_row(uid)
    if not (link and (link["profile_id"] or link["bypassed"])):
        return "Link your AoE4 account first."
    return None


async def _team_busy(tid: int, uid: str) -> bool:
    return bool(await fetchval("""
        SELECT COUNT(*) FROM tournament_team_members m JOIN tournament_teams tt ON tt.id = m.team_id
        WHERE m.tournament_id=$1 AND m.user_id=$2 AND m.status IN ('accepted','invited')
          AND tt.status NOT IN ('withdrawn','no_show')
    """, tid, uid, default=0))


async def _team_complete_check(t: dict, team_id: int):
    """When every member has accepted, the team is registered (or waitlisted if full)."""
    tm = (await fetch("SELECT * FROM tournament_teams WHERE id=$1", team_id))[0]
    if tm["status"] != "forming":
        return
    accepted = await fetchval("SELECT COUNT(*) FROM tournament_team_members WHERE team_id=$1 AND status='accepted'", team_id, default=0)
    if accepted < int(t["team_size"]):
        return
    taken = await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status='registered'", t["id"], default=0)
    status = "registered" if taken < t["max_players"] else "waitlist"
    await fetch("UPDATE tournament_teams SET status=$2 WHERE id=$1", team_id, status)
    await _tnotify(tm["captain_id"], "tournament", f"✅ {tm['name']} is complete!",
                   "Everyone accepted. " + ("You're in the tournament." if status == "registered" else "You're on the waiting list."),
                   t["id"], f"team{team_id}-complete")


async def _promote_waitlist_team(t: dict):
    taken = await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND status='registered'", t["id"], default=0)
    if taken >= t["max_players"]:
        return
    nxt = await fetch("SELECT id, name FROM tournament_teams WHERE tournament_id=$1 AND status='waitlist' ORDER BY created_at LIMIT 1", t["id"])
    if nxt:
        await fetch("UPDATE tournament_teams SET status='registered' WHERE id=$1", nxt[0]["id"])
        await _notify_entrant(t, f"T{nxt[0]['id']}", f"🎉 {nxt[0]['name']} is in {t['name']}!", "A spot opened up and your team moved off the waiting list.",
                              f"team{nxt[0]['id']}-promoted")


@app.post("/api/tournaments/{tid}/team")
async def api_team_register(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        if not is_team_fmt(t):
            raise HTTPException(status_code=400, detail="This tournament doesn't use teams.")
        if t["status"] not in ("signup", "checkin"):
            raise HTTPException(status_code=400, detail="Sign-ups for this tournament are closed.")
        problem = await _eligible(user) or await _division_problem(t, user["uid"])
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        name = security.clean_text(b.get("name"), 40)
        if len(name) < 2:
            raise HTTPException(status_code=400, detail="Give your team a name.")
        if await fetchval("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=$1 AND LOWER(name)=LOWER($2) AND status NOT IN ('withdrawn','no_show')", tid, name, default=0):
            raise HTTPException(status_code=400, detail="Another team already has that name.")
        uid = user["uid"]
        mates = []
        for pid in (b.get("members") or []):
            m = from_public_id(str(pid))
            if m and m != uid and m not in mates:
                mates.append(m)
        if len(mates) != int(t["team_size"]) - 1:
            raise HTTPException(status_code=400, detail=f"Pick {int(t['team_size']) - 1} teammate{'s' if int(t['team_size']) > 2 else ''}.")
        for m in [uid] + mates:
            if await _team_busy(tid, m):
                who = "You're" if m == uid else f"{(await people([m]))[m]['username']} is"
                raise HTTPException(status_code=400, detail=f"{who} already in a team for this tournament.")
        team_id = await fetchval("INSERT INTO tournament_teams (tournament_id, name, captain_id) VALUES ($1,$2,$3) RETURNING id", tid, name, uid)
        await fetch("INSERT INTO tournament_team_members (team_id, tournament_id, user_id, status, responded_at) VALUES ($1,$2,$3,'accepted',NOW())", team_id, tid, uid)
        cap = (await people([uid]))[uid]["username"]
        for m in mates:
            await fetch("INSERT INTO tournament_team_members (team_id, tournament_id, user_id) VALUES ($1,$2,$3)", team_id, tid, m)
            await _tnotify(m, "tournament", f"👥 {cap} invited you to {name}", f"For {t['name']}. Accept or decline on the tournament page.", tid, f"team{team_id}-invite")
        return {"team_id": team_id}


@app.post("/api/tournaments/{tid}/team-respond")
async def api_team_respond(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    accept, team_id, uid = bool(b.get("accept")), int(b.get("team_id") or 0), user["uid"]
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        row = await fetch("SELECT * FROM tournament_team_members WHERE team_id=$1 AND user_id=$2 AND status='invited'", team_id, uid)
        tm = await fetch("SELECT * FROM tournament_teams WHERE id=$1 AND tournament_id=$2", team_id, tid)
        if not row or not tm:
            raise HTTPException(status_code=404, detail="That invite isn't open any more.")
        if t["status"] not in ("signup", "checkin"):
            raise HTTPException(status_code=400, detail="Sign-ups for this tournament are closed.")
        if accept:
            problem = await _eligible(user) or await _division_problem(t, uid)
            if problem:
                raise HTTPException(status_code=400, detail=problem)
            if await fetchval("""SELECT COUNT(*) FROM tournament_team_members m JOIN tournament_teams tt ON tt.id=m.team_id
                                  WHERE m.tournament_id=$1 AND m.user_id=$2 AND m.status='accepted' AND tt.status NOT IN ('withdrawn','no_show')""",
                              tid, uid, default=0):
                raise HTTPException(status_code=400, detail="You're already in another team for this tournament.")
        await fetch("UPDATE tournament_team_members SET status=$3, responded_at=NOW() WHERE team_id=$1 AND user_id=$2",
                    team_id, uid, "accepted" if accept else "declined")
        if accept:   # decline every other invite in this tournament
            await fetch("""UPDATE tournament_team_members SET status='declined', responded_at=NOW()
                           WHERE tournament_id=$1 AND user_id=$2 AND status='invited' AND team_id<>$3""", tid, uid, team_id)
        me = (await people([uid]))[uid]["username"]
        await _tnotify(tm[0]["captain_id"], "tournament", f"{'✅' if accept else '❌'} {me} {'joined' if accept else 'declined'} {tm[0]['name']}",
                       "" if accept else "Pick someone else on the tournament page.", tid, f"team{team_id}-{uid}-{'yes' if accept else 'no'}")
        await _team_complete_check(t, team_id)
        return {"ok": True}


@app.post("/api/tournaments/{tid}/team-replace")
async def api_team_replace(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        tm = await fetch("SELECT * FROM tournament_teams WHERE id=$1 AND tournament_id=$2", int(b.get("team_id") or 0), tid)
        if not tm or tm[0]["captain_id"] != user["uid"]:
            raise HTTPException(status_code=403, detail="Only the team captain can change the team.")
        if t["status"] not in ("signup", "checkin") or tm[0]["status"] != "forming":
            raise HTTPException(status_code=400, detail="This team can't be changed now.")
        old, new = from_public_id(str(b.get("old_user") or "")), from_public_id(str(b.get("new_user") or ""))
        row = await fetch("SELECT status FROM tournament_team_members WHERE team_id=$1 AND user_id=$2", tm[0]["id"], old)
        if not row or row[0]["status"] not in ("invited", "declined"):
            raise HTTPException(status_code=400, detail="Pick a teammate who hasn't accepted (or who declined).")
        if not new or await _team_busy(tid, new):
            raise HTTPException(status_code=400, detail="That player is already in a team for this tournament.")
        await fetch("UPDATE tournament_team_members SET status='removed' WHERE team_id=$1 AND user_id=$2", tm[0]["id"], old)
        await fetch("""INSERT INTO tournament_team_members (team_id, tournament_id, user_id) VALUES ($1,$2,$3)
                       ON CONFLICT (team_id, user_id) DO UPDATE SET status='invited', invited_at=NOW(), responded_at=NULL""", tm[0]["id"], tid, new)
        cap = (await people([user["uid"]]))[user["uid"]]["username"]
        await _tnotify(new, "tournament", f"👥 {cap} invited you to {tm[0]['name']}", f"For {t['name']}. Accept or decline on the tournament page.",
                       tid, f"team{tm[0]['id']}-invite-{new}")
        return {"ok": True}


# ---------------- FFA ----------------
async def _ffa_round(t: dict, r: int) -> str:
    import random as _random
    tid = t["id"]
    players = [x["user_id"] for x in await fetch("SELECT user_id FROM tournament_players WHERE tournament_id=$1 AND status='playing'", tid)]
    maps = list(t.get("round_maps") or [])
    chosen = maps[r - 1] if len(maps) >= r and maps[r - 1] and maps[r - 1] != "random" else None
    map_name = chosen or _random.choice(list(t.get("map_pool") or []) or DEFAULT_MAPS)
    made = await fetch("""INSERT INTO tournament_ffa_matches (tournament_id, round, players, map, civ_phase) VALUES ($1,$2,$3,$4,$5)
                          ON CONFLICT (tournament_id, round) DO NOTHING RETURNING id""",
                       tid, r, players, map_name, "ban" if t.get("ffa_civ_bans") else "pick")
    if not made:
        return f"Round {r} already exists."
    await fetch("UPDATE tournaments SET current_round=$2 WHERE id=$1", tid, r)
    rounds = int(t.get("rounds") or 1)
    for uid in players:
        await _tnotify(uid, "tournament", f"🏁 {'Round ' + str(r) + ' lobby' if rounds > 1 else 'Your FFA match'} is ready",
                       f"{t['name']} · {len(players)} players · Map: {map_name}. Press I'm ready on the tournament page.", tid, f"ffa{r}-ready")
    return f"Round {r}: {len(players)} players on {map_name}."


def _ffa_points(t: dict, place: int) -> int:
    pts = list(t.get("ffa_points") or [8, 6, 4, 3, 2, 1, 0, 0])
    return int(pts[place - 1]) if 1 <= place <= len(pts) else 0


async def ffa_standings(t: dict) -> list:
    players = await fetch("""SELECT user_id, rating, status FROM tournament_players WHERE tournament_id=$1
                             AND status IN ('playing','removed','champion','eliminated')""", t["id"])
    st = {p["user_id"]: {"user_id": p["user_id"], "rating": int(p["rating"] or 0), "status": p["status"], "points": 0, "played": 0,
                         "wins": 0, "podiums": 0, "places": []} for p in players}
    for m in await fetch("SELECT round, placements FROM tournament_ffa_matches WHERE tournament_id=$1 AND status='done' ORDER BY round", t["id"]):
        for uid, place in json_obj_safe(m["placements"]).items():
            if uid in st:
                s = st[uid]; place = int(place)
                s["points"] += _ffa_points(t, place); s["played"] += 1; s["places"].append(place)
                s["wins"] += place == 1; s["podiums"] += place <= 3
    rows = sorted(st.values(), key=lambda s: (-s["points"], -s["wins"], -s["podiums"],
                                              (sum(s["places"]) / len(s["places"])) if s["places"] else 99, -s["rating"]))
    for i, s in enumerate(rows, 1):
        s["rank"] = i
        s["avg_place"] = round(sum(s["places"]) / len(s["places"]), 1) if s["places"] else None
    return rows


async def _ffa_finalize(t: dict, mid: int, placements: dict, note: str = None):
    rows = await fetch("""UPDATE tournament_ffa_matches SET status='done', placements=$2, note=COALESCE($3, note), finished_at=NOW(), updated_at=NOW()
                          WHERE id=$1 RETURNING round""", mid, json.dumps(placements), note)
    if not rows:
        return
    r = rows[0]["round"]
    for uid, place in placements.items():
        await _tnotify(uid, "tournament", f"🏁 You finished #{place}: +{_ffa_points(t, int(place))} points", t["name"], t["id"], f"ffa{r}-place")
    t = await _tournament_or_404(t["id"])
    if t["status"] == "finished":
        await _finish_ffa(t, quiet=True)          # a corrected result: recalculate the podium
    elif r >= int(t.get("rounds") or 1):
        await _finish_ffa(t)
    elif int(t["current_round"]) == r:
        await _round_gate(t, await _schedule_info(t), lambda n: _ffa_round(t, n))


async def _finish_ffa(t: dict, quiet: bool = False):
    rows = await ffa_standings(t)
    top = [r["user_id"] for r in rows[:3]]
    await fetch("""UPDATE tournaments SET status='finished', finished_at=COALESCE(finished_at, NOW()), winner_id=$2, runner_up_id=$3, third_id=$4
                   WHERE id=$1""", t["id"], top[0] if top else None, top[1] if len(top) > 1 else None, top[2] if len(top) > 2 else None)
    await fetch("UPDATE tournament_players SET status='playing' WHERE tournament_id=$1 AND status='champion'", t["id"])
    if top:
        await fetch("UPDATE tournament_players SET status='champion' WHERE tournament_id=$1 AND user_id=$2", t["id"], top[0])
    if quiet:
        return
    medals = ["🏆 You won", "🥈 Runner-up in", "🥉 Third place in"]
    for r in rows:
        title = f"{medals[r['rank'] - 1]} {t['name']}!" if r["rank"] <= 3 else f"{t['name']} is over: you finished #{r['rank']}"
        await _tnotify(r["user_id"], "tournament", title, f"{r['points']} points. GG!", t["id"], f"t{t['id']}-place")


def _ffa_needed(n: int) -> int:
    """Confirmations needed (the reporter counts as one): both players in a 2-player FFA, otherwise half, at least 2."""
    return max(2, -(-n // 2))


async def _ffa_out(t: dict, uid) -> dict:
    ms = [dict(r) for r in await fetch("SELECT * FROM tournament_ffa_matches WHERE tournament_id=$1 ORDER BY round", t["id"])]
    guild = t.get("guild_id")
    names = await people(list({u for m in ms for u in list(m["players"]) + list(m.get("dnf") or [])}))
    out = []
    for m in ms:
        pl = json_obj_safe(m["placements"]) if m["placements"] else {}
        order = sorted(pl, key=lambda u: int(pl[u])) if pl else []
        out.append({"id": m["id"], "round": m["round"], "map": m["map"], "status": m["status"], "note": m["note"],
                    "players": [{**names.get(u, {}), "me": u == uid, "ready": u in m["ready_ids"]} for u in m["players"]],
                    "ready_count": len(set(m["ready_ids"]) & set(m["players"])),
                    "results": [{**names.get(u, {}), "me": u == uid, "place": int(pl[u]), "points": _ffa_points(t, int(pl[u])),
                                 "civ": (json_obj_safe(m["civs"]) if m.get("civs") else {}).get(u)} for u in order],
                    "reported_by": names.get(m["reported_by"]) if m["reported_by"] else None,
                    "confirmations": len(m["confirmations"]), "needed": _ffa_needed(len(m["players"])),
                    "civ_phase": m.get("civ_phase") or "done",
                    "claims": [{**names.get(u, {}), "place": int(pl_), "me": u == uid}
                               for u, pl_ in sorted(json_obj_safe(m.get("claims")).items(), key=lambda kv: int(kv[1])) if u in m["players"]],
                    "my_place": int(json_obj_safe(m.get("claims")).get(uid) or 0) if uid else 0,
                    "dnf": [names.get(u, {}) for u in (m.get("dnf") or [])],
                    "thread_url": f"https://discord.com/channels/{guild}/{m['thread_id']}" if guild and m.get("thread_id") else None,
                    "bans_done": len(json_obj_safe(m.get("bans"))), "picks_done": len(json_obj_safe(m.get("picks"))),
                    "my_ban": json_obj_safe(m.get("bans")).get(uid) if uid else None,
                    "my_pick": json_obj_safe(m.get("picks")).get(uid) if uid else None,
                    "banned": sorted(set(json_obj_safe(m.get("bans")).values())) if (m.get("civ_phase") or "done") != "ban" else [],
                    "revealed": [{**names.get(u, {}), "civ": c, "me": u == uid} for u, c in json_obj_safe(m.get("picks")).items()]
                                if (m.get("civ_phase") or "done") == "done" else [],
                    "locked": [names.get(u, {}).get("username") for u in (json_obj_safe(m.get("bans")) if m.get("civ_phase") == "ban" else json_obj_safe(m.get("picks")))],
                    "me_in": bool(uid and uid in m["players"]), "me_ready": bool(uid and uid in m["ready_ids"]),
                    "me_confirmed": bool(uid and uid in m["confirmations"]), "me_disputed": bool(uid and uid in m["disputes"])})
    standings = await ffa_standings(t)
    sn = await people([s["user_id"] for s in standings])
    return {"matches": out, "points": list(t.get("ffa_points") or []), "civ_list": FFA_CIVS,
            "unique_civs": bool(t.get("ffa_unique_civs")), "civ_bans": bool(t.get("ffa_civ_bans")),
            "standings": [{**sn.get(s["user_id"], {}), "me": s["user_id"] == uid,
                           **{k: s[k] for k in ("rank", "points", "played", "wins", "podiums", "avg_place", "status")}} for s in standings]}


async def _ffa_match(tid: int, mid: int) -> dict:
    rows = await fetch("SELECT * FROM tournament_ffa_matches WHERE tournament_id=$1 AND id=$2", tid, mid)
    if not rows:
        raise HTTPException(status_code=404, detail="Match not found.")
    return dict(rows[0])


def _parse_civs(m: dict, civs) -> dict:
    out = {}
    for k, v in (civs or {}).items():
        u, c = from_public_id(str(k)), canonical_civ(v)
        if u in m["players"] and c in CIV_NAMES:
            out[u] = c
    return out


def _parse_order(m: dict, order) -> dict:
    ids = [from_public_id(str(x)) for x in (order or [])]
    if sorted(ids) != sorted(m["players"]) or len(set(ids)) != len(ids):
        raise HTTPException(status_code=400, detail="Put every player in exactly one place.")
    return {u: i for i, u in enumerate(ids, 1)}


async def ffa_civ_action(t: dict, mid: int, uid: str, action: str, civ: str) -> str:
    """Ban or pick a civ in an FFA lobby. Choices stay hidden until every player has
    made theirs, then they're revealed together. The Discord bot applies the same rules."""
    civ = canonical_civ(civ)
    if civ not in FFA_CIVS:
        raise HTTPException(status_code=400, detail="Pick a civilization from the list.")
    if not pool:
        raise HTTPException(status_code=503, detail="Database unavailable.")
    async with pool.acquire() as conn:
        async with conn.transaction():
            m = await conn.fetchrow("SELECT * FROM tournament_ffa_matches WHERE id=$1 FOR UPDATE", mid)
            if not m or uid not in m["players"]:
                raise HTTPException(status_code=403, detail="You're not in this lobby.")
            if m["status"] not in ("ready", "starting", "playing") or m["civ_phase"] not in ("ban", "pick"):
                raise HTTPException(status_code=400, detail="Civ selection is over for this lobby.")
            bans, picks = json_obj_safe(m["bans"]), json_obj_safe(m["picks"])
            n = len(m["players"])
            if action == "ban":
                if m["civ_phase"] != "ban":
                    raise HTTPException(status_code=400, detail="The ban phase is over: pick your civ now.")
                if uid in bans:
                    raise HTTPException(status_code=400, detail="You've already banned a civ.")
                bans[uid] = civ
                phase = "pick" if len(bans) >= n else "ban"
                await conn.execute("UPDATE tournament_ffa_matches SET bans=$2, civ_phase=$3, updated_at=NOW() WHERE id=$1",
                                   mid, json.dumps(bans), phase)
                return "Ban locked in. Bans are revealed when everyone has banned." if phase == "ban" else "Ban locked in. All bans are in: pick your civ now."
            if action != "pick":
                raise HTTPException(status_code=400, detail="Unknown action.")
            if m["civ_phase"] != "pick":
                raise HTTPException(status_code=400, detail="Bans aren't finished yet.")
            if uid in picks:
                raise HTTPException(status_code=400, detail="Your civ is already locked in.")
            if civ in bans.values():
                raise HTTPException(status_code=400, detail=f"{civ} is banned in this lobby.")
            if t.get("ffa_unique_civs") and civ in picks.values():
                raise HTTPException(status_code=400, detail=f"Someone has already picked {civ}. Choose another civ.")
            picks[uid] = civ
            done = len(picks) >= n
            await conn.execute("""UPDATE tournament_ffa_matches SET picks=$2, civ_phase=$3,
                                  civs=CASE WHEN $3='done' THEN $2::jsonb ELSE civs END, updated_at=NOW() WHERE id=$1""",
                               mid, json.dumps(picks), "done" if done else "pick")
            return "Civ locked in. Everyone's civs are revealed when all players have picked." if not done else "Civ locked in. All civs are revealed!"


async def ffa_claim_place(t: dict, mid: int, uid: str, place: int) -> str:
    """A player takes (or changes, or clears with place 0) their own finishing place.
    When every player has a place, the lobby waits for an admin to confirm.
    The Discord bot applies the same rules."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            m = await conn.fetchrow("SELECT * FROM tournament_ffa_matches WHERE id=$1 FOR UPDATE", mid)
            if not m or uid not in m["players"]:
                raise HTTPException(status_code=403, detail="You're not in this lobby.")
            if m["status"] not in ("playing", "reported") or m["civ_phase"] in ("ban", "pick"):
                raise HTTPException(status_code=400, detail="Places can be reported once everyone is ready and civs are revealed.")
            claims = {u: int(p) for u, p in json_obj_safe(m["claims"]).items() if u in m["players"]}
            n = len(m["players"])
            if place == 0:
                claims.pop(uid, None)
            else:
                if not 1 <= place <= n:
                    raise HTTPException(status_code=400, detail=f"Pick a place from 1 to {n}.")
                taken = next((u for u, p in claims.items() if p == place and u != uid), None)
                if taken:
                    raise HTTPException(status_code=400, detail=f"#{place} is already taken. Pick another place.")
                claims[uid] = place
            full = len(claims) == n
            await conn.execute("""UPDATE tournament_ffa_matches SET claims=$2, status=$3, placements=CASE WHEN $4 THEN $2::jsonb ELSE NULL END,
                                  updated_at=NOW() WHERE id=$1""", mid, json.dumps(claims), "reported" if full else "playing", full)
    if full:
        for a in ADMIN_IDS:
            await _tnotify(a, "tournament", f"🏁 All places are in: {t['name']}", "Confirm the placements (or change them) on the tournament page.",
                           t["id"], f"ffa{mid}-claims-{int(time.time())}")
        return "Place saved. Everyone has reported: an admin will confirm the result."
    return "Place cleared." if place == 0 else f"You're #{place}. Waiting for the others."


async def ffa_remove_player(t: dict, mid: int, uid: str):
    """Take a player out of a lobby (AFK). They 'did not play' this round (0 points);
    the others carry on straight away."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            m = await conn.fetchrow("SELECT * FROM tournament_ffa_matches WHERE id=$1 FOR UPDATE", mid)
            if not m or uid not in m["players"]:
                raise HTTPException(status_code=400, detail="That player isn't in this lobby.")
            if m["status"] == "done":
                raise HTTPException(status_code=400, detail="This lobby is already finished: change the placements instead.")
            players = [u for u in m["players"] if u != uid]
            drop = lambda d: {k: v for k, v in json_obj_safe(d).items() if k != uid}
            bans, picks, claims = drop(m["bans"]), drop(m["picks"]), drop(m["claims"])
            phase = m["civ_phase"]
            if phase == "ban" and players and len(bans) >= len(players):
                phase = "pick"
            if phase == "pick" and players and len(picks) >= len(players):
                phase = "done"
            claims = {k: v for k, v in claims.items() if int(v) <= len(players)}
            status = m["status"]
            if status in ("playing", "reported"):
                status = "reported" if players and len(claims) == len(players) and len(set(claims.values())) == len(players) else "playing"
            await conn.execute("""UPDATE tournament_ffa_matches SET players=$2, ready_ids=array_remove(ready_ids,$3), bans=$4, picks=$5,
                                  claims=$6, civ_phase=$7, civs=CASE WHEN $7='done' THEN $5::jsonb ELSE civs END, status=$8,
                                  placements=CASE WHEN $8='reported' THEN $6::jsonb ELSE NULL END,
                                  dnf=array_append(dnf,$3), updated_at=NOW() WHERE id=$1""",
                               mid, players, uid, json.dumps(bans), json.dumps(picks), json.dumps(claims), phase, status)
    await _tnotify(uid, "tournament", f"You were removed from the lobby in {t['name']}", "An admin removed you from this round (did not play).",
                   t["id"], f"ffa{mid}-dnf-{uid}")


@app.post("/api/tournaments/{tid}/ffa-place")
async def api_ffa_place(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    t = await _tournament_or_404(tid)
    return {"message": await ffa_claim_place(t, int(b.get("match_id") or 0), user["uid"], int(b.get("place") or 0))}


@app.post("/api/tournaments/{tid}/ffa-civ")
async def api_ffa_civ(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    t = await _tournament_or_404(tid)
    return {"message": await ffa_civ_action(t, int(b.get("match_id") or 0), user["uid"], str(b.get("action") or ""), str(b.get("civ") or ""))}


@app.post("/api/tournaments/{tid}/ffa-ready")
async def api_ffa_ready(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    m = await _ffa_match(tid, int(b.get("match_id") or 0))
    if user["uid"] not in m["players"] or m["status"] != "ready":
        raise HTTPException(status_code=400, detail="This lobby isn't waiting for you right now.")
    if b.get("ready", True) and m.get("civ_phase") in ("ban", "pick") and user["uid"] not in json_obj_safe(m.get("picks")):
        raise HTTPException(status_code=400, detail="Lock in your civ first, then press I'm ready.")
    if b.get("ready", True):
        await fetch("UPDATE tournament_ffa_matches SET ready_ids=array_append(array_remove(ready_ids,$2),$2), updated_at=NOW() WHERE id=$1 AND status='ready'", m["id"], user["uid"])
    else:
        await fetch("UPDATE tournament_ffa_matches SET ready_ids=array_remove(ready_ids,$2), updated_at=NOW() WHERE id=$1", m["id"], user["uid"])
    return {"ok": True}


@app.post("/api/tournaments/{tid}/ffa-report")
async def api_ffa_report(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        m = await _ffa_match(tid, int(b.get("match_id") or 0))
        if user["uid"] not in m["players"]:
            raise HTTPException(status_code=403, detail="Only players in this match can report the result.")
        raise HTTPException(status_code=400, detail="Report your own place instead: pick your finishing position on the tournament page.")
        if m["status"] not in ("playing", "reported"):
            raise HTTPException(status_code=400, detail="This match can't be reported right now.")
        if m.get("civ_phase") in ("ban", "pick"):
            raise HTTPException(status_code=400, detail="Finish civ selection first (or ask an admin to end it).")
        pl = _parse_order(m, b.get("order"))
        civs = json_obj_safe(m["picks"]) or _parse_civs(m, b.get("civs"))
        await fetch("""UPDATE tournament_ffa_matches SET status='reported', placements=$2, reported_by=$3, confirmations=$4, disputes='{}',
                       civs=$5, updated_at=NOW() WHERE id=$1""", m["id"], json.dumps(pl), user["uid"], [user["uid"]], json.dumps(civs))
        me = (await people([user["uid"]]))[user["uid"]]["username"]
        for u in m["players"]:
            if u != user["uid"]:
                await _tnotify(u, "tournament", f"🏁 {me} reported the placements", "Please confirm or dispute them on the tournament page.",
                               tid, f"ffa{m['id']}-report-{int(time.time())}")
        if _ffa_needed(len(m["players"])) <= 1:
            await _ffa_finalize(t, m["id"], pl)
        return {"ok": True}


@app.post("/api/tournaments/{tid}/ffa-confirm")
async def api_ffa_confirm(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        m = await _ffa_match(tid, int(b.get("match_id") or 0))
        uid = user["uid"]
        if uid not in m["players"] or m["status"] != "reported":
            raise HTTPException(status_code=400, detail="There's nothing to confirm right now.")
        if b.get("agree"):
            confs = list(dict.fromkeys(list(m["confirmations"]) + [uid]))
            await fetch("UPDATE tournament_ffa_matches SET confirmations=$2, updated_at=NOW() WHERE id=$1", m["id"], confs)
            if len(confs) >= _ffa_needed(len(m["players"])) and not m["disputes"]:
                await _ffa_finalize(t, m["id"], json_obj_safe(m["placements"]), note="Confirmed by players")
            return {"ok": True}
        await fetch("UPDATE tournament_ffa_matches SET status='disputed', disputes=array_append(disputes,$2), updated_at=NOW() WHERE id=$1", m["id"], uid)
        for a in ADMIN_IDS:
            await _tnotify(a, "tournament", f"⚠️ FFA result disputed in {t['name']}", "An admin needs to set the placements.", tid, f"ffa{m['id']}-dispute")
        return {"ok": True}


@app.post("/api/tournaments/{tid}/team-ready")
async def api_team_ready(request: Request, tid: int):
    user = require_login(request)
    require_same_site(request)
    b = await request.json()
    uid, ready = user["uid"], bool(b.get("ready", True))
    rows = await fetch("SELECT * FROM tournament_team_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
    if not rows or uid not in rows[0]["team1"] + rows[0]["team2"]:
        raise HTTPException(status_code=404, detail="That isn't your match.")
    if rows[0]["status"] == "scheduled":
        raise HTTPException(status_code=400, detail="This round hasn't opened yet. You'll get a notification when it does.")
    if rows[0]["status"] != "ready":
        raise HTTPException(status_code=400, detail="This match isn't waiting for players right now.")
    if ready:
        await fetch("""UPDATE tournament_team_matches SET ready_ids = array_append(array_remove(ready_ids, $2), $2), updated_at=NOW()
                       WHERE id=$1 AND status='ready'""", rows[0]["id"], uid)
    else:
        await fetch("UPDATE tournament_team_matches SET ready_ids = array_remove(ready_ids, $2), updated_at=NOW() WHERE id=$1",
                    rows[0]["id"], uid)
    return {"ok": True}


@app.post("/api/tournaments/{tid}/admin")
async def api_tournament_admin(request: Request, tid: int):
    admin = require_admin(request)
    require_same_site(request)
    b = await request.json()
    action = b.get("action")
    async with _tournament_lock:
        t = await _tournament_or_404(tid)
        await _log_admin(tid, admin["uid"], action or "?", {k: v for k, v in b.items() if k != "action"})
        if action == "delete":
            if " ".join(str(b.get("confirm_name") or "").split()).lower() != " ".join(t["name"].split()).lower():
                raise HTTPException(status_code=400, detail="Type the tournament's exact name to delete it.")
            await fetch("DELETE FROM member_notifications WHERE link=$1", f"/tournament/{tid}")
            removed = 0
            if b.get("delete_games"):
                ids = [r["aoe_match_id"] for r in await fetch("""
                    SELECT g.aoe_match_id FROM tournament_games g JOIN tournament_matches m ON m.id=g.tmatch_id
                    WHERE m.tournament_id=$1 AND g.aoe_match_id IS NOT NULL
                    UNION SELECT aoe_match_id FROM tournament_team_matches WHERE tournament_id=$1 AND aoe_match_id IS NOT NULL
                """, tid)]
                if ids:
                    removed = await fetchval("""WITH d AS (DELETE FROM aoe_matches WHERE id = ANY($1::int[])
                                                AND COALESCE((to_jsonb(aoe_matches)->>'is_tournament')::boolean, FALSE) RETURNING 1)
                                                SELECT COUNT(*) FROM d""", ids, default=0)
                _match_cache["rows"] = None
            await fetch("DELETE FROM tournaments WHERE id=$1", tid)
            return {"message": "Tournament deleted" + (f", along with its {removed} game{'s' if removed != 1 else ''} in match history." if b.get("delete_games") else "."), "deleted": True}
        if action == "open_round":
            return {"message": await _admin_open_round(t)}
        if action == "set_schedule":
            return {"message": await _save_schedule(t, b)}
        if t.get("format") == "ffa" and action in ("ffa_remove", "ffa_start_now"):
            m = await _ffa_match(tid, int(b.get("match_id") or 0))
            if action == "ffa_remove":
                await ffa_remove_player(t, m["id"], from_public_id(str(b.get("user") or "")))
                return {"message": "Player removed from this lobby. The others carry on."}
            if m["status"] != "ready":
                raise HTTPException(status_code=400, detail="This lobby has already started.")
            missing = [u for u in m["players"] if u not in m["ready_ids"]]
            if len(missing) == len(m["players"]):
                raise HTTPException(status_code=400, detail="Nobody is ready yet.")
            for u in missing:
                await ffa_remove_player(t, m["id"], u)
            return {"message": f"Starting with the ready players. Removed {len(missing)} player{'s' if len(missing) != 1 else ''} who {'weren' if len(missing) != 1 else 'wasn'}'t ready."}
        if t.get("format") == "ffa" and action in ("ffa_result", "ffa_approve", "ffa_civ_end"):
            m = await _ffa_match(tid, int(b.get("match_id") or 0))
            if action == "ffa_civ_end":
                if m["civ_phase"] == "ban":
                    await fetch("UPDATE tournament_ffa_matches SET civ_phase='pick', updated_at=NOW() WHERE id=$1", m["id"])
                    return {"message": "Bans revealed. Players can pick their civs now."}
                if m["civ_phase"] == "pick":
                    await fetch("UPDATE tournament_ffa_matches SET civ_phase='done', civs=picks, updated_at=NOW() WHERE id=$1", m["id"])
                    return {"message": "Civ selection ended. Civs picked so far are revealed."}
                raise HTTPException(status_code=400, detail="Civ selection is already over.")
            if action == "ffa_approve":
                if m["status"] not in ("reported", "disputed") or not m["placements"]:
                    raise HTTPException(status_code=400, detail="There's no reported result to approve.")
                await _ffa_finalize(t, m["id"], json_obj_safe(m["placements"]), note="Approved by an admin")
                return {"message": "Result approved."}
            if m["status"] in ("ready", "starting"):
                await fetch("UPDATE tournament_ffa_matches SET status='playing' WHERE id=$1", m["id"])
            pl = _parse_order(m, b.get("order"))
            if b.get("civs"):
                await fetch("UPDATE tournament_ffa_matches SET civs=$2 WHERE id=$1", m["id"], json.dumps(_parse_civs(m, b.get("civs"))))
            await _ffa_finalize(t, m["id"], pl, note="Corrected by an admin" if m["status"] == "done" else "Set by an admin")
            return {"message": "Placements saved. Standings are updated."}
        if t.get("format") == "random3v3" and action in ("team_result", "substitute", "regenerate_round", "remove_player",
                                                                  "lock", "unlock", "reshuffle", "replace", "standin", "swap"):
            b["_by"] = admin["uid"]
            return await _random_admin(t, action, b)
        if action == "start":
            if t["status"] not in ("signup", "checkin"):
                raise HTTPException(status_code=400, detail="This tournament has already started.")
            if t["status"] == "signup":
                # starting early: everyone signed up counts as checked in
                await fetch("UPDATE tournament_players SET checked_in_at=COALESCE(checked_in_at, NOW()) WHERE tournament_id=$1 AND status IN ('registered','waitlist')", tid)
            return {"message": await _start_tournament(t)}
        if action == "open_checkin":
            if t.get("roster_locked_at"):
                raise HTTPException(status_code=400, detail="The roster is locked, so there's no check-in.")
            if t["status"] != "signup":
                raise HTTPException(status_code=400, detail="Check-in is already open or over.")
            await fetch("UPDATE tournaments SET status='checkin' WHERE id=$1", tid)
            return {"message": "Check-in is open."}
        if action == "cancel":
            if t["status"] in ("finished", "cancelled"):
                raise HTTPException(status_code=400, detail="This tournament is already over.")
            await fetch("UPDATE tournaments SET status='cancelled', finished_at=NOW() WHERE id=$1", tid)
            await fetch("UPDATE tournament_games SET status='void' WHERE status='playing' AND tmatch_id IN (SELECT id FROM tournament_matches WHERE tournament_id=$1)", tid)
            return {"message": "Tournament cancelled."}
        if action == "set_seeds":
            if t["status"] not in ("signup", "checkin") or t.get("format") in ("random3v3", "ffa"):
                raise HTTPException(status_code=400, detail="Seeds can be set before a 1v1 Cup or Team Cup starts.")
            for key, val in (b.get("seeds") or {}).items():
                n = _clean_int(val, 1, 999, None) if str(val).strip() else None
                if is_team_fmt(t):
                    await fetch("UPDATE tournament_teams SET manual_seed=$3 WHERE id=$1 AND tournament_id=$2", int(str(key).lstrip("T")), tid, n)
                else:
                    await fetch("UPDATE tournament_players SET manual_seed=$3 WHERE tournament_id=$1 AND user_id=$2", tid, from_public_id(str(key)), n)
            return {"message": "Seeds saved. Set the tournament's seeding to Manual for them to be used."}
        if action == "team_swap":
            if not is_team_fmt(t) or t["status"] not in ("signup", "checkin", "live"):
                raise HTTPException(status_code=400, detail="Members can be replaced in a Team Cup that hasn't finished.")
            return {"message": await _team_swap(t, int(str(b.get("team") or "0").lstrip("T") or 0),
                                                from_public_id(str(b.get("out_user") or "")), from_public_id(str(b.get("in_user") or "")))}
        if action == "set_winner":
            m = await fetch("SELECT * FROM tournament_matches WHERE tournament_id=$1 AND id=$2", tid, int(b.get("match_id") or 0))
            win = str(b.get("winner") or "") if is_team_fmt(t) else from_public_id(str(b.get("winner") or ""))
            if m and m[0]["status"] == "done" and win in (m[0]["p1_id"], m[0]["p2_id"]):
                return {"message": await _correct_bracket(t, dict(m[0]), win)}
            if not m or win not in (m[0]["p1_id"], m[0]["p2_id"]):
                raise HTTPException(status_code=400, detail="Pick one of the two sides in this match.")
            for g in await fetch("SELECT id, aoe_match_id FROM tournament_games WHERE tmatch_id=$1 AND status='playing'", m[0]["id"]):
                await _close_live_match(admin["uid"], g["aoe_match_id"])       # the game being played is closed in Discord
                await fetch("UPDATE tournament_games SET status='void' WHERE id=$1", g["id"])
            await _finish_match(m[0]["id"], win, t, note="Decided by an admin")
            return {"message": "Winner set. If a game was being played, its Discord match is being closed."}
        if action == "remove_player":
            uid = str(b.get("user") or "") if is_team_fmt(t) else from_public_id(str(b.get("user") or ""))
            if t["status"] in ("signup", "checkin"):
                if is_team_fmt(t):
                    await fetch("UPDATE tournament_teams SET status='withdrawn' WHERE id=$1 AND tournament_id=$2", int(uid[1:]), tid)
                    await _promote_waitlist_team(t)
                    return {"message": "Team removed."}
                await fetch("UPDATE tournament_players SET status='withdrawn' WHERE tournament_id=$1 AND user_id=$2", tid, uid)
                return {"message": "Player removed."}
            if t.get("format") == "ffa":
                await fetch("UPDATE tournament_players SET status='removed' WHERE tournament_id=$1 AND user_id=$2", tid, uid)
                return {"message": "Player removed from the remaining rounds. Place them last in any unfinished lobby."}
            m = await fetch("""
                SELECT * FROM tournament_matches WHERE tournament_id=$1 AND status <> 'done' AND $2 IN (p1_id, p2_id)
                  AND p1_id IS NOT NULL AND p2_id IS NOT NULL LIMIT 1
            """, tid, uid)
            if not m:
                raise HTTPException(status_code=400, detail="That player has no match waiting to be played.")
            other = m[0]["p2_id"] if uid == m[0]["p1_id"] else m[0]["p1_id"]
            await _finish_match(m[0]["id"], other, t, note="Forfeit")
            return {"message": "Player removed; their opponent advances."}
    raise HTTPException(status_code=400, detail="Unknown action.")


@app.get("/api/me/tournaments")
async def api_my_tournaments(request: Request):
    """A member's own tournament record: separate from queue stats."""
    user = require_login(request)
    uid = user["uid"]
    empty = {"summary": {"tournaments": 0, "titles": 0, "podiums": 0, "wins": 0, "losses": 0, "ffa_rounds": 0, "ffa_firsts": 0},
             "tournaments": [], "upcoming": [], "games": []}
    if not await fetchval("SELECT to_regclass('tournaments') IS NOT NULL", default=False):
        return empty
    entries = {}
    for r in await fetch("""SELECT t.*, p.status AS my_status FROM tournaments t JOIN tournament_players p ON p.tournament_id=t.id
                            WHERE p.user_id=$1 AND p.status NOT IN ('withdrawn')""", uid):
        entries[r["id"]] = (dict(r), uid, None)
    for r in await fetch("""SELECT t.*, tt.id AS team_id, tt.name AS team_name, tt.status AS my_status FROM tournaments t
                            JOIN tournament_teams tt ON tt.tournament_id=t.id JOIN tournament_team_members m ON m.team_id=tt.id
                            WHERE m.user_id=$1 AND m.status='accepted' AND tt.status NOT IN ('withdrawn')""", uid):
        entries[r["id"]] = (dict(r), f"T{r['team_id']}", r["team_name"])
    s = dict(empty["summary"])
    out, upcoming, games = [], [], []
    for tid, (t, ent, team_name) in sorted(entries.items(), key=lambda kv: kv[1][0]["starts_at"], reverse=True):
        base = {"id": tid, "name": t["name"], "format": t["format"], "mode": t["mode"], "status": t["status"],
                "starts_at": t["starts_at"], "finished_at": t["finished_at"], "team": team_name}
        if t["status"] in ("signup", "checkin"):
            upcoming.append(base); continue
        if t["status"] == "cancelled" or t["my_status"] in ("no_show",):
            continue
        s["tournaments"] += 1
        place, label, w, l = None, "", 0, 0
        if t["format"] in ("single", "teamcup"):
            for g in await fetch("""SELECT g.winner_id, g.game_no, g.aoe_match_id, g.created_at, m.round_name, m.p1_id, m.p2_id
                                    FROM tournament_games g JOIN tournament_matches m ON m.id=g.tmatch_id
                                    WHERE m.tournament_id=$1 AND g.status='done' AND $2 IN (m.p1_id, m.p2_id) ORDER BY g.id""", tid, ent):
                won = g["winner_id"] == ent
                w += won; l += not won
                games.append({"tournament_id": tid, "tournament": t["name"], "label": f"{g['round_name']} · game {g['game_no']}",
                              "result": "W" if won else "L", "aoe_match_id": g["aoe_match_id"], "at": g["created_at"]})
            if t["winner_id"] == ent:
                place, label = 1, "Champion"
            elif t["runner_up_id"] == ent:
                place, label = 2, "Runner-up"
            else:
                last = await fetch("""SELECT round_name, round FROM tournament_matches WHERE tournament_id=$1 AND $2 IN (p1_id, p2_id)
                                      AND winner_id IS NOT NULL AND winner_id <> $2 ORDER BY round DESC LIMIT 1""", tid, ent)
                rounds_total = await fetchval("SELECT MAX(round) FROM tournament_matches WHERE tournament_id=$1", tid, default=0)
                if last:
                    label = f"Out in the {last[0]['round_name']}"
                    if rounds_total and last[0]["round"] == rounds_total - 1:
                        place = 3          # semifinalists share 3rd
                elif t["status"] == "live":
                    label = "Still in"
        elif t["format"] == "random3v3":
            st = next((r for r in await random_standings(t) if r["user_id"] == uid), None)
            if st:
                place, w, l = st["rank"], st["wins"], st["losses"]
                label = f"#{st['rank']} · {st['points']:g} pts"
            for m in await fetch("""SELECT round, match_no, team1, team2, winner_team, aoe_match_id, finished_at FROM tournament_team_matches
                                    WHERE tournament_id=$1 AND status='done' AND $2 = ANY(team1 || team2) ORDER BY round""", tid, uid):
                won = (uid in m["team1"]) == (m["winner_team"] == 1)
                games.append({"tournament_id": tid, "tournament": t["name"], "label": f"Round {m['round']} · match {m['match_no']}",
                              "result": "W" if won else "L", "aoe_match_id": m["aoe_match_id"], "at": m["finished_at"]})
        elif t["format"] == "ffa":
            st = next((r for r in await ffa_standings(t) if r["user_id"] == uid), None)
            if st:
                place = st["rank"]; label = f"#{st['rank']} · {st['points']} pts"
                s["ffa_rounds"] += st["played"]; s["ffa_firsts"] += st["wins"]
            for m in await fetch("SELECT round, placements, finished_at FROM tournament_ffa_matches WHERE tournament_id=$1 AND status='done' AND $2 = ANY(players) ORDER BY round", tid, uid):
                pl = json_obj_safe(m["placements"]).get(uid)
                if pl:
                    games.append({"tournament_id": tid, "tournament": t["name"], "label": f"FFA round {m['round']}",
                                  "result": f"#{pl}", "aoe_match_id": None, "at": m["finished_at"]})
        if t["status"] == "live" and place and t["format"] in ("random3v3", "ffa"):
            label += " (so far)"
        s["wins"] += w; s["losses"] += l
        if t["status"] == "finished" and place == 1:
            s["titles"] += 1
        if t["status"] == "finished" and place and place <= 3:
            s["podiums"] += 1
        out.append({**base, "place": place, "label": label, "wins": w, "losses": l})
    games.sort(key=lambda g: g["at"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {"summary": s, "tournaments": out, "upcoming": upcoming, "games": games[:30]}


@app.get("/api/me/dm-settings")
async def api_dm_settings(request: Request):
    user = require_login(request)
    on = await fetchval("SELECT match_ready FROM member_dm_settings WHERE user_id=$1", user["uid"], default=None)
    return {"match_ready": True if on is None else bool(on)}


@app.post("/api/me/dm-settings")
async def api_set_dm_settings(request: Request):
    """Turn the bot's "Your match is ready" DM on or off for this member."""
    user = require_login(request)
    require_same_site(request)
    body = await request.json()
    on = bool(body.get("match_ready"))
    await fetch("""
        INSERT INTO member_dm_settings (user_id, match_ready, updated_at) VALUES ($1, $2, NOW())
        ON CONFLICT (user_id) DO UPDATE SET match_ready=$2, updated_at=NOW()
    """, user["uid"], on)
    return {"ok": True, "match_ready": on}


@app.post("/api/me/privacy")
async def api_privacy(request: Request):
    user = require_login(request)
    require_same_site(request)
    body = await request.json()
    hidden = bool(body.get("hidden"))
    await fetch("""
        INSERT INTO website_member_settings (user_id, hidden, updated_at) VALUES ($1, $2, NOW())
        ON CONFLICT (user_id) DO UPDATE SET hidden=$2, updated_at=NOW()
    """, user["uid"], hidden)
    await refresh_hidden()
    return {"ok": True, "hidden": hidden}


# ---------------------------------------------------------------------------
# Pages
# Pages are served with link-preview tags filled in: %%SITE_URL%% becomes the
# site's address, and player pages get the player's name and record.
# ---------------------------------------------------------------------------
app.mount("/static", StaticFiles(directory="static"), name="static")

SITE_URL = os.getenv("SITE_URL", "").rstrip("/")
_page_cache: dict = {}

PAGES = {
    "/": "index.html",
    "/about": "about.html",
    "/civs": "civs.html",
    "/community": "community.html",
    "/leaderboard": "leaderboard.html",
    "/matches": "matches.html",
    "/voice-activity": "voice-activity.html",
    "/privacy": "privacy.html",
    "/tournament": "tournament.html",
    "/tournament/new": "tournament_new.html",
    "/contact": "contact.html",
    "/login": "login.html",
    "/account": "account.html",
    "/dashboard": "dashboard.html",
    "/stats": "stats.html",
    "/settings": "settings.html",
    "/queue": "queue.html",
    "/my-tournaments": "my_tournaments.html",
    "/start": "start.html",
}


def site_url(request: Request) -> str:
    if SITE_URL:
        return SITE_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc)).split(",")[0].strip()
    return f"{proto}://{host}"


def _template(filename: str) -> str:
    path = f"static/{filename}"
    mtime = os.path.getmtime(path)
    cached = _page_cache.get(path)
    if not cached or cached[0] != mtime:
        with open(path, encoding="utf-8") as fh:
            cached = (mtime, fh.read())
        _page_cache[path] = cached
    return cached[1]


CC_LOADER = ('<div id="ccLoader" role="status" aria-label="Loading"><div class="cc-load">'
             '<svg viewBox="0 0 80 80" class="cc-cheese" aria-hidden="true"><path d="M8 38 L72 16 V52 a6 6 0 0 1-6 6 H14 a6 6 0 0 1-6-6 Z" fill="#f0b82f"/>'
             '<path d="M8 38 L72 16 V27 L8 49 Z" fill="#ffda70"/><circle cx="24" cy="50" r="4.5" fill="#c98713"/><circle cx="43" cy="46" r="3.2" fill="#c98713"/>'
             '<circle cx="58" cy="43" r="4" fill="#c98713"/><circle cx="34" cy="31" r="2.6" fill="#e0a62a"/><circle cx="55" cy="26" r="2.2" fill="#e0a62a"/></svg>'
             '<span>Loading…</span></div></div>')


def render_page(filename: str, request: Request, **values) -> HTMLResponse:
    text = _template(filename).replace("%%SITE_URL%%", html.escape(site_url(request), quote=True))
    for key, value in values.items():
        text = text.replace(f"%%{key}%%", html.escape(str(value), quote=True))
    if 'id="ccLoader"' not in text:               # the page-load cheese: covers the page until it has loaded
        text = re.sub(r"(<body[^>]*>)", lambda mo: mo.group(1) + CC_LOADER, text, count=1)
    return HTMLResponse(text)


def _page_route(filename: str):
    async def page(request: Request):
        return render_page(filename, request)
    return page


for _path, _file in PAGES.items():
    app.add_api_route(_path, _page_route(_file), methods=["GET"], include_in_schema=False)


@app.get("/tournament/{tid}/edit", include_in_schema=False)
async def tournament_edit_page(request: Request, tid: str):
    """The create form in edit mode (the page reads the tournament id from the address)."""
    if not tid.isdigit():
        raise HTTPException(status_code=404)
    return render_page("tournament_new.html", request)


@app.get("/tournament/{tid}", include_in_schema=False)
async def tournament_page(request: Request, tid: str):
    if not tid.isdigit():
        raise HTTPException(status_code=404)
    title, desc = "Tournament — The Cheese Club", "A Cheese Club tournament: sign up, check in and follow the bracket live."
    try:
        t = await _tournament_or_404(int(tid))
        title = f"{t['name']} — The Cheese Club"
        desc = {"signup": "Sign-ups are open.", "checkin": "Check-in is open.", "live": "Live now: follow the bracket.",
                "finished": "Final results and bracket.", "cancelled": "This tournament was cancelled."}.get(t["status"], desc)
        desc = f"{t['mode']} tournament · {desc}"
    except Exception:
        pass
    return render_page("tournament_detail.html", request, OG_TITLE=title, OG_DESCRIPTION=desc, OG_PATH=f"/tournament/{tid}")


@app.get("/signup", include_in_schema=False)
async def signup_redirect():
    # Signing up happens the first time someone logs in with Discord.
    return RedirectResponse("/login", status_code=301)


@app.get("/player/{player_id}", include_in_schema=False)
async def player_page(player_id: str, request: Request):
    title, description = "Player profile — The Cheese Club", "Community match record, civilizations and achievements."
    user_id = from_public_id(player_id)
    if user_id and user_id not in HIDDEN_IDS and pool is not None:
        try:
            info = await people([user_id])
            name = info[user_id]["username"]
            totals = await fetch("""
                SELECT COALESCE(SUM(wins),0)::int AS wins, COALESCE(SUM(losses),0)::int AS losses
                FROM aoe_queue_stats WHERE user_id=$1
            """, user_id)
            ins = compute_insights(user_id, await load_club_matches())
            w, l = (totals[0]["wins"], totals[0]["losses"]) if totals else (0, 0)
            title = f"{name} — The Cheese Club"
            description = f"{w} wins and {l} losses in Cheese Club community matches."
            if ins["favourite_civ"]:
                description += f" Favourite civilization: {ins['favourite_civ']}."
        except Exception:
            log.exception("Could not build link preview for player page")
    return render_page("player.html", request, OG_TITLE=title, OG_DESCRIPTION=description,
                       OG_PATH=f"/player/{player_id}")


# Security headers, rate limits and the request size limit. Added last, so it wraps everything else (see security.py).
security.install(app, user_of=_uid_from_headers)
