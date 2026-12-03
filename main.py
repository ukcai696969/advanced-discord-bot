"""Single entry point: Discord bot + web dashboard in ONE process.

This is the file Pterodactyl (and any single-command host) should run:

    python3 main.py

It starts both parts of the project in the same process, sharing the
same SQLite database (bot.db, via db.py):

  * the Discord bot (bot.py: discord.Client + CommandTree, slash only)
  * the FastAPI dashboard (dashboard/app.py) via uvicorn

How it works: uvicorn runs in a background daemon thread (its own
event loop), while the Discord bot runs on the main thread with
client.run(). Neither blocks the other, and there is no second
process / second startup command to run.

Environment (see .env.example):
  DISCORD_TOKEN          bot token (required for the bot; if it is missing
                         the dashboard still starts so you can see the
                         setup page, and an error is printed)
  DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET
                         Discord OAuth2, for the dashboard login
  DASHBOARD_SECRET       any long random string, signs dashboard sessions
  DASHBOARD_HOST         dashboard bind address, default 0.0.0.0
                         (0.0.0.0 = listen on all interfaces, so
                         Pterodactyl can expose it)
                         IMPORTANT: a container can only bind
                         0.0.0.0 (or 127.0.0.1) — NEVER set this to
                         the node's public IP (e.g. 195.58.134.231).
                         uvicorn then fails with "could not bind on
                         any address". Any other value is logged and
                         silently replaced with 0.0.0.0.
  DASHBOARD_PORT         dashboard port, default 8000
                         (allocate this port in Pterodactyl).
                         If unset, Pterodactyl's SERVER_PORT is used.
  DASHBOARD_PUBLIC_URL   e.g. http://your-node-ip:8000  (optional)
                         The public URL the dashboard is reached at.
                         Only needed if it is NOT http://localhost:<port>:
                         it is used for the Discord OAuth2 redirect URI,
                         which must match exactly what you registered in
                         the Developer Portal (OAuth2 -> Redirects).
                         If unset, it is derived from Pterodactyl's
                         SERVER_IP + SERVER_PORT when present, otherwise
                         http://localhost:<port>/callback.
  SERVER_IP / SERVER_PORT
                         Pterodactyl's own variables. SERVER_PORT is
                         used as the dashboard port when DASHBOARD_PORT
                         is unset. SERVER_IP is NEVER used as a bind
                         address (see DASHBOARD_HOST above); it is only
                         used to derive DASHBOARD_PUBLIC_URL.
  DATABASE_PATH          SQLite file, default bot.db

Pterodactyl: startup command `python3 main.py`, allocate one port
(the dashboard port, default 8000) and set it as DASHBOARD_PORT,
set the env vars above as Pterodactyl variables / in .env.
No `uvicorn ...` command is needed any more.
"""
import logging
import os
import signal
import sys
import threading
import time

# bot.py loads .env (with a stdlib fallback if python-dotenv is missing)
# and defines BotClient / main(). Importing it also gives us its
# load_dotenv helper behaviour. Do this first, before importing the
# dashboard, so DASHBOARD_* env vars are already loaded when
# dashboard/app.py reads them at import time.
import bot  # noqa: E402  (loads .env, defines the bot client)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

# --- Dashboard bind address / port -------------------------------------
# Root cause of the Pterodactyl failure Cai hit:
#   "ERROR: could not bind on any address out of [('195.58.134.231', 6528)]"
# A container has no interface with the node's public IP, so uvicorn
# cannot bind to it — only 0.0.0.0 (all interfaces) or 127.0.0.1 work
# inside a container, and Pterodactyl forwards the allocated port to
# 0.0.0.0. So: never bind to an external/public IP. If DASHBOARD_HOST
# is set to anything else (e.g. the node IP, or Pterodactyl's SERVER_IP
# copied into it), warn and fall back to 0.0.0.0 instead of crashing.
# SERVER_IP is deliberately never used as a bind address.
_BINDABLE_HOSTS = {"", "0.0.0.0", "127.0.0.1", "localhost", "::"}


def _resolve_dashboard_host() -> str:
    raw = os.environ.get("DASHBOARD_HOST", "").strip()
    if raw.lower() in _BINDABLE_HOSTS:
        return raw or "0.0.0.0"
    log.warning(
        "DASHBOARD_HOST %r is not bindable inside a container "
        "(only 0.0.0.0 / 127.0.0.1 work) — ignoring it and binding "
        "0.0.0.0 instead. Do NOT set DASHBOARD_HOST to the node IP.",
        raw,
    )
    return "0.0.0.0"


def _resolve_dashboard_port() -> int:
    # DASHBOARD_PORT wins; otherwise use Pterodactyl's SERVER_PORT.
    raw = os.environ.get("DASHBOARD_PORT") or os.environ.get("SERVER_PORT") or "8000"
    try:
        port = int(str(raw).strip())
    except ValueError:
        log.warning("Dashboard port %r is not a number, using 8000.", raw)
        return 8000
    if not 1 <= port <= 65535:
        log.warning("Dashboard port %r is out of range, using 8000.", raw)
        return 8000
    return port


DASHBOARD_HOST = _resolve_dashboard_host()
DASHBOARD_PORT = _resolve_dashboard_port()
# Make the resolved values visible to dashboard/app.py, which is
# imported later and reads DASHBOARD_HOST / DASHBOARD_PORT at import
# time (for its redirect URI). This keeps both in agreement even when
# the port came from SERVER_PORT or the host was corrected above.
os.environ["DASHBOARD_HOST"] = DASHBOARD_HOST
os.environ["DASHBOARD_PORT"] = str(DASHBOARD_PORT)


def _start_dashboard():
    """Start uvicorn in a background thread. Returns the Server object."""
    try:
        import uvicorn
    except ImportError:
        log.error("uvicorn is not installed (pip install -r requirements.txt). "
                  "Dashboard will not start; the bot will still run.")
        return None
    # Import here, after .env is loaded, so dashboard/app.py reads the
    # correct DASHBOARD_PORT / DASHBOARD_PUBLIC_URL at import time.
    from dashboard.app import app

    config = uvicorn.Config(app, host=DASHBOARD_HOST, port=DASHBOARD_PORT, log_level="info")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="dashboard-uvicorn", daemon=True)
    thread.start()
    return server


def _wait_for_dashboard(server, timeout=15.0):
    """Wait until the dashboard port accepts connections (best effort)."""
    if server is None:
        return False
    import socket

    deadline = time.time() + timeout
    while time.time() < deadline:
        if getattr(server, "started", False):
            return True
        try:
            with socket.create_connection(("127.0.0.1", DASHBOARD_PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.25)
    return bool(getattr(server, "started", False))


def main():
    import db

    db.init_db()
    server = _start_dashboard()
    if server is not None:
        if _wait_for_dashboard(server):
            log.info("Dashboard running on http://%s:%d", DASHBOARD_HOST, DASHBOARD_PORT)
        else:
            log.warning("Dashboard did not confirm startup on port %d "
                        "(check the uvicorn log above).", DASHBOARD_PORT)

    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        # Keep the process alive so the dashboard stays up for setup,
        # instead of exiting and taking Pterodactyl down with it.
        log.error("DISCORD_TOKEN is not set — bot will not log in to Discord. "
                  "Dashboard is still running on port %d; set DISCORD_TOKEN "
                  "in .env / Pterodactyl variables and restart.", DASHBOARD_PORT)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        finally:
            if server is not None:
                server.should_exit = True
        return

    # bot.main() calls client.run(token) and blocks on the main thread.
    # It exits(1) on a bad token and handles KeyboardInterrupt itself.
    # On shutdown, stop the dashboard thread too.
    try:
        bot.main()
    finally:
        if server is not None:
            server.should_exit = True


if __name__ == "__main__":
    main()
