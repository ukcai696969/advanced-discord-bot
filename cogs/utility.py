"""Utility cog for the advanced Discord bot — slash commands only.

Commands (all registered on the app-command ``tree`` by :func:`setup`):
    /poll, /remindme, /userinfo, /serverinfo, /avatar,
    /ticket, /closeticket, /suggest, /setsuggestions

No prefix commands, no ``commands.Bot``, no hardcoded token.

Core integration — the two signatures the core bot needs::

    def setup(tree, db, client):
        '''Register every command in this module on ``tree``.
        ``db`` is the shared ``db.py`` module (``get_conn``,
        ``get_guild_settings``, ``update_guild_settings``, ``now``).
        ``client`` is the ``discord.Client`` (kept for the reminder
        loop and for fetching users/channels).'''

    async def check_reminders(client):
        '''Fetch due reminders from the ``reminders`` table, DM each
        user, and delete the row. Returns the number of reminders
        processed. The core bot should call this on a loop, e.g.
        every 60 seconds: ``await check_reminders(client)``.
        A reminder whose DM fails (closed DMs) is still deleted
        after one fallback attempt in its origin channel, so a bad
        row can never spam the loop forever.'''

How each feature works
----------------------
Polls
    One vote per user. Clicking a different option button moves that
    user's vote; clicking the same option again removes it.
    Votes live in-memory in ``_ACTIVE_POLLS`` *and* are persisted on
    every click to the ``polls`` table (``votes`` JSON column:
    ``{str(user_id): option_index}``), so a restart keeps the tally
    even though the buttons themselves are in-memory views.
    The poll ends after 60 seconds (``discord.ui.View`` timeout) or
    when the poll creator clicks **End Poll**: buttons are disabled
    and the embed is replaced with the final results.

Reminders
    ``/remindme`` stores ``(user_id, guild_id, channel_id, text,
    remind_at = now + minutes * 60)`` in ``reminders``. Nothing is
    scheduled here — :func:`check_reminders` (called by the core
    loop) does the delivery.

Tickets
    ``/ticket`` checks ``guild_settings.tickets_enabled`` and refuses
    if the user already has an open ticket. It creates a private
    text channel ``ticket-<username>`` (only the user, staff with
    Manage Channels, and the bot can see it; placed in
    ``ticket_category_id`` when configured), stores a row in
    ``tickets``, and posts an intro message with a **Close Ticket**
    button. Closing — via the button or ``/closeticket`` — posts a
    short transcript (last ~50 messages, oldest first) to the
    channel, marks the ticket ``closed`` in the DB, then deletes
    the channel after ~5 seconds.

Suggestions
    ``/suggest`` posts to ``guild_settings.suggestions_channel_id``
    when set, otherwise the current channel. The ``suggestions``
    table has only ``upvotes``/``downvotes`` count columns (no
    per-user column), so one-vote-per-user is enforced in-memory
    in ``_SUGGESTION_VOTES`` (``{suggestion_id: {user_id: "up"|"down"}}``)
    and the counts are persisted on every click. That means counts
    survive a restart but the per-user map does not — after a
    restart a user could vote again on an old suggestion.
    ``/setsuggestions`` (admin only) stores the target channel.
"""

import asyncio
import io
import json
import re
import time

import discord
from discord import app_commands

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------

_DB = None            # set by setup() to the shared db.py module
_POLL_SECONDS = 60    # poll lifetime
_TICKET_CLOSE_DELAY = 5  # seconds between transcript post and channel delete

# message_id -> {"poll_id", "guild_id", "creator_id", "question",
#                "options": [...], "votes": {str(user_id): int}, "ended": bool}
_ACTIVE_POLLS = {}

# suggestion_id -> {user_id: "up" | "down"}  (see module docstring: the
# suggestions table stores counts only, so per-user enforcement is in-memory)
_SUGGESTION_VOTES = {}


def _db():
    """Return the db module passed to setup(), importing db.py as fallback."""
    global _DB
    if _DB is None:
        try:
            from .. import db as _db_module  # package import, when loaded as a cog
        except ImportError:
            import db as _db_module  # top-level import, db.py on sys.path
        _DB = _db_module
    return _DB


def _now():
    return int(time.time())


# ---------------------------------------------------------------------------
# Pure logic (no discord objects — testable offline)
# ---------------------------------------------------------------------------

def tally_votes(votes, num_options):
    """Count votes per option.

    ``votes`` maps ``str(user_id) -> option_index`` (as stored in the
    polls ``votes`` JSON column). Returns a list of ``num_options``
    counts; out-of-range / malformed entries are ignored.
    """
    counts = [0] * num_options
    for _user_id, idx in (votes or {}).items():
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < num_options:
            counts[idx] += 1
    return counts


def apply_vote(votes, user_id, option_index):
    """Apply one click to a votes dict; returns ``(new_votes, changed)``.

    Clicking the same option again removes the vote (toggle off);
    clicking another option moves the vote. Does not mutate the input.
    """
    new_votes = dict(votes or {})
    key = str(user_id)
    if new_votes.get(key) == option_index:
        del new_votes[key]
    else:
        new_votes[key] = option_index
    return new_votes, True


def apply_suggestion_vote(vote_map, user_id, direction):
    """Apply one 👍/👎 click; returns ``(new_map, upvotes, downvotes)``.

    Same direction again removes the vote; the other direction switches it.
    ``vote_map`` is ``{user_id: "up" | "down"}``.
    """
    new_map = dict(vote_map or {})
    if new_map.get(user_id) == direction:
        del new_map[user_id]
    else:
        new_map[user_id] = direction
    ups = sum(1 for v in new_map.values() if v == "up")
    downs = sum(1 for v in new_map.values() if v == "down")
    return new_map, ups, downs


def poll_results_lines(options, votes):
    """Human-readable result lines, e.g. ``"🍕 Pizza — 3 votes (60%)"``."""
    counts = tally_votes(votes, len(options))
    total = sum(counts)
    lines = []
    for option, count in zip(options, counts):
        pct = (count / total * 100) if total else 0
        bar = "█" * int(pct // 10) + "░" * (10 - int(pct // 10))
        lines.append(f"{bar} {option} — **{count}** vote{'s' if count != 1 else ''} ({pct:.0f}%)")
    return lines, total


# ---------------------------------------------------------------------------
# Polls
# ---------------------------------------------------------------------------

def _poll_embed(question, options, votes, *, ended=False, creator=None):
    lines, total = poll_results_lines(options, votes)
    title = f"📊 {question}"
    if ended:
        title += " — Final results"
    embed = discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "No options.",
        colour=discord.Colour.blurple(),
    )
    embed.add_field(name="Total votes", value=str(total), inline=True)
    embed.add_field(
        name="Status",
        value="Closed" if ended else f"Open — ends in {_POLL_SECONDS}s or when the creator ends it",
        inline=True,
    )
    if creator is not None:
        embed.set_footer(text=f"Poll by {creator}")
    return embed


def _save_poll_votes(poll_id, votes):
    conn = _db().get_conn()
    try:
        conn.execute("UPDATE polls SET votes=? WHERE id=?", (json.dumps(votes), poll_id))
        conn.commit()
    finally:
        conn.close()


class _PollView(discord.ui.View):
    def __init__(self, poll_id, question, options, creator_id):
        super().__init__(timeout=_POLL_SECONDS)
        self.poll_id = poll_id
        self.question = question
        self.options = options
        self.creator_id = creator_id
        self.message = None  # set after the response message is sent
        self.ended = False
        for idx, option in enumerate(options):
            self.add_item(_PollButton(idx, option))
        self.add_item(_EndPollButton())

    def _state(self):
        return _ACTIVE_POLLS.get(self.message.id if self.message else -1, {})

    async def _refresh(self, interaction):
        state = _ACTIVE_POLLS.get(self.message.id) if self.message else None
        if state is None:
            return
        creator = None
        try:
            creator = (await interaction.client.fetch_user(state["creator_id"])).display_name
        except Exception:
            creator = None
        embed = _poll_embed(
            state["question"], state["options"], state["votes"],
            ended=state["ended"], creator=creator,
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def end_poll(self, interaction=None):
        """Disable all buttons and show final results (idempotent)."""
        if self.ended or self.message is None:
            return
        self.ended = True
        state = _ACTIVE_POLLS.get(self.message.id)
        if state is not None:
            state["ended"] = True
        for child in self.children:
            child.disabled = True
        creator = None
        if state is not None:
            try:
                creator = (await self.message.guild.fetch_member(state["creator_id"])).display_name \
                    if self.message.guild else None
            except Exception:
                creator = None
        embed = _poll_embed(
            self.question, self.options,
            state["votes"] if state else {},
            ended=True, creator=creator,
        )
        try:
            if interaction is not None:
                await interaction.response.edit_message(embed=embed, view=self)
            else:
                await self.message.edit(embed=embed, view=self)
        except Exception:
            pass
        self.stop()

    async def on_timeout(self):
        await self.end_poll()


class _PollButton(discord.ui.Button):
    def __init__(self, index, label):
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary,
                         custom_id=f"poll_opt_{index}")
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        view: _PollView = self.view
        if view.ended or view.message is None:
            await interaction.response.send_message("This poll is closed.", ephemeral=True)
            return
        state = _ACTIVE_POLLS.get(view.message.id)
        if state is None:
            await interaction.response.send_message("This poll is no longer tracked.", ephemeral=True)
            return
        state["votes"], _ = apply_vote(state["votes"], interaction.user.id, self.index)
        _save_poll_votes(view.poll_id, state["votes"])
        await view._refresh(interaction)


class _EndPollButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="End Poll", style=discord.ButtonStyle.danger,
                         custom_id="poll_end")

    async def callback(self, interaction: discord.Interaction):
        view: _PollView = self.view
        state = _ACTIVE_POLLS.get(view.message.id) if view.message else None
        if state is not None and interaction.user.id != state["creator_id"]:
            await interaction.response.send_message(
                "Only the poll creator can end this poll early.", ephemeral=True)
            return
        await view.end_poll(interaction)


# ---------------------------------------------------------------------------
# Reminders — helper the core loop calls
# ---------------------------------------------------------------------------

async def check_reminders(client):
    """Deliver due reminders.

    Fetch every row in ``reminders`` with ``remind_at <= now``, DM the
    user (falling back to a mention in the origin channel if DMs are
    closed), then delete the row. Returns the number processed.
    The core bot should call this regularly, e.g. every 60 seconds::

        @tasks.loop(seconds=60)
        async def reminder_loop():
            await check_reminders(client)
    """
    db = _db()
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE remind_at <= ? ORDER BY remind_at",
            (_now(),)).fetchall()
        due = [dict(r) for r in rows]
    finally:
        conn.close()

    for row in due:
        delivered = False
        user = None
        try:
            user = client.get_user(row["user_id"]) or await client.fetch_user(row["user_id"])
        except Exception:
            user = None
        if user is not None:
            embed = discord.Embed(
                title="⏰ Reminder",
                description=row["text"],
                colour=discord.Colour.gold(),
            )
            embed.set_footer(text=f"Set <t:{row['created_at']}:R>")
            try:
                await user.send(embed=embed)
                delivered = True
            except Exception:
                delivered = False
        if not delivered:
            # Fallback: mention in the channel the reminder was set in.
            try:
                channel = client.get_channel(row["channel_id"]) \
                    or await client.fetch_channel(row["channel_id"])
                if channel is not None:
                    await channel.send(
                        f"<@{row['user_id']}> ⏰ Reminder (your DMs are closed): {row['text']}")
            except Exception:
                pass
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM reminders WHERE id=?", (row["id"],))
            conn.commit()
        finally:
            conn.close()
    return len(due)


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

def _ticket_channel_name(username):
    clean = re.sub(r"[^a-z0-9-]", "-", username.lower()).strip("-") or "user"
    return f"ticket-{clean}"[:90]


def _transcript_text(messages):
    """messages: oldest-first list of discord.Message; returns plain text."""
    lines = []
    for msg in messages:
        author = getattr(msg.author, "display_name", str(msg.author))
        content = msg.content or ("[embed/attachment]" if (msg.embeds or msg.attachments) else "")
        lines.append(f"[{msg.created_at:%Y-%m-%d %H:%M}] {author}: {content}")
    return "\n".join(lines) or "(no messages)"


async def _close_ticket_channel(channel, closed_by, *, guild_id):
    """Post transcript, mark ticket closed in DB, delete channel after a delay.

    Shared by the Close Ticket button and /closeticket. Returns True on success.
    """
    db = _db()
    messages = [m async for m in channel.history(limit=50)]
    messages.reverse()  # oldest first
    text = _transcript_text(messages)
    transcript = f"Ticket transcript — #{channel.name} (closed by {closed_by})\n\n{text}"
    try:
        if len(transcript) <= 1900:
            await channel.send(f"```{transcript}```")
        else:
            await channel.send(
                "Ticket transcript:",
                file=discord.File(io.BytesIO(transcript.encode("utf-8")),
                                  filename=f"transcript-{channel.name}.txt"))
    except Exception:
        pass
    conn = db.get_conn()
    try:
        conn.execute(
            "UPDATE tickets SET status='closed' WHERE guild_id=? AND channel_id=? AND status='open'",
            (guild_id, channel.id))
        conn.commit()
    finally:
        conn.close()
    try:
        await channel.send(f"⏳ This ticket channel will be deleted in {_TICKET_CLOSE_DELAY} seconds.")
    except Exception:
        pass
    await asyncio.sleep(_TICKET_CLOSE_DELAY)
    try:
        await channel.delete(reason=f"Ticket closed by {closed_by}")
    except Exception:
        pass
    return True


class _CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger,
                       custom_id="ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if channel is None or interaction.guild is None:
            await interaction.response.send_message("Cannot close this ticket.", ephemeral=True)
            return
        db = _db()
        conn = db.get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND channel_id=? AND status='open'",
                (interaction.guild.id, channel.id)).fetchone()
        finally:
            conn.close()
        if row is None:
            await interaction.response.send_message("This channel is not an open ticket.", ephemeral=True)
            return
        await interaction.response.send_message("Closing this ticket…", ephemeral=True)
        await _close_ticket_channel(channel, str(interaction.user), guild_id=interaction.guild.id)


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------

def _suggestion_embed(text, author, ups, downs):
    embed = discord.Embed(
        title="💡 Suggestion",
        description=text,
        colour=discord.Colour.blurple(),
    )
    embed.add_field(name="👍 Upvotes", value=str(ups), inline=True)
    embed.add_field(name="👎 Downvotes", value=str(downs), inline=True)
    embed.set_author(name=str(author), icon_url=getattr(author, "display_avatar", None) and author.display_avatar.url)
    return embed


def _save_suggestion_counts(suggestion_id, ups, downs):
    conn = _db().get_conn()
    try:
        conn.execute("UPDATE suggestions SET upvotes=?, downvotes=? WHERE id=?",
                     (ups, downs, suggestion_id))
        conn.commit()
    finally:
        conn.close()


class _SuggestionView(discord.ui.View):
    def __init__(self, suggestion_id, text, author):
        super().__init__(timeout=None)  # suggestions stay votable indefinitely
        self.suggestion_id = suggestion_id
        self.text = text
        self.author = author

    async def _vote(self, interaction, direction):
        vote_map = _SUGGESTION_VOTES.setdefault(self.suggestion_id, {})
        vote_map, ups, downs = apply_suggestion_vote(vote_map, interaction.user.id, direction)
        _SUGGESTION_VOTES[self.suggestion_id] = vote_map
        _save_suggestion_counts(self.suggestion_id, ups, downs)
        for child in self.children:
            if getattr(child, "custom_id", None) == "suggest_up":
                child.label = f"👍 {ups}"
            elif getattr(child, "custom_id", None) == "suggest_down":
                child.label = f"👎 {downs}"
        await interaction.response.edit_message(
            embed=_suggestion_embed(self.text, self.author, ups, downs), view=self)

    @discord.ui.button(label="👍 0", style=discord.ButtonStyle.success,
                       custom_id="suggest_up")
    async def upvote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, "up")

    @discord.ui.button(label="👎 0", style=discord.ButtonStyle.danger,
                       custom_id="suggest_down")
    async def downvote(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, "down")


# ---------------------------------------------------------------------------
# setup(tree, db, client) — registers every command
# ---------------------------------------------------------------------------

def setup(tree, db, client):
    """Register all utility slash commands on ``tree``.

    Args:
        tree: ``discord.app_commands.CommandTree`` to register on.
        db: the shared ``db.py`` module (``get_conn``,
            ``get_guild_settings``, ``update_guild_settings``).
        client: the ``discord.Client`` (used by the reminder loop and
            for user/channel fetches).
    """
    global _DB
    _DB = db

    # -- /poll ---------------------------------------------------------------
    @tree.command(name="poll", description="Create a poll with up to 5 options (ends after 60s)")
    @app_commands.describe(
        question="The question to ask",
        option1="First option", option2="Second option",
        option3="Third option (optional)", option4="Fourth option (optional)",
        option5="Fifth option (optional)",
    )
    async def poll(interaction: discord.Interaction, question: str, option1: str,
                   option2: str, option3: str = None, option4: str = None,
                   option5: str = None):
        if interaction.guild is None:
            await interaction.response.send_message("Polls can only be created in a server.", ephemeral=True)
            return
        options = [o for o in (option1, option2, option3, option4, option5) if o]
        if len(options) < 2:
            await interaction.response.send_message("A poll needs at least 2 options.", ephemeral=True)
            return
        conn = db.get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO polls (guild_id, message_id, question, options, votes, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (interaction.guild.id, 0, question, json.dumps(options), "{}", _now()))
            poll_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()
        view = _PollView(poll_id, question, options, interaction.user.id)
        embed = _poll_embed(question, options, {}, creator=interaction.user.display_name)
        await interaction.response.send_message(embed=embed, view=view)
        message = await interaction.original_response()
        view.message = message
        _ACTIVE_POLLS[message.id] = {
            "poll_id": poll_id, "guild_id": interaction.guild.id,
            "creator_id": interaction.user.id, "question": question,
            "options": options, "votes": {}, "ended": False,
        }
        conn = db.get_conn()
        try:
            conn.execute("UPDATE polls SET message_id=? WHERE id=?", (message.id, poll_id))
            conn.commit()
        finally:
            conn.close()

    # -- /remindme -----------------------------------------------------------
    @tree.command(name="remindme", description="Remind yourself of something in a few minutes (DM)")
    @app_commands.describe(minutes="In how many minutes (1–10080, i.e. up to a week)",
                           text="What should I remind you about?")
    async def remindme(interaction: discord.Interaction, minutes: int, text: str):
        if minutes < 1 or minutes > 10080:
            await interaction.response.send_message(
                "Minutes must be between 1 and 10080 (up to a week).", ephemeral=True)
            return
        remind_at = _now() + minutes * 60
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO reminders (user_id, guild_id, channel_id, text, remind_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (interaction.user.id,
                 interaction.guild.id if interaction.guild else None,
                 interaction.channel_id, text, remind_at, _now()))
            conn.commit()
        finally:
            conn.close()
        await interaction.response.send_message(
            f"⏰ OK, I'll DM you in {minutes} minute{'s' if minutes != 1 else ''}: **{text}**",
            ephemeral=True)

    # -- /userinfo ------------------------------------------------------------
    @tree.command(name="userinfo", description="Show information about a user")
    @app_commands.describe(user="The user to look up (defaults to you)")
    async def userinfo(interaction: discord.Interaction, user: discord.Member = None):
        member = user or interaction.user
        # interaction.user may be a User, not a Member, outside a guild lookup;
        # in a guild, resolve to the Member for roles/joined date.
        if interaction.guild is not None and not isinstance(member, discord.Member):
            member = interaction.guild.get_member(member.id) or member
        embed = discord.Embed(
            title=f"{member.display_name}",
            description=f"{member.mention}" if hasattr(member, "mention") else str(member),
            colour=getattr(member, "colour", discord.Colour.blurple()),
        )
        avatar_url = member.display_avatar.url if hasattr(member, "display_avatar") else None
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)
        embed.add_field(name="Username", value=str(member), inline=True)
        embed.add_field(name="ID", value=str(member.id), inline=True)
        embed.add_field(name="Bot", value="Yes" if getattr(member, "bot", False) else "No", inline=True)
        embed.add_field(name="Account created",
                        value=discord.utils.format_dt(member.created_at, "F"), inline=True)
        joined = getattr(member, "joined_at", None)
        embed.add_field(name="Joined server",
                        value=discord.utils.format_dt(joined, "F") if joined else "—", inline=True)
        roles = getattr(member, "roles", [])
        role_names = [r.mention for r in roles if r.name != "@everyone"] if roles else []
        embed.add_field(name=f"Roles ({len(role_names)})",
                        value=" ".join(role_names) if role_names else "None", inline=False)
        top_role = getattr(member, "top_role", None)
        if top_role is not None:
            embed.add_field(name="Top role", value=top_role.mention, inline=True)
        await interaction.response.send_message(embed=embed)

    # -- /serverinfo ----------------------------------------------------------
    @tree.command(name="serverinfo", description="Show information about this server")
    async def serverinfo(interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        embed = discord.Embed(title=guild.name, colour=discord.Colour.blurple())
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.add_field(name="ID", value=str(guild.id), inline=True)
        embed.add_field(name="Owner", value=guild.owner.mention if guild.owner else "—", inline=True)
        embed.add_field(name="Created", value=discord.utils.format_dt(guild.created_at, "F"), inline=True)
        embed.add_field(name="Members", value=str(guild.member_count), inline=True)
        embed.add_field(name="Text channels", value=str(len(guild.text_channels)), inline=True)
        embed.add_field(name="Voice channels", value=str(len(guild.voice_channels)), inline=True)
        embed.add_field(name="Categories", value=str(len(guild.categories)), inline=True)
        embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
        embed.add_field(name="Boost level",
                        value=f"Level {guild.premium_tier} ({guild.premium_subscription_count or 0} boosts)",
                        inline=True)
        embed.add_field(name="Emojis", value=str(len(guild.emojis)), inline=True)
        await interaction.response.send_message(embed=embed)

    # -- /avatar ---------------------------------------------------------------
    @tree.command(name="avatar", description="Show a user's avatar (large)")
    @app_commands.describe(user="The user whose avatar to show (defaults to you)")
    async def avatar(interaction: discord.Interaction, user: discord.User = None):
        target = user or interaction.user
        url = target.display_avatar.with_size(1024).url
        embed = discord.Embed(title=f"{target.display_name}'s avatar", colour=discord.Colour.blurple())
        embed.set_image(url=url)
        embed.add_field(name="Download", value=f"[Open full size]({url})", inline=False)
        await interaction.response.send_message(embed=embed)

    # -- /ticket ---------------------------------------------------------------
    @tree.command(name="ticket", description="Open a private support ticket")
    @app_commands.describe(topic="What is the ticket about? (optional)")
    async def ticket(interaction: discord.Interaction, topic: str = None):
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Tickets can only be opened in a server.", ephemeral=True)
            return
        settings = db.get_guild_settings(guild.id)
        if not settings.get("tickets_enabled", 1):
            await interaction.response.send_message("Tickets are disabled in this server.", ephemeral=True)
            return
        conn = db.get_conn()
        try:
            existing = conn.execute(
                "SELECT channel_id FROM tickets WHERE guild_id=? AND user_id=? AND status='open'",
                (guild.id, interaction.user.id)).fetchone()
        finally:
            conn.close()
        if existing is not None:
            await interaction.response.send_message(
                f"You already have an open ticket: <#{existing['channel_id']}>", ephemeral=True)
            return
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                attach_files=True),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                manage_channels=True),
        }
        for role in guild.roles:
            if role.permissions.manage_channels and role != guild.default_role:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True)
        category = None
        if settings.get("ticket_category_id"):
            category = guild.get_channel(settings["ticket_category_id"])
        channel = await guild.create_text_channel(
            _ticket_channel_name(interaction.user.name),
            overwrites=overwrites, category=category,
            topic=(topic or "")[:1024] or None,
            reason=f"Ticket opened by {interaction.user}",
        )
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO tickets (guild_id, user_id, channel_id, topic, status, created_at)"
                " VALUES (?, ?, ?, ?, 'open', ?)",
                (guild.id, interaction.user.id, channel.id, topic or "", _now()))
            conn.commit()
        finally:
            conn.close()
        embed = discord.Embed(
            title=f"🎫 Ticket — {interaction.user.display_name}",
            description=(f"**Topic:** {topic}\n\n" if topic else "")
                        + "Staff will be with you shortly. Use the button below (or "
                          "`/closeticket`) to close this ticket.",
            colour=discord.Colour.green(),
        )
        await channel.send(f"{interaction.user.mention}", embed=embed, view=_CloseTicketView())
        await interaction.response.send_message(f"Ticket created: {channel.mention}", ephemeral=True)

    # -- /closeticket -----------------------------------------------------------
    @tree.command(name="closeticket", description="Close the ticket in this channel")
    async def closeticket(interaction: discord.Interaction):
        guild = interaction.guild
        channel = interaction.channel
        if guild is None or channel is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        conn = db.get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND channel_id=? AND status='open'",
                (guild.id, channel.id)).fetchone()
        finally:
            conn.close()
        if row is None:
            await interaction.response.send_message("This channel is not an open ticket.", ephemeral=True)
            return
        await interaction.response.send_message("Closing this ticket…", ephemeral=True)
        await _close_ticket_channel(channel, str(interaction.user), guild_id=guild.id)

    # -- /suggest ---------------------------------------------------------------
    @tree.command(name="suggest", description="Post a suggestion for the server to vote on")
    @app_commands.describe(text="Your suggestion")
    async def suggest(interaction: discord.Interaction, text: str):
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Suggestions can only be posted in a server.", ephemeral=True)
            return
        settings = db.get_guild_settings(guild.id)
        target = None
        if settings.get("suggestions_channel_id"):
            target = guild.get_channel(settings["suggestions_channel_id"])
        if target is None:
            target = interaction.channel
        conn = db.get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO suggestions (guild_id, user_id, message_id, text, upvotes, downvotes, created_at)"
                " VALUES (?, ?, ?, ?, 0, 0, ?)",
                (guild.id, interaction.user.id, 0, text, _now()))
            suggestion_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()
        view = _SuggestionView(suggestion_id, text, interaction.user)
        embed = _suggestion_embed(text, interaction.user, 0, 0)
        message = await target.send(embed=embed, view=view)
        conn = db.get_conn()
        try:
            conn.execute("UPDATE suggestions SET message_id=? WHERE id=?", (message.id, suggestion_id))
            conn.commit()
        finally:
            conn.close()
        if target.id == interaction.channel_id:
            await interaction.response.send_message("Suggestion posted below.", ephemeral=True)
        else:
            await interaction.response.send_message(
                f"Suggestion posted in {target.mention}.", ephemeral=True)

    # -- /setsuggestions ---------------------------------------------------------
    @tree.command(name="setsuggestions", description="Set the channel suggestions are posted to (admin only)")
    @app_commands.describe(channel="The channel to post suggestions in")
    @app_commands.checks.has_permissions(administrator=True)
    async def setsuggestions(interaction: discord.Interaction, channel: discord.TextChannel):
        db.update_guild_settings(interaction.guild.id, suggestions_channel_id=channel.id)
        await interaction.response.send_message(
            f"Suggestions will now be posted in {channel.mention}.", ephemeral=True)

    return tree
