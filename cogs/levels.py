"""Levelling module: XP from chatting, ranks, leaderboard, level roles.

XP / level formula
------------------
    level = floor(sqrt(xp / 100))

So the total XP needed to *reach* level L is ``100 * L**2``:

    level  0:     0 XP
    level  1:   100 XP
    level  2:   400 XP
    level  3:   900 XP
    level  4:  1600 XP
    level 10: 10000 XP

XP to the next level from level L with ``xp`` total XP is
``100 * (L + 1)**2 - xp``.

XP gain per message: a random integer between
``xp_per_message_min`` and ``xp_per_message_max`` (guild settings,
defaults 5-15), multiplied by ``xp_rate`` (default 1.0), rounded down.
One gain per user per 60 seconds (in-memory cooldown, keyed by
``(guild_id, user_id)``) so spamming messages does not farm XP.

Interface used by core
-----------------------
    async def on_message_xp(message)   # called by core on every message
    def setup(tree, db, client)        # registers the slash commands
"""
import math
import random
import time

import discord
from discord import app_commands

import db as dbmod

# In-memory per-user XP cooldown: (guild_id, user_id) -> monotonic timestamp
# of the last XP gain. 60 seconds between gains.
_XP_COOLDOWN_SECONDS = 60
_last_xp_gain: dict[tuple[int, int], float] = {}


def level_for_xp(xp: int) -> int:
    """Level for a total XP amount: floor(sqrt(xp / 100))."""
    if xp <= 0:
        return 0
    return math.floor(math.sqrt(xp / 100))


def xp_for_level(level: int) -> int:
    """Total XP needed to reach `level` (100 * level**2)."""
    return 100 * level * level


def xp_to_next_level(xp: int) -> int:
    """XP still needed to reach the next level from `xp` total XP."""
    return xp_for_level(level_for_xp(xp) + 1) - xp


async def on_message_xp(message: discord.Message) -> None:
    """Award chat XP. Called by core on every message.

    Ignores bots and DMs. Does nothing when levels are disabled for
    the guild. At most one XP gain per user per 60 seconds.
    On level-up, sends a congratulatory message in the channel and
    grants the role mapped to the new level in the ``level_roles``
    table, if one exists and the bot is able to assign it.
    """
    # Ignore bots (including ourselves) and DMs (no guild).
    if message.author.bot or message.guild is None:
        return

    guild_id = message.guild.id
    user_id = message.author.id

    settings = dbmod.get_guild_settings(guild_id)
    if not settings.get("levels_enabled", 1):
        return

    now = time.monotonic()
    key = (guild_id, user_id)
    last = _last_xp_gain.get(key, 0.0)
    if now - last < _XP_COOLDOWN_SECONDS:
        return
    _last_xp_gain[key] = now

    xp_min = int(settings.get("xp_per_message_min") or 5)
    xp_max = int(settings.get("xp_per_message_max") or 15)
    if xp_max < xp_min:
        xp_min, xp_max = xp_max, xp_min
    rate = float(settings.get("xp_rate") or 1.0)
    gained = int(random.randint(xp_min, xp_max) * rate)
    if gained <= 0:
        return

    user = dbmod.get_user(guild_id, user_id)
    old_xp = int(user.get("xp") or 0)
    old_level = level_for_xp(old_xp)
    new_xp = old_xp + gained
    new_level = level_for_xp(new_xp)
    dbmod.update_user(guild_id, user_id, xp=new_xp, level=new_level)

    if new_level <= old_level:
        return

    # Level-up: congratulate in channel.
    try:
        await message.channel.send(
            f"🎉 {message.author.mention} leveled up to **level {new_level}**!"
        )
    except (discord.Forbidden, discord.HTTPException):
        pass

    # Grant the role mapped to the new level, if any and if we can.
    conn = dbmod.get_conn()
    try:
        row = conn.execute(
            "SELECT role_id FROM level_roles WHERE guild_id=? AND level=?",
            (guild_id, new_level),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return
    role = message.guild.get_role(int(row["role_id"]))
    if role is None:
        return
    me = message.guild.me
    if me is None or not me.guild_permissions.manage_roles:
        return
    if role >= me.top_role:
        return  # can't assign roles above our own highest role
    try:
        await message.author.add_roles(role, reason=f"Reached level {new_level}")
    except (discord.Forbidden, discord.HTTPException):
        pass


def setup(tree: app_commands.CommandTree, db, client: discord.Client) -> None:
    """Register the levelling slash commands on `tree`.

    Commands: /rank, /leaderboard, /setlevelrole (admin), /setxprate (admin).
    `db` is the shared db module (same helpers as db.py); `client` is
    the bot client (currently unused, kept for a uniform cog interface).
    """

    @tree.command(name="rank", description="Show your level, XP and rank in this server.")
    @app_commands.describe(user="Whose rank to show (defaults to you).")
    async def rank(interaction: discord.Interaction, user: discord.Member | None = None):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use /rank in a server.", ephemeral=True
            )
            return
        target = user or interaction.user
        data = db.get_user(interaction.guild.id, target.id)
        xp = int(data.get("xp") or 0)
        level = level_for_xp(xp)
        # Rank position: 1 + number of users in this guild with more XP.
        conn = db.get_conn()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE guild_id=? AND xp>?",
                (interaction.guild.id, xp),
            ).fetchone()
        finally:
            conn.close()
        position = int(row["c"]) + 1
        embed = discord.Embed(
            title=f"{target.display_name}'s rank",
            colour=discord.Colour.blurple(),
        )
        embed.add_field(name="Level", value=str(level), inline=True)
        embed.add_field(name="XP", value=str(xp), inline=True)
        embed.add_field(name="Rank", value=f"#{position}", inline=True)
        embed.add_field(
            name="XP to next level",
            value=f"{xp_to_next_level(xp)} XP (level {level + 1} at {xp_for_level(level + 1)} XP)",
            inline=False,
        )
        await interaction.response.send_message(embed=embed)

    @tree.command(name="leaderboard", description="Show the top 10 users by XP in this server.")
    async def leaderboard(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use /leaderboard in a server.", ephemeral=True
            )
            return
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT user_id, xp FROM users WHERE guild_id=? ORDER BY xp DESC LIMIT 10",
                (interaction.guild.id,),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            await interaction.response.send_message(
                "Nobody has earned any XP here yet — start chatting!"
            )
            return
        lines = []
        for i, row in enumerate(rows, start=1):
            member = interaction.guild.get_member(int(row["user_id"]))
            name = member.display_name if member else f"<@{int(row['user_id'])}>"
            xp = int(row["xp"])
            lines.append(f"**{i}.** {name} — level {level_for_xp(xp)} ({xp} XP)")
        embed = discord.Embed(
            title=f"🏆 {interaction.guild.name} leaderboard",
            description="\n".join(lines),
            colour=discord.Colour.gold(),
        )
        await interaction.response.send_message(embed=embed)

    @tree.command(name="setlevelrole", description="Set the role granted when someone reaches a level. (Admin only)")
    @app_commands.describe(level="The level that grants the role.", role="The role to grant at that level.")
    async def setlevelrole(interaction: discord.Interaction, level: int, role: discord.Role):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use /setlevelrole in a server.", ephemeral=True
            )
            return
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "You need Administrator permission to use this command.", ephemeral=True
            )
            return
        if level < 1:
            await interaction.response.send_message(
                "Level must be 1 or higher.", ephemeral=True
            )
            return
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO level_roles (guild_id, level, role_id) VALUES (?, ?, ?)",
                (interaction.guild.id, level, role.id),
            )
            conn.commit()
        finally:
            conn.close()
        await interaction.response.send_message(
            f"Members who reach **level {level}** will now get the {role.mention} role."
        )

    @tree.command(name="setxprate", description="Set the XP multiplier for chat messages. (Admin only)")
    @app_commands.describe(rate="XP multiplier, e.g. 1.0 is normal, 2.0 is double XP.")
    async def setxprate(interaction: discord.Interaction, rate: float):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use /setxprate in a server.", ephemeral=True
            )
            return
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "You need Administrator permission to use this command.", ephemeral=True
            )
            return
        if rate <= 0 or rate > 10:
            await interaction.response.send_message(
                "Rate must be between 0.1 and 10.", ephemeral=True
            )
            return
        db.update_guild_settings(interaction.guild.id, xp_rate=rate)
        await interaction.response.send_message(
            f"XP rate set to **{rate}x**."
        )
