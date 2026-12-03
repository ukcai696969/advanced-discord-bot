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
  DASHBOARD_PORT         dashboard port, default 8000
                         (allocate this port in Pterodactyl)
  DASHBOARD_PUBLIC_URL   e.g. http://your-node-ip:8000  (optional)
                         The public URL the dashboard is reached at.
                         Only needed if it is NOT http://localhost:<port>:
                         it is used for the Discord OAuth2 redirect URI,
                         which must match exactly what you registered in
                         the Developer Portal (OAuth2 -> Redirects).
                         If unset, the redirect is http://localhost:<port>/callback.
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

DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
try:
    DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8000"))
except ValueError:
    log.warning("DASHBOARD_PORT %r is not a number, using 8000.", os.environ.get("DASHBOARD_PORT"))
    DASHBOARD_PORT = 8000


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
