"""Economy module: coins, daily rewards, work, shop, transfers.

Coin amounts / cooldowns
-------------------------
- /daily: once per 24h. Reward = 100 coins + a streak bonus of
  10 coins per streak day beyond the first, capped at +100
  (so 100 coins on day 1, 110 on day 2, ... 200 from day 11 on).
  Streak increments if the previous /daily was yesterday (calendar
  day, UTC); otherwise the streak resets to 1.
- /work: once per hour (3600s cooldown). Pays a random 20-100 coins,
  with a random job flavour text.
- /buy: pays the shop item's listed price; grants the item's role
  (if it has one) to the buyer.
- /give: transfers coins between members; the giver must have
  enough, cannot give to themselves, amount must be > 0.

All economy commands refuse to run when ``economy_enabled`` is off
in the guild's settings.

Interface used by core
-----------------------
    def setup(tree, db, client)   # registers the slash commands
"""
import random
import time
from datetime import datetime, timezone

import discord
from discord import app_commands

DAILY_BASE_COINS = 100
DAILY_STREAK_BONUS_PER_DAY = 10
DAILY_STREAK_BONUS_CAP = 100
DAILY_COOLDOWN_SECONDS = 24 * 3600  # 86400

WORK_COOLDOWN_SECONDS = 3600  # 1 hour
WORK_PAY_MIN = 20
WORK_PAY_MAX = 100

WORK_JOBS = [
    ("flipped burgers at the local diner", "🍔"),
    ("delivered pizzas across town", "🍕"),
    ("walked the neighbour's dog", "🐕"),
    ("washed cars in the driveway", "🚗"),
    ("stocked shelves at the supermarket", "🛒"),
    ("fixed a leaky tap for a customer", "🔧"),
    ("streamed for three hours straight", "🎮"),
    ("mowed three lawns before lunch", "🌱"),
    ("helped move a piano up two flights of stairs", "🎹"),
    ("sold lemonade at a roadside stand", "🍋"),
    ("debugged a coworker's code", "💻"),
    ("guarded the village treasure chest", "🗝️"),
]


def daily_reward_for_streak(streak: int) -> int:
    """Coins for a /daily at the given streak: 100 + 10/streak day, capped at 200."""
    bonus = min(DAILY_STREAK_BONUS_PER_DAY * max(streak - 1, 0), DAILY_STREAK_BONUS_CAP)
    return DAILY_BASE_COINS + bonus


def _day_utc(timestamp: int) -> datetime.date:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).date()


def _economy_enabled(db, guild_id: int) -> bool:
    return bool(db.get_guild_settings(guild_id).get("economy_enabled", 1))


def setup(tree: app_commands.CommandTree, db, client: discord.Client) -> None:
    """Register the economy slash commands on `tree`.

    Commands: /balance, /daily, /work, /shop, /addshopitem (admin),
    /buy, /give. `db` is the shared db module (same helpers as db.py);
    `client` is the bot client (currently unused, kept for a uniform
    cog interface).
    """

    async def _require_guild_and_economy(interaction: discord.Interaction):
        """Return True if in a guild with economy enabled, else reply and return False."""
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use economy commands in a server.", ephemeral=True
            )
            return False
        if not _economy_enabled(db, interaction.guild.id):
            await interaction.response.send_message(
                "The economy is disabled in this server.", ephemeral=True
            )
            return False
        return True

    @tree.command(name="balance", description="Show your coin balance (or another member's).")
    @app_commands.describe(user="Whose balance to show (defaults to you).")
    async def balance(interaction: discord.Interaction, user: discord.Member | None = None):
        if not await _require_guild_and_economy(interaction):
            return
        target = user or interaction.user
        data = db.get_user(interaction.guild.id, target.id)
        coins = int(data.get("coins") or 0)
        await interaction.response.send_message(
            f"💰 {target.display_name} has **{coins}** coins."
        )

    @tree.command(name="daily", description="Claim your daily coins — once every 24 hours, with a streak bonus.")
    async def daily(interaction: discord.Interaction):
        if not await _require_guild_and_economy(interaction):
            return
        guild_id = interaction.guild.id
        user_id = interaction.user.id
        now = int(time.time())
        data = db.get_user(guild_id, user_id)
        last_daily = int(data.get("last_daily") or 0)
        streak = int(data.get("daily_streak") or 0)

        if last_daily and now - last_daily < DAILY_COOLDOWN_SECONDS:
            remaining = DAILY_COOLDOWN_SECONDS - (now - last_daily)
            hours, rem = divmod(remaining, 3600)
            minutes, seconds = divmod(rem, 60)
            await interaction.response.send_message(
                f"You've already claimed your daily reward. Come back in "
                f"**{hours}h {minutes}m {seconds}s**.",
                ephemeral=True,
            )
            return

        # Streak: +1 if the last claim was yesterday (UTC calendar day),
        # otherwise reset to 1 (first claim ever, or a missed day).
        if last_daily and (_day_utc(now) - _day_utc(last_daily)).days == 1:
            streak += 1
        else:
            streak = 1

        reward = daily_reward_for_streak(streak)
        coins = int(data.get("coins") or 0) + reward
        db.update_user(guild_id, user_id, coins=coins, last_daily=now, daily_streak=streak)
        await interaction.response.send_message(
            f"🎁 {interaction.user.mention} claimed **{reward}** coins "
            f"(100 base + {reward - DAILY_BASE_COINS} streak bonus)!\n"
            f"🔥 Streak: **{streak} day(s)** — balance: **{coins}** coins."
        )

    @tree.command(name="work", description="Work a shift for 20–100 coins. Once per hour.")
    async def work(interaction: discord.Interaction):
        if not await _require_guild_and_economy(interaction):
            return
        guild_id = interaction.guild.id
        user_id = interaction.user.id
        now = int(time.time())
        data = db.get_user(guild_id, user_id)
        last_work = int(data.get("last_work") or 0)

        if last_work and now - last_work < WORK_COOLDOWN_SECONDS:
            remaining = WORK_COOLDOWN_SECONDS - (now - last_work)
            minutes, seconds = divmod(remaining, 60)
            await interaction.response.send_message(
                f"You're tired — take a break! You can work again in "
                f"**{minutes}m {seconds}s**.",
                ephemeral=True,
            )
            return

        pay = random.randint(WORK_PAY_MIN, WORK_PAY_MAX)
        job, emoji = random.choice(WORK_JOBS)
        coins = int(data.get("coins") or 0) + pay
        db.update_user(guild_id, user_id, coins=coins, last_work=now)
        await interaction.response.send_message(
            f"{emoji} {interaction.user.mention} {job} and earned **{pay}** coins!\n"
            f"Balance: **{coins}** coins."
        )

    @tree.command(name="shop", description="List the items for sale in this server's shop.")
    async def shop(interaction: discord.Interaction):
        if not await _require_guild_and_economy(interaction):
            return
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT name, price, role_id, description FROM shop_items "
                "WHERE guild_id=? ORDER BY price ASC",
                (interaction.guild.id,),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            await interaction.response.send_message(
                "The shop is empty — an admin can add items with /addshopitem."
            )
            return
        lines = []
        for row in rows:
            role_part = ""
            if row["role_id"]:
                role = interaction.guild.get_role(int(row["role_id"]))
                role_part = f" — grants {role.mention}" if role else " — grants a role"
            desc = f" — {row['description']}" if row["description"] else ""
            lines.append(f"**{row['name']}** — {int(row['price'])} coins{role_part}{desc}")
        embed = discord.Embed(
            title=f"🛒 {interaction.guild.name} shop",
            description="\n".join(lines),
            colour=discord.Colour.green(),
        )
        embed.set_footer(text="Buy something with /buy <item name>")
        await interaction.response.send_message(embed=embed)

    @tree.command(name="addshopitem", description="Add an item to the shop. (Admin only)")
    @app_commands.describe(
        name="Item name (what buyers type in /buy).",
        price="Price in coins.",
        role="Optional role buyers get when they purchase this item.",
        description="Optional short description shown in /shop.",
    )
    async def addshopitem(
        interaction: discord.Interaction,
        name: str,
        price: int,
        role: discord.Role | None = None,
        description: str | None = None,
    ):
        if not await _require_guild_and_economy(interaction):
            return
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "You need Administrator permission to use this command.", ephemeral=True
            )
            return
        if price < 0:
            await interaction.response.send_message(
                "Price can't be negative.", ephemeral=True
            )
            return
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO shop_items (guild_id, name, price, role_id, description) "
                "VALUES (?, ?, ?, ?, ?)",
                (interaction.guild.id, name, price, role.id if role else None,
                 description or ""),
            )
            conn.commit()
        finally:
            conn.close()
        role_part = f" granting {role.mention}" if role else ""
        await interaction.response.send_message(
            f"Added **{name}** to the shop for **{price}** coins{role_part}."
        )

    @tree.command(name="buy", description="Buy an item from the shop.")
    @app_commands.describe(item_name="The exact name of the shop item to buy.")
    async def buy(interaction: discord.Interaction, item_name: str):
        if not await _require_guild_and_economy(interaction):
            return
        guild_id = interaction.guild.id
        user_id = interaction.user.id
        conn = db.get_conn()
        try:
            row = conn.execute(
                "SELECT name, price, role_id, description FROM shop_items "
                "WHERE guild_id=? AND name=? COLLATE NOCASE",
                (guild_id, item_name),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            await interaction.response.send_message(
                f"No shop item called **{item_name}** — check the list with /shop.",
                ephemeral=True,
            )
            return
        price = int(row["price"])
        data = db.get_user(guild_id, user_id)
        coins = int(data.get("coins") or 0)
        if coins < price:
            await interaction.response.send_message(
                f"You need **{price}** coins for **{row['name']}** but you only have "
                f"**{coins}**. Earn more with /daily or /work.",
                ephemeral=True,
            )
            return

        role = None
        if row["role_id"]:
            role = interaction.guild.get_role(int(row["role_id"]))
            if role is not None and role in interaction.user.roles:
                await interaction.response.send_message(
                    f"You already have the {role.mention} role.",
                    ephemeral=True,
                )
                return

        db.update_user(guild_id, user_id, coins=coins - price)
        if role is not None:
            try:
                await interaction.user.add_roles(role, reason=f"Bought {row['name']} from shop")
            except (discord.Forbidden, discord.HTTPException):
                # Coins already deducted; still confirm the purchase and
                # tell the buyer the role could not be applied.
                await interaction.response.send_message(
                    f"You bought **{row['name']}** for **{price}** coins, but I "
                    f"couldn't give you the {role.mention} role — ask an admin. "
                    f"Balance: **{coins - price}** coins."
                )
                return
        role_part = f" and got the {role.mention} role" if role is not None else ""
        await interaction.response.send_message(
            f"✅ {interaction.user.mention} bought **{row['name']}** for "
            f"**{price}** coins{role_part}! Balance: **{coins - price}** coins."
        )

    @tree.command(name="give", description="Give some of your coins to another member.")
    @app_commands.describe(user="Who to give coins to.", amount="How many coins to give.")
    async def give(interaction: discord.Interaction, user: discord.Member, amount: int):
        if not await _require_guild_and_economy(interaction):
            return
        if user.id == interaction.user.id:
            await interaction.response.send_message(
                "You can't give coins to yourself.", ephemeral=True
            )
            return
        if user.bot:
            await interaction.response.send_message(
                "You can't give coins to a bot.", ephemeral=True
            )
            return
        if amount <= 0:
            await interaction.response.send_message(
                "Amount must be more than 0.", ephemeral=True
            )
            return
        guild_id = interaction.guild.id
        giver = db.get_user(guild_id, interaction.user.id)
        giver_coins = int(giver.get("coins") or 0)
        if giver_coins < amount:
            await interaction.response.send_message(
                f"You only have **{giver_coins}** coins — you can't give **{amount}**.",
                ephemeral=True,
            )
            return
        receiver = db.get_user(guild_id, user.id)
        receiver_coins = int(receiver.get("coins") or 0)
        db.update_user(guild_id, interaction.user.id, coins=giver_coins - amount)
        db.update_user(guild_id, user.id, coins=receiver_coins + amount)
        await interaction.response.send_message(
            f"💸 {interaction.user.mention} gave **{amount}** coins to {user.mention}!\n"
            f"{interaction.user.display_name}: **{giver_coins - amount}** coins • "
            f"{user.display_name}: **{receiver_coins + amount}** coins."
        )
