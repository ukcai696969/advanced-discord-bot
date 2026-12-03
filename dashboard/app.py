"""Web dashboard for the advanced Discord bot (FastAPI + uvicorn).

Login is Discord OAuth2 (scopes: identify, guilds). The user only sees
guilds where they have the Manage Server permission, and can only open
settings for those guilds.

Setup:
  1. Copy ../.env.example to ../.env and fill in DISCORD_CLIENT_ID,
     DISCORD_CLIENT_SECRET and DASHBOARD_SECRET (any long random string).
  2. In the Discord Developer Portal -> OAuth2 -> Redirects, register
     exactly this redirect URI:
         http://localhost:8000/callback
     (If DASHBOARD_PORT is changed, the redirect URI changes to match:
     http://localhost:<port>/callback — register the new one too.
     On Pterodactyl / a remote host, set DASHBOARD_PUBLIC_URL to the
     public URL, e.g. http://<node-ip>:8000, and register
     <that URL>/callback instead.)
  3. Run:  python3 ../main.py     (bot + dashboard in one process)
     or separately:  uvicorn dashboard.app:app --port 8000
     or:   python3 dashboard/app.py
     Then open http://localhost:8000

Shares the same SQLite database as the bot via ../db.py — settings saved
here are read live by the bot. No separate template files; HTML is inline.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import sys
import time
import urllib.parse
from typing import Optional

import httpx
try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv not installed: minimal .env fallback
    def load_dotenv(path=None, **_kwargs):
        env_path = path or ".env"
        try:
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip().strip("'\""))
        except FileNotFoundError:
            pass

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

# Make ../db.py importable whether run as `uvicorn dashboard.app:app`
# from the project root or as `python3 dashboard/app.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
load_dotenv()

import db  # noqa: E402  (after sys.path fix above)

DISCORD_CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
DASHBOARD_SECRET = os.environ.get("DASHBOARD_SECRET", "")
DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "0.0.0.0")


def _dashboard_port() -> int:
    # DASHBOARD_PORT wins; otherwise use Pterodactyl's SERVER_PORT.
    raw = os.environ.get("DASHBOARD_PORT") or os.environ.get("SERVER_PORT") or "8000"
    try:
        port = int(str(raw).strip())
    except ValueError:
        return 8000
    return port if 1 <= port <= 65535 else 8000


DASHBOARD_PORT = _dashboard_port()


def _dashboard_public_url() -> str:
    """Public URL the dashboard is reached at.

    1. DASHBOARD_PUBLIC_URL if set (explicit wins).
    2. Pterodactyl's SERVER_IP + SERVER_PORT, e.g.
       http://195.58.134.231:6528 — so the OAuth2 redirect URI is
       correct on Pterodactyl without setting anything manually.
       SERVER_IP is only used here for the *public* URL, never as a
       bind address (a container cannot bind the node's public IP).
    3. Fallback: http://localhost:<port>.
    """
    explicit = os.environ.get("DASHBOARD_PUBLIC_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    server_ip = os.environ.get("SERVER_IP", "").strip()
    if server_ip and server_ip not in ("0.0.0.0", "127.0.0.1", "localhost", "::"):
        server_port = os.environ.get("SERVER_PORT", "").strip()
        port = int(server_port) if server_port.isdigit() else DASHBOARD_PORT
        return f"http://{server_ip}:{port}"
    return ""


# Public URL the dashboard is reached at, e.g. http://<node-ip>:8000.
# Only needed on a remote host (Pterodactyl): it is used for the
# Discord OAuth2 redirect URI, which must match exactly what is
# registered in the Developer Portal. If unset, it is derived from
# Pterodactyl's SERVER_IP + SERVER_PORT when present, otherwise
# localhost is used.
DASHBOARD_PUBLIC_URL = _dashboard_public_url()
if DASHBOARD_PUBLIC_URL:
    REDIRECT_URI = f"{DASHBOARD_PUBLIC_URL}/callback"
else:
    REDIRECT_URI = f"http://localhost:{DASHBOARD_PORT}/callback"
DISCORD_API = "https://discord.com/api/v10"
OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
OAUTH_TOKEN = "https://discord.com/api/oauth2/token"

MANAGE_GUILD = 0x20  # Discord permission bit for "Manage Server"
SESSION_COOKIE = "dash_session"
SESSION_TTL = 7 * 24 * 3600  # 7 days


def _oauth_login_url() -> str:
    """Discord OAuth2 authorize URL.

    The redirect_uri MUST be percent-encoded (urllib.parse.quote with
    safe=""): Discord rejects the authorize request with
    "Invalid OAuth2 redirect_uri" if it is sent raw, because the
    unencoded "://" and "/" in e.g.
    http://195.58.134.231:6528/callback are not a valid single
    query-string value. Encoding it makes Discord receive (after
    decoding) exactly REDIRECT_URI — the URI registered in the
    Developer Portal — character for character.
    """
    return (
        f"{OAUTH_AUTHORIZE}?client_id={urllib.parse.quote(DISCORD_CLIENT_ID, safe='')}"
        f"&redirect_uri={urllib.parse.quote(REDIRECT_URI, safe='')}"
        f"&response_type=code&scope=identify%20guilds"
    )

app = FastAPI(title="Discord Bot Dashboard")


# ---------------------------------------------------------------------------
# Session cookie: HMAC-signed (stdlib only, no extra dependency).
# Payload: base64url(json) . hex_hmac, where json = {uid, name, token, exp}.
# The Discord OAuth access token lives only in the user's own signed cookie.
# ---------------------------------------------------------------------------
def _sign(payload_b64: str) -> str:
    return hmac.new(DASHBOARD_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()


def make_session(user_id: int, username: str, access_token: str) -> str:
    payload = json.dumps(
        {"uid": user_id, "name": username, "token": access_token,
         "exp": int(time.time()) + SESSION_TTL},
        separators=(",", ":"),
    ).encode()
    b64 = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"{b64}.{_sign(b64)}"


def read_session(request: Request) -> Optional[dict]:
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw or "." not in raw:
        return None
    b64, sig = raw.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(b64)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
    except Exception:
        return None
    if data.get("exp", 0) < time.time():
        return None
    return data


# ---------------------------------------------------------------------------
# Discord API helpers (httpx).
# ---------------------------------------------------------------------------
async def discord_get(path: str, token: str):
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{DISCORD_API}{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        return resp.json()


async def user_managed_guilds(token: str) -> list[dict]:
    """Guilds from Discord where the user has Manage Server permission."""
    guilds = await discord_get("/users/@me/guilds", token)
    return [g for g in guilds if int(g.get("permissions", 0)) & MANAGE_GUILD]


async def user_manages_guild(token: str, guild_id: int) -> bool:
    return any(int(g["id"]) == guild_id for g in await user_managed_guilds(token))


# ---------------------------------------------------------------------------
# Inline HTML helpers.
# ---------------------------------------------------------------------------
def page(title: str, body: str, session: Optional[dict] = None) -> str:
    user_line = ""
    if session:
        user_line = (f'<span>Logged in as <b>{html.escape(session["name"])}</b></span> '
                     f'<a href="/logout">Log out</a>')
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;
background:#1e1f22;color:#eee}}
a{{color:#5865f2}} input,select,textarea{{background:#2b2d31;color:#eee;border:1px solid #555;
padding:.4rem;border-radius:4px;width:100%;box-sizing:border-box}}
input[type=checkbox]{{width:auto}} button{{background:#5865f2;color:#fff;border:0;
padding:.6rem 1.2rem;border-radius:4px;cursor:pointer;font-size:1rem}}
table{{border-collapse:collapse;width:100%}} th,td{{border:1px solid #444;padding:.4rem;text-align:left}}
label{{display:block;margin:.8rem 0 .2rem;font-weight:600}} .row{{display:flex;gap:1rem}}
.row>div{{flex:1}} nav{{display:flex;justify-content:space-between;margin-bottom:1rem}}
.card{{background:#2b2d31;padding:1rem;border-radius:8px;margin-bottom:1rem}}
</style></head><body>
<nav><a href="/">🏠 Dashboard</a><span>{user_line}</span></nav>
<h1>{html.escape(title)}</h1>{body}</body></html>"""


def _checked(value) -> str:
    return "checked" if value else ""


def _val(value) -> str:
    return html.escape("" if value is None else str(value))


# ---------------------------------------------------------------------------
# Routes.
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not DISCORD_CLIENT_ID or not DISCORD_CLIENT_SECRET or not DASHBOARD_SECRET:
        return page("Dashboard not configured", f"""
<div class="card"><p><b>Missing configuration.</b> Set these in your <code>.env</code>:</p>
<ul><li>DISCORD_CLIENT_ID</li><li>DISCORD_CLIENT_SECRET</li><li>DASHBOARD_SECRET</li></ul>
<p>Also register the redirect URI in the Discord Developer Portal
(OAuth2 → Redirects):<br>
<code>{html.escape(REDIRECT_URI)}</code>
(adjust the port if DASHBOARD_PORT is different, or set
DASHBOARD_PUBLIC_URL on a remote host).</p></div>""")
    session = read_session(request)
    if not session:
        login_url = _oauth_login_url()
        return page("Bot Dashboard", f"""
<div class="card"><p>Log in with Discord to manage servers where you have
<b>Manage Server</b> permission.</p>
<p><a href="{html.escape(login_url)}"><button>Login with Discord</button></a></p></div>
<div class="card"><p><b>Redirect URI this dashboard is sending to Discord:</b><br>
<code>{html.escape(REDIRECT_URI)}</code></p>
<p>Register exactly this URI in the Developer Portal → OAuth2 → Redirects
— copy it from here, character for character, and click <b>Save Changes</b>
in the portal. If Discord says "Invalid OAuth2 redirect_uri", the URI
above does not match what is registered (wrong host, wrong port, a
trailing slash, or it was registered on a different application — check
that the Client ID in your <code>.env</code> belongs to the same
application whose Redirects page you are looking at).</p></div>""")
    try:
        guilds = await user_managed_guilds(session["token"])
    except httpx.HTTPStatusError:
        # Token expired/revoked — force a fresh login.
        resp = RedirectResponse("/logout")
        return resp
    if not guilds:
        body = "<div class='card'><p>You don't manage any servers (Manage Server permission), "
        "or the bot isn't in them yet. Invite the bot first, then come back.</p></div>"
    else:
        rows = "".join(
            f'<div class="card"><a href="/guild/{g["id"]}"><b>{html.escape(g["name"])}</b></a>'
            f' <span style="color:#aaa">({g["id"]})</span></div>'
            for g in guilds
        )
        body = f"<p>Pick a server to manage:</p>{rows}"
    return page("Your servers", body, session)


@app.get("/login")
async def login():
    return RedirectResponse(_oauth_login_url())


@app.get("/callback")
async def callback(request: Request, code: Optional[str] = None, error: Optional[str] = None):
    if error or not code:
        return page("Login failed",
                    f"<p>Discord login failed: {html.escape(error or 'no code returned')}.</p>"
                    '<p><a href="/">Try again</a></p>')
    data = {
        "client_id": DISCORD_CLIENT_ID,
        "client_secret": DISCORD_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(OAUTH_TOKEN, data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        if resp.status_code != 200:
            return page("Login failed",
                        "<p>Could not exchange the login code with Discord. "
                        "Check DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET and that the "
                        f"redirect URI <code>{html.escape(REDIRECT_URI)}</code> is registered.</p>"
                        '<p><a href="/">Try again</a></p>')
        token = resp.json()["access_token"]
        me = await discord_get("/users/@me", token)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION_COOKIE, make_session(int(me["id"]), me.get("username", "?"), token),
                    httponly=True, max_age=SESSION_TTL, samesite="lax")
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


def _require_session(request: Request):
    session = read_session(request)
    if not session:
        return None
    return session


async def _guild_or_403(request: Request, guild_id: int):
    """Returns (session, error_response). error_response is None on success."""
    session = _require_session(request)
    if not session:
        return None, RedirectResponse("/login", status_code=303)
    try:
        if not await user_manages_guild(session["token"], guild_id):
            return None, HTMLResponse(
                page("Access denied",
                     "<p>You don't have Manage Server permission for this server.</p>"),
                status_code=403)
    except httpx.HTTPStatusError:
        return None, RedirectResponse("/logout", status_code=303)
    return session, None


@app.get("/guild/{guild_id}", response_class=HTMLResponse)
async def guild_settings_page(request: Request, guild_id: int):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err
    s = db.get_guild_settings(guild_id)
    badwords = "\n".join(db.json_loads(s.get("badwords"), []))
    conn = db.get_conn()
    roles = conn.execute(
        "SELECT level, role_id FROM level_roles WHERE guild_id=? ORDER BY level",
        (guild_id,)).fetchall()
    conn.close()
    roles_text = "\n".join(f"{r['level']}:{r['role_id']}" for r in roles)
    body = f"""
<form method="post" action="/guild/{guild_id}/save">
<div class="card"><h2>Features</h2>
<label><input type="checkbox" name="levels_enabled" {_checked(s['levels_enabled'])}> Levels / XP</label>
<label><input type="checkbox" name="economy_enabled" {_checked(s['economy_enabled'])}> Economy (coins, shop, daily)</label>
<label><input type="checkbox" name="games_enabled" {_checked(s['games_enabled'])}> Games</label>
<label><input type="checkbox" name="tickets_enabled" {_checked(s['tickets_enabled'])}> Tickets</label>
</div>
<div class="card"><h2>Channels &amp; welcome</h2>
<label>Mod-log channel ID</label>
<input name="mod_log_channel_id" value="{_val(s['mod_log_channel_id'])}" placeholder="e.g. 123456789012345678">
<label>Welcome channel ID</label>
<input name="welcome_channel_id" value="{_val(s['welcome_channel_id'])}">
<label>Welcome message (use {{user}} and {{server}})</label>
<input name="welcome_message" value="{_val(s['welcome_message'])}">
<label>Ticket category ID</label>
<input name="ticket_category_id" value="{_val(s['ticket_category_id'])}">
<label>Suggestions channel ID</label>
<input name="suggestions_channel_id" value="{_val(s['suggestions_channel_id'])}">
</div>
<div class="card"><h2>Levels</h2>
<div class="row"><div>
<label>XP rate multiplier</label>
<input name="xp_rate" value="{_val(s['xp_rate'])}">
</div><div>
<label>XP per message (min)</label>
<input name="xp_per_message_min" value="{_val(s['xp_per_message_min'])}">
</div><div>
<label>XP per message (max)</label>
<input name="xp_per_message_max" value="{_val(s['xp_per_message_max'])}">
</div></div>
<label>Level-role rewards — one per line, format <code>level:role_id</code> (e.g. <code>5:123456789012345678</code>)</label>
<textarea name="level_roles" rows="4">{html.escape(roles_text)}</textarea>
</div>
<div class="card"><h2>Automod</h2>
<label><input type="checkbox" name="automod_enabled" {_checked(s['automod_enabled'])}> Automod enabled</label>
<label><input type="checkbox" name="automod_spam" {_checked(s['automod_spam'])}> Anti-spam</label>
<label><input type="checkbox" name="automod_caps" {_checked(s['automod_caps'])}> Anti-caps</label>
<label><input type="checkbox" name="automod_links" {_checked(s['automod_links'])}> Anti-links</label>
<label><input type="checkbox" name="automod_badwords" {_checked(s['automod_badwords'])}> Bad-words filter</label>
<label>Bad words — one per line</label>
<textarea name="badwords" rows="5">{html.escape(badwords)}</textarea>
</div>
<button type="submit">Save settings</button>
</form>
<p><a href="/guild/{guild_id}/warns">Warnings</a> ·
<a href="/guild/{guild_id}/tickets">Tickets</a> ·
<a href="/guild/{guild_id}/leaderboard">Leaderboard</a> ·
<a href="/guild/{guild_id}/economy">Economy</a></p>
"""
    return page(f"Settings — server {guild_id}", body, session)


@app.post("/guild/{guild_id}/save")
async def guild_settings_save(
    request: Request,
    guild_id: int,
    levels_enabled: Optional[str] = Form(None),
    economy_enabled: Optional[str] = Form(None),
    games_enabled: Optional[str] = Form(None),
    tickets_enabled: Optional[str] = Form(None),
    automod_enabled: Optional[str] = Form(None),
    automod_spam: Optional[str] = Form(None),
    automod_caps: Optional[str] = Form(None),
    automod_links: Optional[str] = Form(None),
    automod_badwords: Optional[str] = Form(None),
    mod_log_channel_id: str = Form(""),
    welcome_channel_id: str = Form(""),
    welcome_message: str = Form(""),
    ticket_category_id: str = Form(""),
    suggestions_channel_id: str = Form(""),
    xp_rate: str = Form("1.0"),
    xp_per_message_min: str = Form("5"),
    xp_per_message_max: str = Form("15"),
    badwords: str = Form(""),
    level_roles: str = Form(""),
):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err

    def _int_or_none(v: str):
        v = v.strip()
        if not v:
            return None
        try:
            return int(v)
        except ValueError:
            return None

    def _float_or(v: str, default: float):
        try:
            return float(v)
        except ValueError:
            return default

    def _int_or(v: str, default: int):
        try:
            return int(v)
        except ValueError:
            return default

    fields = {
        "levels_enabled": 1 if levels_enabled is not None else 0,
        "economy_enabled": 1 if economy_enabled is not None else 0,
        "games_enabled": 1 if games_enabled is not None else 0,
        "tickets_enabled": 1 if tickets_enabled is not None else 0,
        "automod_enabled": 1 if automod_enabled is not None else 0,
        "automod_spam": 1 if automod_spam is not None else 0,
        "automod_caps": 1 if automod_caps is not None else 0,
        "automod_links": 1 if automod_links is not None else 0,
        "automod_badwords": 1 if automod_badwords is not None else 0,
        "mod_log_channel_id": _int_or_none(mod_log_channel_id),
        "welcome_channel_id": _int_or_none(welcome_channel_id),
        "welcome_message": welcome_message,
        "ticket_category_id": _int_or_none(ticket_category_id),
        "suggestions_channel_id": _int_or_none(suggestions_channel_id),
        "xp_rate": _float_or(xp_rate, 1.0),
        "xp_per_message_min": _int_or(xp_per_message_min, 5),
        "xp_per_message_max": _int_or(xp_per_message_max, 15),
        "badwords": json.dumps([w.strip() for w in badwords.replace(",", "\n").splitlines()
                                if w.strip()]),
    }
    db.update_guild_settings(guild_id, **fields)

    # Level-role rewards: replace the whole set for this guild.
    parsed_roles = []
    for line in level_roles.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        lvl, _, role = line.partition(":")
        try:
            parsed_roles.append((int(lvl.strip()), int(role.strip())))
        except ValueError:
            continue
    conn = db.get_conn()
    conn.execute("DELETE FROM level_roles WHERE guild_id=?", (guild_id,))
    conn.executemany(
        "INSERT INTO level_roles (guild_id, level, role_id) VALUES (?, ?, ?)",
        [(guild_id, lvl, role) for lvl, role in parsed_roles])
    conn.commit()
    conn.close()

    return RedirectResponse(f"/guild/{guild_id}", status_code=303)


# ---------------------------------------------------------------------------
# Read-only views (same guild-permission check as settings).
# ---------------------------------------------------------------------------
@app.get("/guild/{guild_id}/warns", response_class=HTMLResponse)
async def guild_warns(request: Request, guild_id: int):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM warns WHERE guild_id=? ORDER BY created_at DESC LIMIT 200",
        (guild_id,)).fetchall()
    conn.close()
    if not rows:
        body = "<p>No warnings recorded for this server.</p>"
    else:
        trs = "".join(
            f"<tr><td>{r['id']}</td><td>{r['user_id']}</td><td>{r['moderator_id']}</td>"
            f"<td>{html.escape(r['reason'] or '')}</td>"
            f"<td>{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['created_at']))}</td></tr>"
            for r in rows
        )
        body = (f"<table><tr><th>#</th><th>User</th><th>Moderator</th><th>Reason</th>"
                f"<th>When</th></tr>{trs}</table>")
    return page(f"Warnings — server {guild_id}", body, session)


@app.get("/guild/{guild_id}/tickets", response_class=HTMLResponse)
async def guild_tickets(request: Request, guild_id: int):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM tickets WHERE guild_id=? ORDER BY created_at DESC LIMIT 200",
        (guild_id,)).fetchall()
    conn.close()
    if not rows:
        body = "<p>No tickets for this server.</p>"
    else:
        trs = "".join(
            f"<tr><td>{r['id']}</td><td>{r['user_id']}</td><td>{r['channel_id']}</td>"
            f"<td>{html.escape(r['topic'] or '')}</td><td>{html.escape(r['status'] or '')}</td>"
            f"<td>{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['created_at']))}</td></tr>"
            for r in rows
        )
        body = (f"<table><tr><th>#</th><th>User</th><th>Channel</th><th>Topic</th>"
                f"<th>Status</th><th>Created</th></tr>{trs}</table>")
    return page(f"Tickets — server {guild_id}", body, session)


@app.get("/guild/{guild_id}/leaderboard", response_class=HTMLResponse)
async def guild_leaderboard(request: Request, guild_id: int):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT user_id, xp, level FROM users WHERE guild_id=? ORDER BY xp DESC LIMIT 50",
        (guild_id,)).fetchall()
    conn.close()
    if not rows:
        body = "<p>No XP recorded yet — members earn XP by chatting (if levels are enabled).</p>"
    else:
        trs = "".join(
            f"<tr><td>{i + 1}</td><td>{r['user_id']}</td><td>{r['level']}</td><td>{r['xp']}</td></tr>"
            for i, r in enumerate(rows)
        )
        body = (f"<table><tr><th>Rank</th><th>User</th><th>Level</th><th>XP</th></tr>{trs}</table>")
    return page(f"Leaderboard — server {guild_id}", body, session)


@app.get("/guild/{guild_id}/economy", response_class=HTMLResponse)
async def guild_economy(request: Request, guild_id: int):
    session, err = await _guild_or_403(request, guild_id)
    if err is not None:
        return err
    conn = db.get_conn()
    users = conn.execute(
        "SELECT user_id, coins, daily_streak FROM users WHERE guild_id=? "
        "ORDER BY coins DESC LIMIT 50", (guild_id,)).fetchall()
    items = conn.execute(
        "SELECT name, price, role_id, description FROM shop_items WHERE guild_id=?",
        (guild_id,)).fetchall()
    conn.close()
    parts = []
    if not users:
        parts.append("<p>No economy activity yet.</p>")
    else:
        trs = "".join(
            f"<tr><td>{i + 1}</td><td>{r['user_id']}</td><td>{r['coins']}</td>"
            f"<td>{r['daily_streak']}</td></tr>"
            for i, r in enumerate(users)
        )
        parts.append("<h2>Richest members</h2>"
                     "<table><tr><th>Rank</th><th>User</th><th>Coins</th>"
                     "<th>Daily streak</th></tr>" + trs + "</table>")
    if items:
        trs = "".join(
            f"<tr><td>{html.escape(r['name'])}</td><td>{r['price']}</td>"
            f"<td>{r['role_id'] or ''}</td><td>{html.escape(r['description'] or '')}</td></tr>"
            for r in items
        )
        parts.append("<h2>Shop items</h2>"
                     "<table><tr><th>Item</th><th>Price</th><th>Role</th>"
                     "<th>Description</th></tr>" + trs + "</table>")
    else:
        parts.append("<h2>Shop items</h2><p>No shop items configured.</p>")
    return page(f"Economy — server {guild_id}", "".join(parts), session)


if __name__ == "__main__":
    import uvicorn
    # Same rule as main.py: a container can only bind 0.0.0.0 /
    # 127.0.0.1 — never the node's public IP.
    _host = DASHBOARD_HOST if DASHBOARD_HOST in ("0.0.0.0", "127.0.0.1", "localhost", "::") else "0.0.0.0"
    uvicorn.run(app, host=_host, port=DASHBOARD_PORT)
