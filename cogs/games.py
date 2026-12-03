"""Games & Fun module for the advanced Discord bot.

Slash commands ONLY (discord.py ``app_commands`` on the passed-in
``CommandTree``). No prefix commands, no ``commands.Bot``, no hardcoded token.

Registered by the core with::

    from cogs import games
    games.setup(tree, db, client)

``db`` is the shared ``db.py`` module (only ``get_guild_settings`` is used,
to check ``games_enabled``). All per-game state lives in memory in dicts
keyed by channel/user id and is purged on access once it expires, so
abandoned games cannot leak forever. Views also carry their own timeouts.

Commands
--------
/tictactoe [opponent]  3x3 Tic Tac Toe. With an @user: an invite embed with
                       Accept/Decline buttons (only the invited user can
                       click, 60s timeout); inviter is X and goes first,
                       opponent is O. Without an opponent: play vs an
                       unbeatable minimax AI (randomised among equal-best
                       moves, ~0.8s "thinking" delay). Button board
                       (❌/⭕/⬜), ephemeral warnings for wrong-turn clicks,
                       win/draw detection, board disabled at the end,
                       5-minute game timeout.
/rps choice             Rock / paper / scissors vs the bot.
/8ball question         Magic 8-Ball answer.
/coinflip               Heads or tails with a coin emoji.
/trivia                 Random question, 4 button answers, 30s timeout,
                       then reveals the correct answer and who got it right.
/wordle [guess]         Wordle, one game per user, tracked in memory.
                       HOW IT WORKS: call ``/wordle`` with no guess to
                       start a new game (a random 5-letter word is picked
                       from WORDLE_WORDS and stored with your user id).
                       Then call ``/wordle guess:<word>`` to submit each
                       guess — you get 6 attempts and each guess is shown
                       with 🟩 (right letter, right place), 🟨 (right
                       letter, wrong place) and ⬛ (not in the word).
                       Guesses must be 5 letters and in the word list.
                       A game expires after 10 minutes without a guess,
                       and starting a new game replaces the old one.
/meme                   Random meme (text meme or a well-known public
                       meme-template image). No external API, no API key.
/quote                  Random inspirational / funny quote.

Gate: every command checks ``games_enabled`` in guild settings and replies
ephemerally if games are disabled — except in DMs, where games are always
allowed (there is no guild to disable them in).
"""

import asyncio
import random
import time

import discord
from discord import app_commands

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

GAME_TIMEOUT = 300          # 5 minutes per tic-tac-toe game
INVITE_TIMEOUT = 60         # 60s to accept/decline a tic-tac-toe invite
TRIVIA_TIMEOUT = 30         # 30s to answer a trivia question
WORDLE_TIMEOUT = 600        # 10 minutes of inactivity ends a wordle game

_db = None  # set by setup(); the shared db.py module


def _games_allowed(interaction: discord.Interaction) -> bool:
    """True if games may run here: always in DMs, else guild setting."""
    if interaction.guild is None:
        return True
    try:
        settings = _db.get_guild_settings(interaction.guild.id)
    except Exception:
        return True  # fail open rather than breaking games on a db hiccup
    return bool(settings.get("games_enabled", 1))


async def _check_enabled(interaction: discord.Interaction) -> bool:
    """Reply ephemerally and return False when games are disabled."""
    if not _games_allowed(interaction):
        await interaction.response.send_message(
            "🎮 Games are disabled on this server. Ask a server admin to "
            "turn them back on.",
            ephemeral=True,
        )
        return False
    return True


def _purge_expired(store: dict, now: float | None = None) -> None:
    """Drop entries whose stored expiry timestamp has passed."""
    now = time.time() if now is None else now
    for key in [k for k, v in store.items()
                if isinstance(v, dict) and v.get("expires_at", 0) < now]:
        del store[key]


# ---------------------------------------------------------------------------
# Tic Tac Toe — pure logic (kept importable/testable without Discord)
# ---------------------------------------------------------------------------

WIN_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),  # rows
    (0, 3, 6), (1, 4, 7), (2, 5, 8),  # columns
    (0, 4, 8), (2, 4, 6),              # diagonals
)

# Active games: channel_id -> TicTacToeView (purged when the game ends).
active_ttt: dict[int, "TicTacToeView"] = {}


def check_winner(board: list[str]) -> str | None:
    """Return 'X' or 'O' if that player has won, 'draw' if the board is
    full with no winner, else None."""
    for a, b, c in WIN_LINES:
        if board[a] and board[a] == board[b] == board[c]:
            return board[a]
    if all(cell for cell in board):
        return "draw"
    return None


def _minimax(board: list[str], is_max: bool, ai: str, human: str) -> int:
    result = check_winner(board)
    if result == ai:
        return 1
    if result == human:
        return -1
    if result == "draw":
        return 0
    if is_max:
        best = -10
        for i, cell in enumerate(board):
            if not cell:
                board[i] = ai
                best = max(best, _minimax(board, False, ai, human))
                board[i] = ""
        return best
    best = 10
    for i, cell in enumerate(board):
        if not cell:
            board[i] = human
            best = min(best, _minimax(board, True, ai, human))
            board[i] = ""
    return best


def best_move(board: list[str], ai: str, human: str) -> int | None:
    """Best cell for ``ai``; randomised among equally good moves so the
    AI doesn't always play the same line. Returns None on a full board."""
    scored: list[tuple[int, int]] = []
    for i, cell in enumerate(board):
        if not cell:
            board[i] = ai
            scored.append((_minimax(board, False, ai, human), i))
            board[i] = ""
    if not scored:
        return None
    best_score = max(score for score, _ in scored)
    return random.choice([i for score, i in scored if score == best_score])


def _board_text(board: list[str]) -> str:
    return "\n".join(
        "".join({"X": "❌", "O": "⭕"}.get(cell, "⬜") for cell in board[r:r + 3])
        for r in (0, 3, 6)
    )


class TicTacToeView(discord.ui.View):
    """The 3x3 button board. ``players`` maps 'X'/'O' -> discord user."""

    def __init__(self, player_x, player_o, vs_ai: bool, channel_id: int):
        super().__init__(timeout=GAME_TIMEOUT)
        self.board: list[str] = [""] * 9
        self.players = {"X": player_x, "O": player_o}
        self.vs_ai = vs_ai
        self.turn = "X"
        self.channel_id = channel_id
        self.over = False
        for idx in range(9):
            self.add_item(TicTacToeButton(idx))

    # -- rendering ------------------------------------------------------
    def status_line(self) -> str:
        if self.over:
            return ""
        player = self.players[self.turn]
        mark = "❌" if self.turn == "X" else "⭕"
        return f"{mark} **{player.display_name}**'s turn ({self.turn})"

    def embed(self, title: str = "Tic Tac Toe") -> discord.Embed:
        embed = discord.Embed(title=f"⭕ {title} ❌", color=discord.Color.blurple())
        embed.description = (
            f"{self.players['X'].mention} is ❌ (X)  •  "
            f"{self.players['O'].mention} is ⭕ (O)\n\n"
            f"{_board_text(self.board)}"
        )
        if not self.over:
            embed.add_field(name="Turn", value=self.status_line(), inline=False)
        return embed

    def _disable_all(self) -> None:
        for child in self.children:
            child.disabled = True

    def _finish(self, result: str) -> discord.Embed:
        """Mark the game over, disable the board, drop it from the active
        games dict and return the final embed."""
        self.over = True
        self._disable_all()
        active_ttt.pop(self.channel_id, None)
        embed = self.embed("Tic Tac Toe — Game Over")
        if result == "draw":
            embed.description += "\n\n🤝 **It's a draw!**"
        else:
            winner = self.players[result]
            mark = "❌" if result == "X" else "⭕"
            embed.description += f"\n\n🎉 {mark} **{winner.mention} wins!**"
        return embed

    async def _ai_turn(self, interaction: discord.Interaction) -> None:
        """Let the minimax AI (O) move after a short 'thinking' delay."""
        await asyncio.sleep(0.8)
        if self.over:
            return
        move = best_move(self.board, "O", "X")
        if move is None:
            return
        self.board[move] = "O"
        result = check_winner(self.board)
        if result:
            await interaction.edit_original_response(
                embed=self._finish(result), view=self)
        else:
            self.turn = "X"
            await interaction.edit_original_response(
                embed=self.embed(), view=self)

    async def _handle_move(self, interaction: discord.Interaction, idx: int) -> bool:
        """Apply a click. Returns True if the board changed (so the button
        callback should refresh labels), False for rejected clicks."""
        if self.over:
            await interaction.response.send_message(
                "This game is already over.", ephemeral=True)
            return False
        mark = "X" if interaction.user.id == self.players["X"].id else "O"
        if interaction.user.id != self.players[mark].id:
            await interaction.response.send_message(
                "You're not a player in this game.", ephemeral=True)
            return False
        if self.turn != mark:
            await interaction.response.send_message(
                f"Not your turn — it's {self.players[self.turn].display_name}'s turn.",
                ephemeral=True)
            return False
        if self.board[idx]:
            await interaction.response.send_message(
                "That square is already taken.", ephemeral=True)
            return False
        self.board[idx] = mark
        result = check_winner(self.board)
        if result:
            await interaction.response.edit_message(
                embed=self._finish(result), view=self)
            return True
        self.turn = "O" if mark == "X" else "X"
        await interaction.response.edit_message(embed=self.embed(), view=self)
        if self.vs_ai and self.turn == "O":
            await self._ai_turn(interaction)
        return True

    async def on_timeout(self) -> None:
        if self.over:
            return
        self.over = True
        self._disable_all()
        active_ttt.pop(self.channel_id, None)
        embed = self.embed("Tic Tac Toe — Timed Out")
        embed.description += "\n\n⏰ **Game timed out** (5 minutes with no move)."
        try:
            await self.message.edit(embed=embed, view=self)
        except Exception:
            pass


class TicTacToeButton(discord.ui.Button):
    def __init__(self, idx: int):
        super().__init__(style=discord.ButtonStyle.secondary,
                         label="⬜", row=idx // 3)
        self.idx = idx

    async def callback(self, interaction: discord.Interaction):
        view: TicTacToeView = self.view
        moved = await view._handle_move(interaction, self.idx)
        if not moved:
            return  # rejected click — the ephemeral warning stands as-is
        # Refresh this button's label/disabled state from the board.
        cell = view.board[self.idx]
        self.label = {"X": "❌", "O": "⭕"}.get(cell, "⬜")
        self.disabled = bool(cell) or view.over
        try:
            await interaction.edit_original_response(embed=view.embed(), view=view)
        except Exception:
            pass


class TicTacToeInviteView(discord.ui.View):
    """Accept/Decline invite. Only the invited user may click."""

    def __init__(self, inviter, opponent):
        super().__init__(timeout=INVITE_TIMEOUT)
        self.inviter = inviter
        self.opponent = opponent
        self.message: discord.Message | None = None

    @discord.ui.button(label="✅ Accept", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                "Only the invited player can accept this invite.", ephemeral=True)
            return
        if interaction.channel_id in active_ttt:
            await interaction.response.send_message(
                "There's already a Tic Tac Toe game running in this channel.",
                ephemeral=True)
            return
        view = TicTacToeView(self.inviter, self.opponent,
                             vs_ai=False, channel_id=interaction.channel_id)
        active_ttt[interaction.channel_id] = view
        await interaction.response.edit_message(
            content=f"{self.opponent.mention} accepted! {self.inviter.mention} (❌) goes first.",
            embed=view.embed(), view=view)
        self.stop()

    @discord.ui.button(label="❌ Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                "Only the invited player can decline this invite.", ephemeral=True)
            return
        await interaction.response.edit_message(
            content=f"{self.opponent.mention} declined the Tic Tac Toe invite.",
            embed=None, view=None)
        self.stop()

    async def on_timeout(self) -> None:
        try:
            if self.message is not None:
                await self.message.edit(
                    content=f"⏰ {self.opponent.mention} didn't respond in time — invite expired.",
                    embed=None, view=None)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Rock / Paper / Scissors — pure logic
# ---------------------------------------------------------------------------

RPS_CHOICES = ("rock", "paper", "scissors")
RPS_EMOJI = {"rock": "🪨", "paper": "📄", "scissors": "✂️"}
_RPS_BEATS = {"rock": "scissors", "paper": "rock", "scissors": "paper"}


def rps_result(player: str, bot: str) -> str:
    """'win' / 'lose' / 'draw' from the player's point of view."""
    if player == bot:
        return "draw"
    return "win" if _RPS_BEATS[player] == bot else "lose"


# ---------------------------------------------------------------------------
# Magic 8-Ball
# ---------------------------------------------------------------------------

EIGHT_BALL_ANSWERS = [
    "It is certain.", "Without a doubt.", "Yes, definitely.", "Most likely.",
    "Yes.", "Signs point to yes.", "Ask again later.", "Better not tell you now.",
    "Cannot predict now.", "Don't count on it.", "My reply is no.",
    "Very doubtful.", "Outlook not so good.", "It is decidedly so.",
    "As I see it, yes.", "Reply hazy, try again.", "Concentrate and ask again.",
    "My sources say no.", "Outlook good.", "Absolutely!",
]


# ---------------------------------------------------------------------------
# Trivia
# ---------------------------------------------------------------------------

TRIVIA_QUESTIONS = [
    {"question": "What is the capital of France?",
     "options": ["London", "Berlin", "Paris", "Madrid"], "answer": 2},
    {"question": "Which planet is known as the Red Planet?",
     "options": ["Venus", "Mars", "Jupiter", "Saturn"], "answer": 1},
    {"question": "What is 7 × 8?",
     "options": ["54", "56", "64", "48"], "answer": 1},
    {"question": "Which animal is known as man's best friend?",
     "options": ["Cat", "Horse", "Dog", "Parrot"], "answer": 2},
    {"question": "What is the largest ocean on Earth?",
     "options": ["Atlantic", "Indian", "Arctic", "Pacific"], "answer": 3},
    {"question": "How many sides does a hexagon have?",
     "options": ["5", "6", "7", "8"], "answer": 1},
    {"question": "What is the chemical symbol for gold?",
     "options": ["Ag", "Fe", "Au", "Pb"], "answer": 2},
    {"question": "Which Disney film features a snowman named Olaf?",
     "options": ["Moana", "Frozen", "Tangled", "Brave"], "answer": 1},
    {"question": "What is the main ingredient in guacamole?",
     "options": ["Tomato", "Avocado", "Onion", "Pepper"], "answer": 1},
    {"question": "In what year did humans first land on the Moon?",
     "options": ["1959", "1969", "1979", "1989"], "answer": 1},
    {"question": "Which language is primarily spoken in Brazil?",
     "options": ["Spanish", "French", "Portuguese", "Italian"], "answer": 2},
    {"question": "What is the smallest prime number?",
     "options": ["0", "1", "2", "3"], "answer": 2},
]

# message_id -> {"question": dict, "correct": set[user_id], "answered": set[user_id]}
active_trivia: dict[int, dict] = {}


class TriviaView(discord.ui.View):
    def __init__(self, question: dict):
        super().__init__(timeout=TRIVIA_TIMEOUT)
        self.question = question
        self.correct: set[int] = set()
        self.answered: set[int] = set()
        self.revealed = False
        for i, option in enumerate(question["options"]):
            self.add_item(TriviaButton(i, option))

    def result_embed(self) -> discord.Embed:
        q = self.question
        correct_text = q["options"][q["answer"]]
        embed = discord.Embed(title="🧠 Trivia — Time's Up!",
                              color=discord.Color.green())
        lines = [f"**Q:** {q['question']}",
                 f"✅ **Correct answer:** {correct_text}"]
        if self.correct:
            names = ", ".join(f"<@{uid}>" for uid in sorted(self.correct))
            lines.append(f"🎉 **Got it right:** {names}")
        else:
            lines.append("😢 Nobody got it right this time.")
        embed.description = "\n\n".join(lines)
        return embed

    async def reveal(self, interaction: discord.Interaction | None = None) -> None:
        if self.revealed:
            return
        self.revealed = True
        for child in self.children:
            child.disabled = True
            if isinstance(child, TriviaButton):
                child.style = (discord.ButtonStyle.success
                               if child.idx == self.question["answer"]
                               else discord.ButtonStyle.secondary)
        embed = self.result_embed()
        try:
            if interaction is not None:
                await interaction.edit_original_response(embed=embed, view=self)
            elif self.message is not None:
                await self.message.edit(embed=embed, view=self)
        except Exception:
            pass
        if self.message is not None:
            active_trivia.pop(self.message.id, None)

    async def on_timeout(self) -> None:
        await self.reveal()


class TriviaButton(discord.ui.Button):
    def __init__(self, idx: int, label: str):
        super().__init__(style=discord.ButtonStyle.primary,
                         label=f"{'ABCD'[idx]}. {label}")
        self.idx = idx

    async def callback(self, interaction: discord.Interaction):
        view: TriviaView = self.view
        if view.revealed:
            await interaction.response.send_message(
                "Time's up — the answer has already been revealed.", ephemeral=True)
            return
        if interaction.user.id in view.answered:
            await interaction.response.send_message(
                "You've already answered this one!", ephemeral=True)
            return
        view.answered.add(interaction.user.id)
        if self.idx == view.question["answer"]:
            view.correct.add(interaction.user.id)
            await interaction.response.send_message(
                "✅ Correct! Nice one.", ephemeral=True)
        else:
            await interaction.response.send_message(
                "❌ Not quite — the answer will be revealed when time runs out.",
                ephemeral=True)


# ---------------------------------------------------------------------------
# Wordle — pure logic + per-user in-memory state
# ---------------------------------------------------------------------------

WORDLE_WORDS = [
    "apple", "brave", "crane", "dream", "eagle", "flame", "grape", "house",
    "ivory", "jolly", "knife", "lemon", "mango", "night", "ocean", "pizza",
    "queen", "river", "stone", "tiger", "ultra", "vivid", "whale", "youth",
    "zebra", "cloud", "dance", "ember", "frost", "globe",
]
WORDLE_MAX_ATTEMPTS = 6

# user_id -> {"answer": str, "guesses": [str], "expires_at": float}
wordle_games: dict[int, dict] = {}


def wordle_feedback(answer: str, guess: str) -> list[str]:
    """Per-letter feedback: 'green' (right letter, right place), 'yellow'
    (right letter, wrong place), 'grey' (not in the word). Handles repeated
    letters correctly — a letter is only yellow/green as many times as it
    appears in the answer."""
    result = ["grey"] * len(guess)
    remaining: dict[str, int] = {}
    for a, g in zip(answer, guess):
        if a != g:
            remaining[a] = remaining.get(a, 0) + 1
    for i, (a, g) in enumerate(zip(answer, guess)):
        if a == g:
            result[i] = "green"
    for i, (a, g) in enumerate(zip(answer, guess)):
        if result[i] == "green":
            continue
        if remaining.get(g, 0) > 0:
            result[i] = "yellow"
            remaining[g] -= 1
    return result


def wordle_render(guesses: list[str], answer: str) -> str:
    """Render the board: the guess in caps plus a row of 🟩🟨⬛."""
    emoji = {"green": "🟩", "yellow": "🟨", "grey": "⬛"}
    lines = []
    for guess in guesses:
        feedback = wordle_feedback(answer, guess)
        lines.append(f"`{guess.upper()}`  " + "".join(emoji[f] for f in feedback))
    return "\n".join(lines) if lines else "No guesses yet — use `/wordle guess:<word>`!"


# ---------------------------------------------------------------------------
# Memes & quotes (built-in lists only — no external API, no API key)
# ---------------------------------------------------------------------------

MEMES = [
    {"text": "Me: I'll just watch one episode.\nAlso me at 3am: *just one more*",
     "image": None},
    {"text": "Nobody:\nAbsolutely nobody:\nMe at 2am: *googles 'can penguins fly'*",
     "image": None},
    {"text": "My code works and I have no idea why. My code doesn't work and I have no idea why.",
     "image": None},
    {"text": "There are only 10 kinds of people: those who understand binary and those who don't.",
     "image": None},
    {"text": "Me explaining to my mum why I need a new graphics card: 'It's for school.'",
     "image": None},
    {"text": "Drake says no to doing the tutorial, yes to button-mashing and hoping for the best.",
     "image": "https://i.imgflip.com/30b1gx.jpg"},  # Drake Hotline Bling
    {"text": "When someone walks in while you're explaining the plot of a show they don't watch.",
     "image": "https://i.imgflip.com/1ur9b0.jpg"},  # Distracted Boyfriend
    {"text": "Me: *presses the big red button* / Also me: 'Why did everything break?'",
     "image": "https://i.imgflip.com/1g8my4.jpg"},  # Two Buttons
    {"text": "I am once again asking you to just read the error message.",
     "image": "https://i.imgflip.com/3oevdk.jpg"},  # Bernie Sanders
    {"text": "Nobody is born cool. Except of course...",
     "image": "https://i.imgflip.com/1bij.jpg"},  # Success Kid
    {"text": "Change my mind: pineapple on pizza is elite.",
     "image": "https://i.imgflip.com/24y43o.jpg"},  # Change My Mind
    {"text": "When the Wi-Fi drops for 5 seconds and the whole house panics.",
     "image": "https://i.imgflip.com/9ehk.jpg"},  # Disaster Girl
]

QUOTES = [
    "The only way to do great work is to love what you do. — Steve Jobs",
    "In the middle of difficulty lies opportunity. — Albert Einstein",
    "It does not matter how slowly you go as long as you do not stop. — Confucius",
    "Believe you can and you're halfway there. — Theodore Roosevelt",
    "The future belongs to those who believe in the beauty of their dreams. — Eleanor Roosevelt",
    "Do what you can, with what you have, where you are. — Theodore Roosevelt",
    "Happiness is not something ready-made. It comes from your own actions. — Dalai Lama",
    "The best time to plant a tree was 20 years ago. The second best time is now. — Chinese Proverb",
    "Don't watch the clock; do what it does. Keep going. — Sam Levenson",
    "Everything you've ever wanted is on the other side of fear. — George Addair",
    "I have not failed. I've just found 10,000 ways that won't work. — Thomas Edison",
    "You miss 100% of the shots you don't take. — Wayne Gretzky",
    "Be yourself; everyone else is already taken. — Oscar Wilde",
    "Two things are infinite: the universe and human stupidity. — Albert Einstein",
    "I told my suitcase there would be no vacation this year. Now I'm dealing with emotional baggage.",
    "I'm not lazy, I'm just on energy-saving mode.",
    "Life is short. Smile while you still have teeth.",
    "I used to think I was indecisive, but now I'm not too sure.",
    "Common sense is like deodorant. The people who need it most never use it.",
    "My bed is a magical place where I suddenly remember everything I was supposed to do.",
]


# ---------------------------------------------------------------------------
# Command registration
# ---------------------------------------------------------------------------

def setup(tree: app_commands.CommandTree, db, client: discord.Client) -> None:
    """Register all Games & Fun slash commands on ``tree``."""
    global _db
    _db = db

    # ---------------- Tic Tac Toe ----------------
    @tree.command(name="tictactoe",
                  description="Play Tic Tac Toe — invite a friend or face the unbeatable AI.")
    @app_commands.describe(opponent="Someone to challenge (leave empty to play vs the AI)")
    async def tictactoe(interaction: discord.Interaction,
                        opponent: discord.Member | None = None):
        if not await _check_enabled(interaction):
            return
        if opponent is not None and opponent.id == interaction.user.id:
            await interaction.response.send_message(
                "You can't challenge yourself! Leave the opponent blank to play vs the AI.",
                ephemeral=True)
            return
        if opponent is not None and opponent.bot:
            await interaction.response.send_message(
                "You can't challenge a bot — leave the opponent blank to play vs the AI.",
                ephemeral=True)
            return
        if interaction.channel_id in active_ttt:
            await interaction.response.send_message(
                "There's already a Tic Tac Toe game running in this channel.",
                ephemeral=True)
            return
        if opponent is None:
            # vs AI: the human is X and always goes first.
            view = TicTacToeView(interaction.user, client.user,
                                 vs_ai=True, channel_id=interaction.channel_id)
            active_ttt[interaction.channel_id] = view
            await interaction.response.send_message(
                content=f"{interaction.user.mention} vs 🤖 **Tic Tac Toe Bot** — you are ❌ and go first!",
                embed=view.embed(), view=view)
            return
        # vs a human: send the invite; only the invited user can accept/decline.
        invite = TicTacToeInviteView(interaction.user, opponent)
        embed = discord.Embed(
            title="⭕ Tic Tac Toe Challenge ❌",
            description=f"{interaction.user.mention} has challenged {opponent.mention} "
                        f"to a game of Tic Tac Toe!\n\n"
                        f"{interaction.user.mention} is ❌ (X, goes first)  •  "
                        f"{opponent.mention} is ⭕ (O)",
            color=discord.Color.blurple())
        embed.set_footer(text="You have 60 seconds to accept or decline.")
        await interaction.response.send_message(
            content=f"{opponent.mention}, you've been challenged!",
            embed=embed, view=invite)
        invite.message = await interaction.original_response()

    # ---------------- Rock Paper Scissors ----------------
    @tree.command(name="rps", description="Play rock, paper, scissors against the bot.")
    @app_commands.describe(choice="Your pick")
    @app_commands.choices(choice=[
        app_commands.Choice(name="🪨 Rock", value="rock"),
        app_commands.Choice(name="📄 Paper", value="paper"),
        app_commands.Choice(name="✂️ Scissors", value="scissors"),
    ])
    async def rps(interaction: discord.Interaction, choice: str):
        if not await _check_enabled(interaction):
            return
        bot_pick = random.choice(RPS_CHOICES)
        outcome = rps_result(choice, bot_pick)
        text = {"win": "🎉 **You win!**", "lose": "😢 **You lose!**",
                "draw": "🤝 **It's a draw!**"}[outcome]
        embed = discord.Embed(title="🪨📄✂️ Rock, Paper, Scissors!",
                              color=discord.Color.blurple())
        embed.description = (
            f"You picked {RPS_EMOJI[choice]} **{choice}**\n"
            f"I picked {RPS_EMOJI[bot_pick]} **{bot_pick}**\n\n{text}")
        await interaction.response.send_message(embed=embed)

    # ---------------- Magic 8-Ball ----------------
    @tree.command(name="8ball", description="Ask the Magic 8-Ball a question.")
    @app_commands.describe(question="Your yes/no question")
    async def eightball(interaction: discord.Interaction, question: str):
        if not await _check_enabled(interaction):
            return
        embed = discord.Embed(title="🎱 Magic 8-Ball", color=discord.Color.dark_purple())
        embed.add_field(name="❓ Question", value=question, inline=False)
        embed.add_field(name="🎱 Answer", value=f"*{random.choice(EIGHT_BALL_ANSWERS)}*",
                        inline=False)
        await interaction.response.send_message(embed=embed)

    # ---------------- Coinflip ----------------
    @tree.command(name="coinflip", description="Flip a coin — heads or tails?")
    async def coinflip(interaction: discord.Interaction):
        if not await _check_enabled(interaction):
            return
        result = random.choice(["heads", "tails"])
        emoji = "🪙" if result == "heads" else "🪙"
        embed = discord.Embed(title="🪙 Coin Flip", color=discord.Color.gold())
        embed.description = f"The coin lands on... **{result.upper()}** {emoji}"
        await interaction.response.send_message(embed=embed)

    # ---------------- Trivia ----------------
    @tree.command(name="trivia", description="Answer a random trivia question (30 seconds).")
    async def trivia(interaction: discord.Interaction):
        if not await _check_enabled(interaction):
            return
        question = random.choice(TRIVIA_QUESTIONS)
        view = TriviaView(question)
        embed = discord.Embed(title="🧠 Trivia Time!", color=discord.Color.blurple())
        embed.description = f"**Q:** {question['question']}\n\nYou have 30 seconds — everyone can answer once!"
        embed.set_footer(text="The correct answer (and who got it right) will be revealed when time runs out.")
        await interaction.response.send_message(embed=embed, view=view)
        message = await interaction.original_response()
        view.message = message
        active_trivia[message.id] = {
            "question": question, "correct": view.correct, "answered": view.answered,
            "expires_at": time.time() + TRIVIA_TIMEOUT,
        }

    # ---------------- Wordle ----------------
    @tree.command(name="wordle",
                  description="Play Wordle — guess the 5-letter word in 6 tries. Run with no guess to start.")
    @app_commands.describe(guess="Your 5-letter guess (leave empty to start a new game)")
    async def wordle(interaction: discord.Interaction, guess: str | None = None):
        if not await _check_enabled(interaction):
            return
        _purge_expired(wordle_games)
        user_id = interaction.user.id

        if guess is None:
            # Start (or restart) a game for this user.
            wordle_games[user_id] = {
                "answer": random.choice(WORDLE_WORDS),
                "guesses": [],
                "expires_at": time.time() + WORDLE_TIMEOUT,
            }
            embed = discord.Embed(title="🟩 Wordle", color=discord.Color.green())
            embed.description = (
                "A new 5-letter word has been picked! You have **6 attempts**.\n\n"
                "Guess with `/wordle guess:<word>`\n"
                "🟩 = right letter, right place • 🟨 = right letter, wrong place • ⬛ = not in the word")
            await interaction.response.send_message(embed=embed)
            return

        game = wordle_games.get(user_id)
        if game is None:
            await interaction.response.send_message(
                "You don't have a Wordle game running — use `/wordle` first to start one!",
                ephemeral=True)
            return
        guess = guess.strip().lower()
        if len(guess) != 5 or not guess.isalpha():
            await interaction.response.send_message(
                "Guesses must be exactly 5 letters.", ephemeral=True)
            return
        if guess not in WORDLE_WORDS:
            await interaction.response.send_message(
                "That's not in my word list — try another 5-letter word.", ephemeral=True)
            return
        if guess in game["guesses"]:
            await interaction.response.send_message(
                "You already guessed that word!", ephemeral=True)
            return

        game["guesses"].append(guess)
        game["expires_at"] = time.time() + WORDLE_TIMEOUT
        attempts_left = WORDLE_MAX_ATTEMPTS - len(game["guesses"])
        embed = discord.Embed(title="🟩 Wordle", color=discord.Color.green())
        embed.description = wordle_render(game["guesses"], game["answer"])
        if guess == game["answer"]:
            embed.description += f"\n\n🎉 **You got it in {len(game['guesses'])}/6!**"
            del wordle_games[user_id]
        elif attempts_left <= 0:
            embed.description += f"\n\n😢 **Out of guesses!** The word was **{game['answer'].upper()}**."
            del wordle_games[user_id]
        else:
            embed.description += f"\n\n{attempts_left} attempt(s) left — `/wordle guess:<word>`"
        await interaction.response.send_message(embed=embed)

    # ---------------- Meme ----------------
    @tree.command(name="meme", description="Get a random meme.")
    async def meme(interaction: discord.Interaction):
        if not await _check_enabled(interaction):
            return
        chosen = random.choice(MEMES)
        embed = discord.Embed(title="😂 Meme", description=chosen["text"],
                              color=discord.Color.blurple())
        if chosen["image"]:
            embed.set_image(url=chosen["image"])
        await interaction.response.send_message(embed=embed)

    # ---------------- Quote ----------------
    @tree.command(name="quote", description="Get a random inspirational or funny quote.")
    async def quote(interaction: discord.Interaction):
        if not await _check_enabled(interaction):
            return
        embed = discord.Embed(title="💬 Quote of the Moment",
                              description=f"*{random.choice(QUOTES)}*",
                              color=discord.Color.gold())
        await interaction.response.send_message(embed=embed)
