"""Moderation cog for the advanced Discord bot.

Slash commands ONLY (discord.py app_commands, no prefix commands,
no commands.Bot). Wired up by the core bot via::

    from cogs import moderation
    moderation.setup(tree, db, client)

``setup`` registers every command on the given ``CommandTree``.
``check_automod`` is called by the core on every message (see below).

No hardcoded token anywhere in this module.
"""

import json
import re
import time
from collections import deque
from datetime import timedelta

import discord
from discord import app_commands

# ---------------------------------------------------------------------------
# Module state (populated by setup())
# ---------------------------------------------------------------------------

_DB = None        # the shared db module passed in by the core (db.py)
_CLIENT = None    # the discord.Client, kept for future use / parity

# Spam tracking: {(guild_id, user_id): deque[monotonic timestamps]}
_recent_messages: dict[tuple[int, int], deque] = {}
# Automod offence timestamps (for "repeat within an hour"):
# {(guild_id, user_id): [monotonic timestamps]}
_offences: dict[tuple[int, int], list] = {}

SPAM_WINDOW_SECONDS = 10.0
SPAM_THRESHOLD = 5            # 5+ messages in 10s == spam
OFFENCE_WINDOW_SECONDS = 3600.0   # repeat offences within 1 hour
REPEAT_TIMEOUT_MINUTES = 10
CAPS_MIN_LENGTH = 10
CAPS_THRESHOLD = 0.80         # >80% of letters uppercase

_LINK_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Pure helpers (testable without Discord)
# ---------------------------------------------------------------------------

def is_caps_spam(content: str) -> bool:
    """True if the message is >10 chars and >80% of its letters are caps."""
    letters = [c for c in content if c.isalpha()]
    if len(content) <= CAPS_MIN_LENGTH or not letters:
        return False
    caps = sum(1 for c in letters if c.isupper())
    return caps / len(letters) > CAPS_THRESHOLD


def contains_link(content: str) -> bool:
    """True if the message contains an http/https (or www.) link."""
    return bool(_LINK_RE.search(content))


def contains_badword(content: str, badwords) -> str | None:
    """Return the first matched bad word (lowercased), or None.

    Whole-word, case-insensitive matching so e.g. "class" does not
    trip on a bad word like "ass".
    """
    if not badwords:
        return None
    lowered = content.lower()
    for word in badwords:
        word = str(word).strip().lower()
        if not word:
            continue
        if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", lowered):
            return word
    return None


def record_message(user_key: tuple[int, int], now: float | None = None) -> int:
    """Record one message timestamp for ``user_key``; return the count
    of that user's messages inside the spam window (last 10s)."""
    now = time.monotonic() if now is None else now
    dq = _recent_messages.setdefault(user_key, deque())
    dq.append(now)
    while dq and dq[0] < now - SPAM_WINDOW_SECONDS:
        dq.popleft()
    return len(dq)


def record_offence(user_key: tuple[int, int], now: float | None = None) -> int:
    """Record an automod offence; return how many offences this user
    has committed inside the last hour (including this one)."""
    now = time.monotonic() if now is None else now
    offences = _offences.setdefault(user_key, [])
    offences.append(now)
    offences[:] = [t for t in offences if t > now - OFFENCE_WINDOW_SECONDS]
    return len(offences)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _db():
    """Return the db module passed to setup(), or import db.py lazily."""
    global _DB
    if _DB is not None:
        return _DB
    try:
        import db as _db_module  # type: ignore
        _DB = _db_module
    except Exception:
        return None
    return _DB


def _get_settings(guild_id: int) -> dict:
    db = _db()
    if db is None:
        return {}
    try:
        return db.get_guild_settings(guild_id) or {}
    except Exception:
        return {}


def _badwords_from_settings(settings: dict) -> list:
    raw = settings.get("badwords") or "[]"
    db = _db()
    if db is not None and hasattr(db, "json_loads"):
        try:
            return list(db.json_loads(raw, []))
        except Exception:
            pass
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return list(parsed) if isinstance(parsed, list) else []
    except Exception:
        return []


async def log_mod(guild, text: str) -> None:
    """Send ``text`` to the guild's configured mod-log channel, if set.

    Silently does nothing when no mod-log channel is configured, the
    channel can't be found, or sending fails.
    """
    if guild is None:
        return
    try:
        settings = _get_settings(guild.id)
        channel_id = settings.get("mod_log_channel_id")
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except Exception:
                return
        await channel.send(text)
    except Exception:
        return


async def _deny(interaction: discord.Interaction, what: str) -> None:
    """Ephemeral permission-denial reply (only if nothing sent yet)."""
    if interaction.response.is_done():
        return
    await interaction.response.send_message(
        f"You don't have permission to do that ({what} required).",
        ephemeral=True,
    )


# ---------------------------------------------------------------------------
# Auto-mod
# ---------------------------------------------------------------------------

async def check_automod(message: discord.Message) -> bool:
    """Run automod checks on one message. Called by the core on every
    message (on_message -> check_automod(message)).

    Returns True if the message was actioned (deleted), else False.

    Rules (only when the guild has ``automod_enabled`` on):
    - Ignore bots, DMs (no guild), and administrators.
    - Spam: 5+ messages in 10s from the same user -> delete + warn in
      channel + 10-minute timeout (spam is the one exception to the
      "warn first, timeout only on repeat" rule).
    - Caps: message >10 chars and >80% caps (when automod_caps on).
    - Links: http/https link (when automod_links on).
    - Bad words: word from the guild's ``badwords`` JSON list
      (when automod_badwords on).
    - First offence (caps/links/bad words): delete + public warning
      in the channel (no DM). Repeat offence within an hour:
      delete + 10-minute timeout.
    - Every action is logged to the mod-log channel.
    """
    if message.author.bot:
        return False
    guild = getattr(message, "guild", None)
    if guild is None:
        return False  # DM — ignore
    member = getattr(message, "author", None)
    try:
        if member is not None and getattr(member, "guild_permissions", None) \
                and member.guild_permissions.administrator:
            return False  # admins are exempt
    except Exception:
        pass

    settings = _get_settings(guild.id)
    if not settings.get("automod_enabled", 1):
        return False

    content = getattr(message, "content", "") or ""
    user_key = (guild.id, message.author.id)
    reason = None

    # --- spam (tracked in memory, per user) ---
    if settings.get("automod_spam", 1):
        if record_message(user_key) >= SPAM_THRESHOLD:
            reason = "spam (5+ messages in 10 seconds)"

    # --- caps / links / bad words ---
    if reason is None and settings.get("automod_caps", 1) and is_caps_spam(content):
        reason = "excessive caps"
    if reason is None and settings.get("automod_links", 0) and contains_link(content):
        reason = "posting a link"
    badword = None
    if reason is None and settings.get("automod_badwords", 1):
        badword = contains_badword(content, _badwords_from_settings(settings))
        if badword:
            reason = f"bad word ({badword})"

    if reason is None:
        return False

    # Delete the offending message.
    try:
        await message.delete()
    except Exception:
        pass

    offence_count = record_offence(user_key)
    is_spam = reason.startswith("spam")
    # Spam may be timed out on the first offence; everything else is
    # warned first and only timed out on a repeat within an hour.
    should_timeout = is_spam or offence_count > 1

    if should_timeout:
        try:
            await member.timeout(
                timedelta(minutes=REPEAT_TIMEOUT_MINUTES),
                reason=f"Automod: repeat offence ({reason})",
            )
            action = f"timed out for {REPEAT_TIMEOUT_MINUTES} minutes"
        except Exception:
            action = "timeout failed (missing permissions / role hierarchy)"
            should_timeout = False
        try:
            await message.channel.send(
                f"{member.mention} was timed out for {REPEAT_TIMEOUT_MINUTES} "
                f"minutes: {reason}."
            )
        except Exception:
            pass
    else:
        action = "warned"
        try:
            await message.channel.send(
                f"{member.mention} Please stop — your message was removed: "
                f"{reason}. Further offences within an hour will result in "
                f"a {REPEAT_TIMEOUT_MINUTES}-minute timeout."
            )
        except Exception:
            pass

    await log_mod(
        guild,
        f"🛡️ **Automod:** {member} (`{member.id}`) {action} — {reason}. "
        f"Offence #{offence_count} in the last hour. "
        f"Message: {content[:200]!r}",
    )
    return True


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------

def setup(tree, db, client):
    """Register all moderation slash commands on ``tree``.

    Called by the core bot as ``setup(tree, db, client)`` where ``db``
    is the shared db.py module and ``client`` is the discord.Client.
    """
    global _DB, _CLIENT
    _DB = db
    _CLIENT = client

    # -- /ban ---------------------------------------------------------------
    @tree.command(name="ban", description="Ban a member from the server.")
    @app_commands.describe(user="The member to ban.", reason="Why they are being banned.")
    @app_commands.checks.has_permissions(ban_members=True)
    async def ban(interaction: discord.Interaction, user: discord.Member,
                  reason: str | None = None):
        if not interaction.user.guild_permissions.ban_members:
            await _deny(interaction, "Ban Members")
            return
        reason = reason or "No reason given."
        try:
            await interaction.guild.ban(user, reason=f"{interaction.user}: {reason}")
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't ban that user — check my role is above theirs and I have Ban Members.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Ban failed: {e}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🔨 Banned {user.mention} — {reason}", ephemeral=True)
        await log_mod(interaction.guild,
                      f"🔨 **Ban:** {user} (`{user.id}`) banned by "
                      f"{interaction.user} — {reason}")

    # -- /kick ---------------------------------------------------------------
    @tree.command(name="kick", description="Kick a member from the server.")
    @app_commands.describe(user="The member to kick.", reason="Why they are being kicked.")
    @app_commands.checks.has_permissions(kick_members=True)
    async def kick(interaction: discord.Interaction, user: discord.Member,
                   reason: str | None = None):
        if not interaction.user.guild_permissions.kick_members:
            await _deny(interaction, "Kick Members")
            return
        reason = reason or "No reason given."
        try:
            await interaction.guild.kick(user, reason=f"{interaction.user}: {reason}")
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't kick that user — check my role is above theirs and I have Kick Members.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Kick failed: {e}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"👢 Kicked {user.mention} — {reason}", ephemeral=True)
        await log_mod(interaction.guild,
                      f"👢 **Kick:** {user} (`{user.id}`) kicked by "
                      f"{interaction.user} — {reason}")

    # -- /timeout -------------------------------------------------------------
    @tree.command(name="timeout", description="Timeout a member for a number of minutes.")
    @app_commands.describe(
        user="The member to timeout.",
        duration_minutes="How many minutes (1–40320, max 28 days).",
        reason="Why they are being timed out.")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def timeout(interaction: discord.Interaction, user: discord.Member,
                      duration_minutes: int, reason: str | None = None):
        if not interaction.user.guild_permissions.moderate_members:
            await _deny(interaction, "Moderate Members")
            return
        if duration_minutes < 1 or duration_minutes > 40320:
            await interaction.response.send_message(
                "Duration must be between 1 and 40320 minutes (max 28 days).",
                ephemeral=True)
            return
        reason = reason or "No reason given."
        try:
            await user.timeout(timedelta(minutes=duration_minutes),
                               reason=f"{interaction.user}: {reason}")
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't timeout that user — check my role is above theirs and I have Moderate Members.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Timeout failed: {e}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"⏱️ Timed out {user.mention} for {duration_minutes} minute(s) — {reason}",
            ephemeral=True)
        await log_mod(interaction.guild,
                      f"⏱️ **Timeout:** {user} (`{user.id}`) timed out for "
                      f"{duration_minutes} minute(s) by {interaction.user} — {reason}")

    # -- /warn ----------------------------------------------------------------
    @tree.command(name="warn", description="Warn a member (stored in the database).")
    @app_commands.describe(user="The member to warn.", reason="Why they are being warned.")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warn(interaction: discord.Interaction, user: discord.Member, reason: str):
        if not interaction.user.guild_permissions.moderate_members:
            await _deny(interaction, "Moderate Members")
            return
        db.add_warn(interaction.guild.id, user.id, interaction.user.id, reason)
        warns = db.get_warns(interaction.guild.id, user.id)
        # DM the user if possible — failure (closed DMs) is not an error.
        try:
            await user.send(
                f"⚠️ You were warned in **{interaction.guild.name}** by "
                f"{interaction.user}: {reason}\n"
                f"This is warn #{len(warns)}.")
        except Exception:
            pass
        await interaction.response.send_message(
            f"⚠️ Warned {user.mention} — {reason}\n"
            f"They now have **{len(warns)}** warn(s).",
            ephemeral=True)
        await log_mod(interaction.guild,
                      f"⚠️ **Warn:** {user} (`{user.id}`) warned by "
                      f"{interaction.user} — {reason} "
                      f"(total warns: {len(warns)})")

    # -- /warnings ------------------------------------------------------------
    @tree.command(name="warnings", description="List a member's warnings.")
    @app_commands.describe(user="The member whose warnings to list.")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warnings(interaction: discord.Interaction, user: discord.Member):
        if not interaction.user.guild_permissions.moderate_members:
            await _deny(interaction, "Moderate Members")
            return
        warns = db.get_warns(interaction.guild.id, user.id)
        if not warns:
            await interaction.response.send_message(
                f"{user.mention} has no warnings.", ephemeral=True)
            return
        import datetime
        lines = []
        for w in warns:
            date = datetime.datetime.fromtimestamp(
                w["created_at"], tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(
                f"**#{w['id']}** — {w['reason']} "
                f"(by <@{w['moderator_id']}>, {date})")
        await interaction.response.send_message(
            f"⚠️ **Warnings for {user.mention} ({len(warns)} total):**\n"
            + "\n".join(lines),
            ephemeral=True)

    # -- /purge ---------------------------------------------------------------
    @tree.command(name="purge", description="Delete recent messages (up to 100).")
    @app_commands.describe(
        amount="How many recent messages to scan (1–100).",
        user="Only delete messages from this member.",
        keyword="Only delete messages containing this text.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def purge(interaction: discord.Interaction, amount: int,
                    user: discord.Member | None = None,
                    keyword: str | None = None):
        if not interaction.user.guild_permissions.manage_messages:
            await _deny(interaction, "Manage Messages")
            return
        channel = interaction.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            await interaction.response.send_message(
                "Purge can only be used in a text channel.", ephemeral=True)
            return
        if amount < 1 or amount > 100:
            await interaction.response.send_message(
                "Amount must be between 1 and 100.", ephemeral=True)
            return

        def _check(msg: discord.Message) -> bool:
            if user is not None and msg.author.id != user.id:
                return False
            if keyword is not None and keyword.lower() not in msg.content.lower():
                return False
            return True

        try:
            deleted = await channel.purge(limit=amount, check=_check)
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't delete messages here — check I have Manage Messages.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Purge failed: {e}", ephemeral=True)
            return
        filters = []
        if user is not None:
            filters.append(f"from {user.mention}")
        if keyword:
            filters.append(f"containing {keyword!r}")
        suffix = (" " + " ".join(filters)) if filters else ""
        await interaction.response.send_message(
            f"🧹 Deleted {len(deleted)} message(s){suffix}.", ephemeral=True)
        await log_mod(interaction.guild,
                      f"🧹 **Purge:** {interaction.user} deleted "
                      f"{len(deleted)} message(s) in {channel.mention}{suffix}.")

    # -- /slowmode ------------------------------------------------------------
    @tree.command(name="slowmode", description="Set slowmode for this channel (0 to disable).")
    @app_commands.describe(seconds="Delay in seconds (0–21600, 0 disables slowmode).")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def slowmode(interaction: discord.Interaction, seconds: int):
        if not interaction.user.guild_permissions.manage_channels:
            await _deny(interaction, "Manage Channels")
            return
        if seconds < 0 or seconds > 21600:
            await interaction.response.send_message(
                "Slowmode must be between 0 and 21600 seconds.", ephemeral=True)
            return
        try:
            await interaction.channel.edit(slowmode_delay=seconds)
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't change this channel's slowmode — check I have Manage Channels.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Slowmode failed: {e}", ephemeral=True)
            return
        msg = (f"🐢 Slowmode set to {seconds} second(s) in "
               f"{interaction.channel.mention}."
               if seconds else
               f"🐢 Slowmode disabled in {interaction.channel.mention}.")
        await interaction.response.send_message(msg, ephemeral=True)
        await log_mod(interaction.guild,
                      f"🐢 **Slowmode:** {interaction.user} set slowmode to "
                      f"{seconds}s in {interaction.channel.mention}.")

    # -- /lock ----------------------------------------------------------------
    @tree.command(name="lock", description="Lock this channel (@everyone can't send messages).")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def lock(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_channels:
            await _deny(interaction, "Manage Channels")
            return
        try:
            await interaction.channel.set_permissions(
                interaction.guild.default_role, send_messages=False)
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't lock this channel — check I have Manage Channels.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Lock failed: {e}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🔒 Locked {interaction.channel.mention}.", ephemeral=True)
        await log_mod(interaction.guild,
                      f"🔒 **Lock:** {interaction.user} locked "
                      f"{interaction.channel.mention}.")

    # -- /unlock --------------------------------------------------------------
    @tree.command(name="unlock", description="Unlock this channel (@everyone can send messages).")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def unlock(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_channels:
            await _deny(interaction, "Manage Channels")
            return
        try:
            await interaction.channel.set_permissions(
                interaction.guild.default_role, send_messages=True)
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't unlock this channel — check I have Manage Channels.",
                ephemeral=True)
            return
        except Exception as e:
            await interaction.response.send_message(f"Unlock failed: {e}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🔓 Unlocked {interaction.channel.mention}.", ephemeral=True)
        await log_mod(interaction.guild,
                      f"🔓 **Unlock:** {interaction.user} unlocked "
                      f"{interaction.channel.mention}.")
