# Advanced Discord Bot + Dashboard

An advanced Discord bot in Python with a web dashboard. **Slash commands only** — no `!` prefix commands, no music commands.

## Features

### Moderation (9 commands)
| Command | What it does |
|---|---|
| `/ban` | Ban a member (reason optional), logs to mod-log |
| `/kick` | Kick a member |
| `/timeout` | Timeout a member for 1–40320 minutes |
| `/warn` | Warn a member (stored in the database, DM'd if possible) |
| `/warnings` | List a member's warnings |
| `/purge` | Delete up to 100 messages, optionally by user and/or keyword |
| `/slowmode` | Set channel slowmode in seconds (0 = off) |
| `/lock` / `/unlock` | Lock/unlock the channel for @everyone |

**Auto-mod** (on by default, configurable in the dashboard): spam (5+ messages in 10s → delete + 10-min timeout), caps (>80% caps, >10 chars), links, and bad words (whole-word match). First offence: delete + warning. Repeat offence within an hour: 10-min timeout. Everything is logged to the mod-log channel.

### Levelling & economy
- **XP from chatting:** 5–15 XP per message (× XP rate), 60s cooldown. Level = `floor(sqrt(XP / 100))` — level 1 at 100 XP, level 2 at 400, level 10 at 10,000. Level-up message in-channel, plus role rewards.
- `/rank` — your level, XP, XP to next level, and rank in the server
- `/leaderboard` — top 10 by XP
- `/setlevelrole` (admin) — role granted at a level
- `/setxprate` (admin) — XP multiplier, 0.1–10
- `/balance`, `/daily` (100 coins + streak bonus up to 200, once per 24h), `/work` (20–100 coins, once per hour)
- `/shop`, `/addshopitem` (admin), `/buy`, `/give` — coins shop with role rewards, transfers between members

### Games & fun (8 commands)
| Command | What it does |
|---|---|
| `/tictactoe` | Invite a friend (Accept/Decline buttons, 60s timeout) or play vs unbeatable minimax AI. 3×3 button board, 5-min timeout |
| `/rps` | Rock / paper / scissors vs the bot |
| `/8ball` | Magic 8-Ball |
| `/coinflip` | Heads or tails |
| `/trivia` | Random question, 4 button answers, 30s timeout |
| `/wordle` | `/wordle` starts a game, `/wordle guess:<word>` plays — 6 attempts, 🟩🟨⬛ feedback, 30-word list |
| `/meme` | Random meme (built-in list, no API key) |
| `/quote` | Random quote (20 built-in) |

### Utility (9 commands)
| Command | What it does |
|---|---|
| `/poll` | Poll with up to 5 options, button voting (one vote per user, changeable), live counts, ends after 60s or via End Poll |
| `/remindme` | DM reminder in X minutes |
| `/userinfo` | User info embed (joined, roles, avatar, IDs) |
| `/serverinfo` | Server info embed |
| `/avatar` | Large avatar embed |
| `/ticket` | Open a private support ticket channel |
| `/closeticket` | Close a ticket (posts a transcript, then deletes the channel) |
| `/suggest` | Post a suggestion with 👍/👎 voting |
| `/setsuggestions` (admin) | Set the suggestions channel |

**Total: 37 slash commands.** No music commands, no `/rob`.

### Dashboard (http://localhost:8000)
FastAPI web dashboard, Discord OAuth2 login (`identify` + `guilds` scopes).
- Log in with Discord, pick a server you manage
- Toggle features per server: levels, economy, games, tickets, auto-mod
- Set mod-log channel, welcome channel/message, ticket category, suggestions channel
- Set XP rate and per-message XP range, auto-mod toggles and bad-words list
- Set level-role rewards
- Read-only views: warns, tickets, leaderboard, economy stats

The bot and the dashboard share the same SQLite database (`bot.db`).

## Project structure

```
advanced-discord-bot/
├── main.py              # RECOMMENDED entry point: bot + dashboard in ONE process
│                        #   (uvicorn in a background thread, bot on the main thread)
├── bot.py               # Bot only (discord.Client + CommandTree, slash only)
├── db.py                # Shared SQLite helpers (bot + dashboard)
├── requirements.txt
├── .env.example         # Copy to .env and fill in (never commit a real .env)
├── cogs/
│   ├── moderation.py    # /ban /kick /timeout /warn /warnings /purge /slowmode /lock /unlock + auto-mod
│   ├── levels.py        # XP, /rank /leaderboard /setlevelrole /setxprate
│   ├── economy.py       # /balance /daily /work /shop /addshopitem /buy /give
│   ├── games.py         # /tictactoe /rps /8ball /coinflip /trivia /wordle /meme /quote
│   └── utility.py       # /poll /remindme /userinfo /serverinfo /avatar /ticket /closeticket /suggest
└── dashboard/
    └── app.py           # FastAPI dashboard (http://localhost:8000)
```

## Hosting on Pterodactyl (one file, one process)

Pterodactyl runs a single startup command, so run **both** the bot and
the dashboard from one file:

```bash
python3 main.py
```

That starts the Discord bot on the main thread and the FastAPI
dashboard in a background thread in the same process, sharing the
same `bot.db`. **No second process and no separate `uvicorn ...`
command is needed.**

Pterodactyl setup:
1. Create a Python server (or a generic server with Python 3.11+),
   upload / clone this repo into it.
2. **Startup command:** `python3 main.py`
3. **Allocate one port** in the server's Network settings — that is
   the dashboard port. Set `DASHBOARD_PORT` to that allocated port
   (default 8000) in the server's variables / `.env`. If you leave
   `DASHBOARD_PORT` unset, Pterodactyl's `SERVER_PORT` is used
   automatically.
4. **Environment variables** (Pterodactyl variables, or in `.env`):
   `DISCORD_TOKEN`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`,
   `DASHBOARD_SECRET` (any long random string),
   `DASHBOARD_HOST=0.0.0.0`, `DASHBOARD_PORT=<allocated port>`.
   `DASHBOARD_PUBLIC_URL` is optional now — if unset, it is worked
   out automatically from Pterodactyl's `SERVER_IP` + `SERVER_PORT`
   (e.g. `http://195.58.134.231:6528`).
5. **⚠️ Do NOT set `DASHBOARD_HOST` to the node IP.** A container
   can only bind `0.0.0.0` (or `127.0.0.1`) — it has no interface
   with the node's public IP, so setting `DASHBOARD_HOST` to e.g.
   `195.58.134.231` makes uvicorn fail on startup with:
   `ERROR: could not bind on any address out of [('195.58.134.231', 6528)]`
   and the server shuts down. `main.py` now logs a warning and falls
   back to `0.0.0.0` if you do set it, but leave it at `0.0.0.0`.
   Pterodactyl forwards the allocated port to `0.0.0.0` for you.
   `SERVER_IP` is never used as a bind address — only to work out
   the public URL for the dashboard login (step 6).
6. **Dashboard login on Pterodactyl:** in the Discord Developer
   Portal → OAuth2 → Redirects, register exactly
   `<DASHBOARD_PUBLIC_URL>/callback`, e.g.
   `http://195.58.134.231:6528/callback` — it must match
   `DASHBOARD_PUBLIC_URL` exactly, or login will fail. Then open
   the dashboard at your `DASHBOARD_PUBLIC_URL` (or the allocated
   port on your node IP) and log in with Discord.
7. If `DISCORD_TOKEN` is missing, `main.py` still starts the
   dashboard (so you can see the setup page) and prints an error
   instead of exiting — set the token and restart the server.

### Troubleshooting: "Invalid OAuth2 redirect_uri" on login

Discord rejects the login if the redirect URI the dashboard sends
does not exactly match one registered in the Developer Portal.
Fix it in this order:
1. **Restart the Pterodactyl server after copying files.**
   Old code keeps running until you restart — copying a new
   `dashboard/app.py` over the old one does nothing on its own.
2. **Check the URI shown on the dashboard login page.** Open the
   dashboard (not logged in) and read the "Redirect URI this
   dashboard is sending to Discord" box — that is the exact URI
   being sent. Copy it from there, character for character.
3. **Compare it with the portal.** In the Developer Portal →
   OAuth2 → Redirects, that exact URI must be listed — same host,
   same port, no trailing slash, `/callback` at the end. If it
   differs, paste the URI from step 2 in and click **Save Changes**
   in the portal (adding it without saving does nothing).
4. **Same application?** Make sure the Client ID in your `.env`
   belongs to the same application whose Redirects page you are
   looking at — a URI registered on a different application will
   not count.
5. If the dashboard shows a `localhost` URI on Pterodactyl, the
   server is running old code or `SERVER_IP` was not picked up —
   restart it, or set `DASHBOARD_PUBLIC_URL` explicitly to e.g.
   `http://195.58.134.231:6528` and restart.

Locally, `python3 main.py` works exactly the same way, with the
dashboard at http://localhost:8000.

## How to run it — step by step

### Step 1 — Create the bot in the Discord Developer Portal
1. Go to https://discord.com/developers/applications and click **New Application**. Give it a name.
2. On the left, click **Bot**, then click **Reset Token** and copy the token. **Never share it or put it in code.**
3. On the same Bot page, under **Privileged Gateway Intents**, turn on **Message Content Intent** (needed for XP and auto-mod). Save.
4. Still in the portal, click **OAuth2 → General** and copy the **Client ID** and **Client Secret** (needed for the dashboard login).
5. Click **OAuth2 → Redirects** and add exactly this redirect URI: `http://localhost:8000/callback` — then Save. (If you run the dashboard on a different host/port, change this and `DASHBOARD_PORT` to match.)

### Step 2 — Invite the bot to your server
1. In the portal, click **OAuth2 → URL Generator**.
2. Tick the scopes **`bot`** and **`applications.commands`**.
3. Under Bot Permissions, tick at least: **Manage Roles, Kick Members, Ban Members, Moderate Members, Manage Messages, Manage Channels, Send Messages, Embed Links, Read Message History, Attach Files, Use External Emojis**.
4. Copy the generated URL at the bottom, open it in your browser, pick your server, and authorise.
5. **Important:** drag the bot's role above the roles it needs to grant/manage in Server Settings → Roles, or role grants and timeouts will fail.

### Step 3 — Install Python and the requirements
You need Python 3.11 or newer.

```bash
cd advanced-discord-bot
python3 -m pip install -r requirements.txt
```

### Step 4 — Fill in `.env`
```bash
cp .env.example .env
```
Open `.env` and fill in:
```
DISCORD_TOKEN=<your bot token from Step 1>
DISCORD_CLIENT_ID=<your application client ID>
DISCORD_CLIENT_SECRET=<your application client secret>
DASHBOARD_SECRET=<any long random string you make up, e.g. from a password generator>
DATABASE_PATH=bot.db
DASHBOARD_HOST=0.0.0.0
DASHBOARD_PORT=8000
DASHBOARD_PUBLIC_URL=
```
Never commit `.env` or share these values. `DASHBOARD_PUBLIC_URL` is
only needed on a remote host / Pterodactyl (see "Hosting on
Pterodactyl" above) — leave it blank when running locally.

### Step 5 — Run the bot AND the dashboard (one command)
```bash
python3 main.py
```
This starts both in one process: the bot logs in and syncs the slash
commands, and the dashboard starts on `DASHBOARD_HOST:DASHBOARD_PORT`
(default http://localhost:8000). In Discord, type `/` in your server —
all 37 commands should appear. If a command doesn't show up, wait a
minute and restart (Discord can take a while to sync the first time).

Open the dashboard at http://localhost:8000 (or your
`DASHBOARD_PUBLIC_URL` on a remote host), click **Log in with
Discord**, authorise, and pick your server. Change settings there and
click Save — the bot reads the same `bot.db`, so changes apply without
restarting.

Keep this terminal/window running while the bot is online. On
Pterodactyl, the startup command is `python3 main.py` (see above) —
do not run a second `uvicorn` process.

> Old way (still works, bot only): `python3 bot.py`, plus a second
> terminal with `uvicorn dashboard.app:app --port 8000`. Use
> `main.py` instead — it does both.

### Step 6 — Quick first setup in Discord
1. `/setsuggestions #suggestions` — where suggestions go.
2. In the dashboard, set the **mod-log channel** (where bans/warns/timeouts are logged) and a **welcome channel/message** if you want one.
3. `/setlevelrole` — e.g. level 5 gets a role.
4. `/addshopitem` — add something to the shop.

## Notes / limitations
- Verified with `py_compile` on every file and an offline integration test (37 commands registered on a real `CommandTree`, dashboard settings save verified in SQLite). It has **not** been run against live Discord yet — the first live run (Step 5) is the real test.
- Poll/suggestion votes are tracked in memory as well as in the database, so per-user vote tracking does not survive a bot restart (counts do).
- The reminder loop checks every 60 seconds and deletes a reminder after trying to DM it, so a reminder won't retry forever if the user's DMs are closed.
- No music, no `/rob` — deliberately left out.
