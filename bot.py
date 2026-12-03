"""Core entry point for the advanced Discord bot.

discord.Client + app_commands.CommandTree ONLY.
No commands.Bot, no command_prefix, no prefix commands — everything is
slash commands registered by the cogs via ``setup(tree, db, client)``.

Run:  python3 bot.py        (bot only; needs DISCORD_TOKEN in .env, see .env.example)
      python3 main.py       (RECOMMENDED: bot + dashboard in one process,
                             for Pterodactyl — see README "Hosting on Pterodactyl")
"""
import asyncio
import importlib
import inspect
import logging
import os
import sys
import time

import discord
from discord import app_commands
from discord.ext import tasks

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv not installed: minimal .env fallback
    def load_dotenv(path=None, **_kwargs):
        env_path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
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

import db

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

# Cog modules, in load order. Each is optional: if a cog file is missing or
# has no setup(), it is skipped with a warning instead of crashing the bot.
COG_MODULES = (
    "cogs.moderation",
    "cogs.levels",
    "cogs.economy",
    "cogs.games",
    "cogs.utility",
)


class BotClient(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        # NOTE: members intent is NOT requested (privileged). Cogs must not
        # rely on member caching; use fetch_member / fetch_user where needed.
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.cogs_loaded = {}  # module name -> module object

    async def setup_hook(self):
        # Load cogs before the first sync so their commands are registered.
        for name in COG_MODULES:
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError:
                log.warning("Cog %s not found, skipping.", name)
                continue
            except Exception:
                log.exception("Failed to import cog %s, skipping.", name)
                continue
            self.cogs_loaded[name] = module
            setup = getattr(module, "setup", None)
            if setup is None:
                log.warning("Cog %s has no setup(tree, db, client), skipping registration.", name)
                continue
            try:
                # Expected signature: setup(tree, db, client)
                # db is the shared db.py module; client is this BotClient.
                # Supports both sync and async setup functions.
                result = setup(self.tree, db, self)
                if inspect.isawaitable(result):
                    await result
                log.info("Loaded cog %s.", name)
            except Exception:
                log.exception("Cog %s setup() failed, skipping.", name)

    async def on_ready(self):
        db.init_db()
        log.info("Logged in as %s (id %s).", self.user, self.user.id if self.user else "?")
        log.info("Connected to %d guild(s).", len(self.guilds))
        try:
            synced = await self.tree.sync()
            log.info("Synced %d slash command(s).", len(synced))
        except Exception:
            log.exception("Slash command sync failed.")
        if not reminder_loop.is_running():
            reminder_loop.start()

    async def on_message(self, message: discord.Message):
        # (a) Ignore bots and DMs — the bot only reacts in guilds.
        if message.author.bot or message.guild is None:
            return

        # (b) Levels XP hook (cogs.levels, if it exposes on_message_xp).
        levels = self.cogs_loaded.get("cogs.levels")
        hook = getattr(levels, "on_message_xp", None) if levels else None
        if hook is not None:
            try:
                result = hook(message)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("levels on_message_xp failed for message %s.", message.id)

        # (c) Automod hook (cogs.moderation, if it exposes check_automod).
        moderation = self.cogs_loaded.get("cogs.moderation")
        check = getattr(moderation, "check_automod", None) if moderation else None
        if check is not None:
            try:
                result = check(message)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("moderation check_automod failed for message %s.", message.id)


@tasks.loop(seconds=60)
async def reminder_loop():
    """Every 60s, DM users whose reminders are due, then delete them."""
    client = reminder_loop_client[0]
    if client is None or client.is_closed():
        return
    try:
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT * FROM reminders WHERE remind_at <= ? ORDER BY remind_at ASC",
            (int(time.time()),),
        ).fetchall()
        conn.close()
    except Exception:
        log.exception("Failed to read due reminders.")
        return

    for row in rows:
        reminder = dict(row)
        try:
            user = await client.fetch_user(reminder["user_id"])
            await user.send(f"⏰ **Reminder:** {reminder['text']}")
            log.info("Sent reminder %s to user %s.", reminder["id"], reminder["user_id"])
        except discord.Forbidden:
            log.warning("Could not DM user %s for reminder %s (DMs closed).",
                        reminder["user_id"], reminder["id"])
        except discord.HTTPException:
            log.exception("Failed to send reminder %s to user %s.",
                          reminder["id"], reminder["user_id"])
        except Exception:
            log.exception("Unexpected error sending reminder %s.", reminder["id"])
        finally:
            # Delete after the attempt either way: a reminder that can never
            # be delivered (closed DMs / deleted account) must not retry
            # forever every 60 seconds.
            try:
                conn = db.get_conn()
                conn.execute("DELETE FROM reminders WHERE id = ?", (reminder["id"],))
                conn.commit()
                conn.close()
            except Exception:
                log.exception("Failed to delete delivered reminder %s.", reminder["id"])


@reminder_loop.before_loop
async def _wait_for_ready():
    client = reminder_loop_client[0]
    if client is not None:
        await client.wait_until_ready()


# The loop needs the client instance; set in main() before client.run().
reminder_loop_client = [None]


def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        print(
            "ERROR: DISCORD_TOKEN is not set.\n"
            "Copy .env.example to .env and put your bot token in DISCORD_TOKEN,\n"
            "or set the DISCORD_TOKEN environment variable, then run:\n"
            "    python3 bot.py",
            file=sys.stderr,
        )
        sys.exit(1)

    db.init_db()
    client = BotClient()
    reminder_loop_client[0] = client
    # run() handles the websocket; a bad token raises LoginFailure, which
    # we report cleanly instead of dumping a traceback.
    try:
        client.run(token, log_handler=None)
    except discord.LoginFailure:
        print("ERROR: Discord rejected the token (LoginFailure). "
              "Check DISCORD_TOKEN in your .env — it may be wrong or reset.",
              file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nShutting down.")
        sys.exit(0)


if __name__ == "__main__":
    main()
