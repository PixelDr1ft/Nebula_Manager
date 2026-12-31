"""Polls, giveaways, Guess the Number, and Tic Tac Toe games."""

from __future__ import annotations

import ast
import asyncio
import html
import io
import json
import math
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

import database
from theme import NEBULA_THEME, THEME_PANEL_DEFAULT_HEX, _theme_colour, _theme_rgb
from bot import bot, ensure_mod, ensure_main_owner, is_main_owner, parse_duration, parse_interval, hierarchy_check

class NumberedPollView(discord.ui.View):
  """Persistent SQLite-backed poll with paginated choices and results."""
  PAGE_SIZE = 25

  def __init__(self, question, choices, end_timestamp, author_id, votes=None, page=0, closed=False):
    super().__init__(timeout=None)
    self.question = question
    self.choices = choices
    self.end_timestamp = int(end_timestamp)
    self.author_id = int(author_id)
    self.votes = dict(votes or {})
    self.message = None
    self.page = max(0, min(int(page), self.page_count - 1))
    self.closed = bool(closed)
    self._build_components()

  @property
  def page_count(self):
    return max(1, (len(self.choices) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

  def _build_components(self):
    self.clear_items()
    start = self.page * self.PAGE_SIZE
    end = min(start + self.PAGE_SIZE, len(self.choices))
    options = [
      discord.SelectOption(label=f"{i + 1}. {self.choices[i]}"[:100], value=str(i))
      for i in range(start, end)
    ]
    select = discord.ui.Select(
      placeholder=f"Choose an answer (options {start + 1}–{end})…",
      min_values=1, max_values=1, options=options,
      custom_id="nebula_poll_vote", row=0,
      disabled=self.closed
    )
    select.callback = self.choose
    self.add_item(select)

    previous = discord.ui.Button(
      label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary,
      custom_id="nebula_poll_previous", row=1,
      disabled=(self.page <= 0)
    )
    following = discord.ui.Button(
      label="Next", emoji="▶️", style=discord.ButtonStyle.secondary,
      custom_id="nebula_poll_next", row=1,
      disabled=(self.page >= self.page_count - 1)
    )

    async def previous_page(interaction: discord.Interaction):
      if self.page > 0:
        self.page -= 1
      self._build_components()
      await interaction.response.edit_message(
        embed=self.make_embed(closed=self.closed), view=self
      )

    async def next_page(interaction: discord.Interaction):
      if self.page < self.page_count - 1:
        self.page += 1
      self._build_components()
      await interaction.response.edit_message(
        embed=self.make_embed(closed=self.closed), view=self
      )

    previous.callback = previous_page
    following.callback = next_page
    self.add_item(previous)
    self.add_item(following)

  def make_embed(self, closed=False):
    counts = [0] * len(self.choices)
    for choice_index in self.votes.values():
      if 0 <= choice_index < len(counts):
        counts[choice_index] += 1
    total = len(self.votes)
    start = self.page * self.PAGE_SIZE
    end = min(start + self.PAGE_SIZE, len(self.choices))
    lines = []
    for i in range(start, end):
      count = counts[i]
      bar = "█" * min(10, count)
      lines.append(f"**{i + 1}.** {self.choices[i]} — **{count}** vote(s) {bar}")
    embed = discord.Embed(
      title=f"📊 {self.question[:250]}",
      description="\n".join(lines) or "No options on this page.",
      colour=_theme_colour("muted") if closed else _theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow()
    )
    embed.add_field(name="Total votes", value=str(total), inline=True)
    embed.add_field(
      name="Status",
      value="🔒 Closed" if closed else f"🟢 Open • <t:{self.end_timestamp}:R>",
      inline=True
    )
    embed.add_field(
      name="Options",
      value=f"{start + 1}–{end} of {len(self.choices)} • Page {self.page + 1}/{self.page_count}",
      inline=False
    )
    embed.set_footer(text=f"Poll author ID: {self.author_id} • One vote per member; you can change your vote")
    if closed:
      if total:
        highest = max(counts)
        winners = [str(i + 1) for i, count in enumerate(counts) if count == highest]
        result = f"Option(s) {', '.join(winners)} tied" if len(winners) > 1 else f"Option {winners[0]} won"
        embed.add_field(name="🏆 Overall result", value=result, inline=False)
      else:
        embed.add_field(name="🏆 Result", value="No votes were submitted.", inline=False)
    return embed

  async def choose(self, interaction: discord.Interaction):
    if interaction.message is None or interaction.message.id != getattr(self.message, "id", None):
      return await interaction.response.send_message("This poll is no longer active.", ephemeral=True)
    if self.closed or time.time() >= self.end_timestamp:
      return await interaction.response.send_message("This poll has ended.", ephemeral=True)
    try:
      choice_index = int(interaction.data["values"][0])
    except (KeyError, ValueError, TypeError, IndexError):
      return await interaction.response.send_message("That vote was invalid. Please try again.", ephemeral=True)
    page_start = self.page * self.PAGE_SIZE
    page_end = min(page_start + self.PAGE_SIZE, len(self.choices))
    if not page_start <= choice_index < page_end:
      return await interaction.response.send_message("That option is not on the current page. Please refresh the poll page.", ephemeral=True)
    if not 0 <= choice_index < len(self.choices):
      return await interaction.response.send_message("That vote was invalid. Please try again.", ephemeral=True)

    previous = self.votes.get(interaction.user.id)
    self.votes[interaction.user.id] = choice_index
    database.db.execute(
      "INSERT INTO poll_votes(message_id,user_id,choice_index) VALUES (?,?,?) "
      "ON CONFLICT(message_id,user_id) DO UPDATE SET choice_index=excluded.choice_index",
      (self.message.id, interaction.user.id, choice_index)
    )
    database.db.commit()
    await interaction.response.edit_message(
      embed=self.make_embed(),
      view=self,
      allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
    )
    if previous == choice_index:
      await interaction.followup.send(f"Your vote remains **option {choice_index + 1}**.", ephemeral=True)
    elif previous is None:
      await interaction.followup.send(f"Vote recorded: **option {choice_index + 1}**.", ephemeral=True)
    else:
      await interaction.followup.send(f"Your vote changed to **option {choice_index + 1}**.", ephemeral=True)

  async def finish(self):
    self.closed = True
    self._build_components()
    if self.message:
      try:
        await self.message.edit(embed=self.make_embed(closed=True), view=self)
      except discord.HTTPException as exc:
        print(f"Poll close update failed for message {self.message.id}: {exc}")
      database.db.execute("UPDATE active_polls SET closed=1 WHERE message_id=?", (self.message.id,))
      database.db.commit()
      poll_close_tasks.pop(self.message.id, None)
    self.stop()

poll_close_tasks = {}

def schedule_poll_close(view):
  if view.message is None:
    return
  message_id = view.message.id
  old_task = poll_close_tasks.get(message_id)
  if old_task and not old_task.done():
    old_task.cancel()

  async def close_after_duration():
    try:
      await asyncio.sleep(max(0, view.end_timestamp - time.time()))
      await view.finish()
    except asyncio.CancelledError:
      pass

  poll_close_tasks[message_id] = asyncio.create_task(close_after_duration())

async def restore_active_polls():
  rows = database.db.execute(
    "SELECT message_id,channel_id,question,choices_json,end_timestamp,author_id "
    "FROM active_polls WHERE closed=0"
  ).fetchall()
  for message_id, channel_id, question, choices_json, end_timestamp, author_id in rows:
    channel = bot.get_channel(channel_id)
    if channel is None:
      try:
        channel = await bot.fetch_channel(channel_id)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        continue
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
      continue
    try:
      message = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      database.db.execute("UPDATE active_polls SET closed=1 WHERE message_id=?", (message_id,))
      database.db.commit()
      continue

    try:
      votes = {
        int(user_id): int(choice_index)
        for user_id, choice_index in database.db.execute(
          "SELECT user_id,choice_index FROM poll_votes WHERE message_id=?", (message_id,)
        ).fetchall()
      }
      choices = json.loads(choices_json)
      if not isinstance(choices, list) or len(choices) < 2:
        raise ValueError("Stored poll choices are invalid")
      view = NumberedPollView(
        question, choices, end_timestamp, author_id, votes=votes
      )
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
      print(f"Could not restore poll {message_id}: {type(exc).__name__}: {exc}")
      database.db.execute("UPDATE active_polls SET closed=1 WHERE message_id=?", (message_id,))
      database.db.commit()
      continue

    view.message = message
    if time.time() >= end_timestamp:
      await view.finish()
    else:
      bot.add_view(view, message_id=message_id)
      try:
        await message.edit(embed=view.make_embed(), view=view)
      except discord.HTTPException as exc:
        print(f"Could not refresh restored poll {message_id}: {type(exc).__name__}: {exc}")
      schedule_poll_close(view)

async def _create_and_start_poll(ctx, duration: str, question: str, choices: list[str]):
  try:
    seconds = parse_interval(duration)
  except (ValueError, TypeError, commands.BadArgument):
    return await ctx.reply("❌ Invalid duration. Try `10m`, `2h`, or `1d` (minimum 1 minute).", mention_author=False)
  cleaned_choices = [c.lstrip("-• ").strip() for c in choices if c and c.strip()]
  if len(cleaned_choices) == 1 and "|" in cleaned_choices[0]:
    cleaned_choices = [part.strip() for part in cleaned_choices[0].split("|") if part.strip()]
  if len(cleaned_choices) < 2:
    return await ctx.reply(
      "❌ Add at least **2 options**, each on its own line. Polls support more than 25 options with Previous/Next pages.\n"
      "Example:\n`$poll 10m What should we add?\nNew products\nPayment methods\nNew services`",
      mention_author=False
    )
  q_clean = question.strip()
  if len(q_clean) < 3 or len(q_clean) > 250:
    return await ctx.reply("❌ The question must be between 3 and 250 characters.", mention_author=False)
  cleaned_choices = [c[:95] for c in cleaned_choices]
  end = int(time.time() + seconds)
  view = NumberedPollView(q_clean, cleaned_choices, end, ctx.author.id)
  message = await ctx.send(embed=view.make_embed(), view=view)
  view.message = message
  database.db.execute(
    "INSERT OR REPLACE INTO active_polls(message_id,guild_id,channel_id,question,choices_json,end_timestamp,author_id,closed) "
    "VALUES (?,?,?,?,?,?,?,0)",
    (message.id, ctx.guild.id, ctx.channel.id, q_clean, json.dumps(cleaned_choices), end, ctx.author.id)
  )
  database.db.commit()
  schedule_poll_close(view)

class GiveawayView(discord.ui.View):
  def __init__(self, giveaway_id: int):
    super().__init__(timeout=None)
    self.giveaway_id = giveaway_id
    # Each giveaway gets a unique persistent component ID.
    self.children[0].custom_id = f"nebula:giveaway:{giveaway_id}"

  @discord.ui.button(
    label="Enter Giveaway",
    style=discord.ButtonStyle.primary,
    emoji="🎉",
    custom_id="nebula:giveaway:enter"
  )
  async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
    row = database.db.execute(
      "SELECT guild_id, ends_at, ended FROM giveaways WHERE id=?",
      (self.giveaway_id,)
    ).fetchone()
    if not row or row[2] or row[1] <= time.time():
      return await interaction.response.send_message(
        "This giveaway has already ended.", ephemeral=True
      )
    if not interaction.guild or interaction.guild.id != row[0]:
      return await interaction.response.send_message(
        "This giveaway is not available in this server.", ephemeral=True
      )
    try:
      database.db.execute(
        "INSERT INTO giveaway_entries (giveaway_id,user_id) VALUES (?,?)",
        (self.giveaway_id, interaction.user.id)
      )
      database.db.commit()
      await interaction.response.send_message(
        "🎉 You're entered in the giveaway!", ephemeral=True
      )
    except sqlite3.IntegrityError:
      await interaction.response.send_message(
        "You're already entered!", ephemeral=True
      )

async def finish_giveaway(giveaway_id: int, reroll: bool = False):
  row = database.db.execute(
    "SELECT guild_id,channel_id,message_id,prize,winners_count,ended "
    "FROM giveaways WHERE id=?",
    (giveaway_id,)
  ).fetchone()
  if not row:
    return None, "Giveaway not found."
  guild_id, channel_id, message_id, prize, winners_count, ended = row
  if ended and not reroll:
    return None, "This giveaway has already ended."
  entries = database.db.execute(
    "SELECT user_id FROM giveaway_entries WHERE giveaway_id=?",
    (giveaway_id,)
  ).fetchall()
  if not entries:
    database.db.execute("UPDATE giveaways SET ended=1 WHERE id=?", (giveaway_id,))
    database.db.commit()
    channel = bot.get_channel(channel_id)
    if channel and message_id and not reroll:
      try:
        message = await channel.fetch_message(message_id)
        await message.edit(view=None)
        await message.reply(f"🎉 Giveaway **#{giveaway_id}** ended (no entries).")
      except discord.HTTPException:
        pass
    return [], f"Giveaway **#{giveaway_id}** ended, but nobody entered."
  count = min(winners_count, len(entries))
  winners = random.sample([entry[0] for entry in entries], count)
  if not reroll:
    database.db.execute("UPDATE giveaways SET ended=1 WHERE id=?", (giveaway_id,))
    database.db.commit()

  channel = bot.get_channel(channel_id)
  if channel and message_id and not reroll:
    try:
      message = await channel.fetch_message(message_id)
      await message.edit(view=None)
      await message.reply(
        f"🎉 Giveaway **#{giveaway_id}** ended! Prize: **{prize}**\n"
        + "Winner(s): " + ", ".join(f"<@{user_id}>" for user_id in winners),
        allowed_mentions=discord.AllowedMentions(users=True)
      )
    except discord.HTTPException:
      pass
  return winners, None

_guess_hint_tasks = {}

async def _set_guess_channel_lock(channel, locked: bool):
  everyone = channel.guild.default_role
  try:
    await channel.set_permissions(
      everyone,
      send_messages=False if locked else None,
      reason="Guess the Number game channel lock"
    )
    return True
  except discord.Forbidden:
    return False
  except discord.HTTPException:
    return False

def _guess_hint_text(answer: int, minimum: int, maximum: int) -> str:
  midpoint = (minimum + maximum) // 2
  side = "above" if answer > midpoint else "below" if answer < midpoint else "exactly at"
  parity = "even" if answer % 2 == 0 else "odd"
  return f"🔎 **Hint:** The number is **{parity}** and is {side} the midpoint (**{midpoint:,}**)."

async def _send_guess_hint(channel, answer: int, minimum: int, maximum: int, temporary_lock: bool = True):
  locked = await _set_guess_channel_lock(channel, True) if temporary_lock else False
  try:
    await channel.send(_guess_hint_text(answer, minimum, maximum))
  except discord.HTTPException:
    pass
  if temporary_lock:
    await asyncio.sleep(3)
    await _set_guess_channel_lock(channel, False)

def _schedule_guess_hint(guild_id: int, channel_id: int, channel):
  old_task = _guess_hint_tasks.get((guild_id, channel_id))
  if old_task and not old_task.done():
    old_task.cancel()

  async def delayed_hint():
    try:
      await asyncio.sleep(10)
      row = database.db.execute(
        "SELECT answer,minimum,maximum FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (guild_id, channel_id)
      ).fetchone()
      if row:
        await _send_guess_hint(channel, row[0], row[1], row[2], temporary_lock=True)
    except asyncio.CancelledError:
      pass
    finally:
      current = _guess_hint_tasks.get((guild_id, channel_id))
      if current is asyncio.current_task():
        _guess_hint_tasks.pop((guild_id, channel_id), None)

  _guess_hint_tasks[(guild_id, channel_id)] = asyncio.create_task(delayed_hint())

async def _send_guess_leaderboard(ctx, daily=False):
  if daily:
    today = datetime.now(timezone.utc).date().isoformat()
    rows = database.db.execute(
      """SELECT user_id,COUNT(*) AS wins FROM number_guess_wins
        WHERE guild_id=? AND game_date=? GROUP BY user_id
        ORDER BY wins DESC,user_id ASC LIMIT 10""",
      (ctx.guild.id, today)
    ).fetchall()
    title = f"📅 {ctx.guild.name} • Daily Guess Leaderboard"
  else:
    rows = database.db.execute(
      "SELECT user_id,wins FROM number_guess_scores WHERE guild_id=? ORDER BY wins DESC,user_id ASC LIMIT 10",
      (ctx.guild.id,)
    ).fetchall()
    title = f"🏆 {ctx.guild.name} • Guess Leaderboard"

  if not rows:
    return await ctx.reply("🏆 No one has won a guessing game yet.")
  lines = []
  for rank, (user_id, wins) in enumerate(rows, start=1):
    member = ctx.guild.get_member(user_id)
    display = member.display_name if member else f"User {user_id}"
    lines.append(f"**{rank}.** {display} — **{wins} wins**")
  embed = discord.Embed(title=title, description="\n".join(lines), colour=_theme_colour("accent_primary"))
  embed.set_footer(text="Nebula Manager • Guess the Number")
  await ctx.reply(embed=embed)

def ttt_record_result(guild_id, player_x, player_o, winner=None):
    players = (player_x, player_o)
    for member in players:
        database.db.execute(
            """INSERT OR IGNORE INTO ttt_player_stats
               (guild_id, user_id) VALUES (?, ?)""",
            (guild_id, member.id),
        )
    if winner is None:
        for member in players:
            database.db.execute(
                """UPDATE ttt_player_stats
                   SET draws=draws+1, current_streak=0
                   WHERE guild_id=? AND user_id=?""",
                (guild_id, member.id),
            )
    else:
        loser = player_o if winner.id == player_x.id else player_x
        database.db.execute(
            """UPDATE ttt_player_stats
               SET wins=wins+1, current_streak=current_streak+1,
                   best_streak=MAX(best_streak, current_streak+1)
               WHERE guild_id=? AND user_id=?""",
            (guild_id, winner.id),
        )
        database.db.execute(
            """UPDATE ttt_player_stats
               SET losses=losses+1, current_streak=0
               WHERE guild_id=? AND user_id=?""",
            (guild_id, loser.id),
        )
    database.db.commit()

def ttt_stats_text(guild_id, member):
    row = database.db.execute(
        """SELECT wins, losses, draws, current_streak, best_streak
           FROM ttt_player_stats WHERE guild_id=? AND user_id=?""",
        (guild_id, member.id),
    ).fetchone()
    if not row:
        return "Wins: **0** · Losses: **0** · Draws: **0**\nCurrent streak: **0** · Best streak: **0**"
    wins, losses, draws, current, best = row
    return (
        f"Wins: **{wins}** · Losses: **{losses}** · Draws: **{draws}**\n"
        f"Current streak: **{current}** · Best streak: **{best}**"
    )

def ttt_embed(board, player_x, player_o, turn, status="In progress", seconds_left=None):
    cells = [board[i] if board[i] else "＋" for i in range(9)]
    board_text = (
        f"**{cells[0]}　{cells[1]}　{cells[2]}**\n"
        "━━━━━━━━━━━━━━\n"
        f"**{cells[3]}　{cells[4]}　{cells[5]}**\n"
        "━━━━━━━━━━━━━━\n"
        f"**{cells[6]}　{cells[7]}　{cells[8]}**"
    )
    embed = discord.Embed(
        title="🎮  TIC TAC TOE",
        description=f"*A classic 3×3 battle!*\n\n{board_text}",
        color=_theme_colour("accent_vibrant"),
    )
    embed.add_field(name="❌  Player X", value=f"{player_x.mention}\n{ttt_stats_text(player_x.guild.id, player_x)}", inline=True)
    embed.add_field(name="⭕  Player O", value=f"{player_o.mention}\n{ttt_stats_text(player_o.guild.id, player_o)}", inline=True)
    embed.add_field(name="Game status", value=status, inline=False)
    if turn:
        player = player_x if turn == player_x.id else player_o
        symbol = "❌" if turn == player_x.id else "⭕"
        timer_text = f"\n⏳ **{seconds_left}s** to move." if seconds_left is not None else ""
        embed.add_field(
            name="▶  Your Turn",
            value=f"{symbol} {player.mention}\nPlace your mark on an empty tile.{timer_text}",
            inline=False,
        )
    embed.set_footer(text="Nebula Manager • Tic Tac Toe")
    return embed

def ttt_result_embed(game, result, winner=None):
    if winner:
        title = "🏆  Game Over!"
        description = f"🎉 **{winner.mention} won the match!**"
        color = _theme_colour("success")
        result_value = f"🏆 Winner: {winner.mention}"
    elif result == "draw":
        title = "🤝  It's a Draw!"
        description = "Both players played well. Nobody won this round."
        color = _theme_colour("accent_lavender")
        result_value = "🤝 Result: Draw"
    else:
        title = "🛑  Game Stopped"
        description = "The match was stopped by a player."
        color = _theme_colour("danger")
        result_value = "Game status: Stopped"

    embed = discord.Embed(title=title, description=description, color=color)
    embed.add_field(name="Players", value=f"❌ {game.player_x.mention}\n⭕ {game.player_o.mention}", inline=True)
    embed.add_field(name="Result", value=result_value, inline=True)
    embed.add_field(name="Match stats", value=f"**{game.player_x.display_name}:**\n{ttt_stats_text(game.guild_id, game.player_x)}\n\n**{game.player_o.display_name}:**\n{ttt_stats_text(game.guild_id, game.player_o)}", inline=False)
    embed.set_footer(text="Nebula Manager • Tic Tac Toe")
    return embed

class TicTacToeView(discord.ui.View):
    TURN_SECONDS = 60

    def __init__(self, player_x, player_o, guild_id=None):
        super().__init__(timeout=1800)
        self.player_x = player_x
        self.player_o = player_o
        self.guild_id = guild_id or getattr(getattr(player_x, "guild", None), "id", 0)
        self.board = [None] * 9
        self.turn = player_x.id
        self.finished = False
        self.result = None
        self.winner_member = None
        self.message = None
        self.turn_task = None
        self.draw_offer_by = None
        self.started_at = asyncio.get_running_loop().time()
        self.lock = asyncio.Lock()
        for index in range(9):
            self.add_item(TicTacToeCell(index, self))
        self.stop_button = TicTacToeStopButton(self)
        self.draw_button = TicTacToeDrawButton(self)
        self.restart_button = TicTacToeRestartButton(self)
        self.add_item(self.stop_button)
        self.add_item(self.draw_button)
        self.add_item(self.restart_button)
        self._start_turn_timer()

    async def on_timeout(self):
        self._cancel_timer()
        if not self.finished:
            self.finished = True
            self.result = "stopped"
        self._finish_controls()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def interaction_check(self, interaction):
        if interaction.user.id not in (self.player_x.id, self.player_o.id):
            await interaction.response.send_message("This isn't your game.", ephemeral=True)
            return False
        return True

    def winner(self):
        lines = (
            (0, 1, 2), (3, 4, 5), (6, 7, 8),
            (0, 3, 6), (1, 4, 7), (2, 5, 8),
            (0, 4, 8), (2, 4, 6),
        )
        for a, b, c in lines:
            if self.board[a] and self.board[a] == self.board[b] == self.board[c]:
                return self.board[a]
        return None

    def _cancel_timer(self):
        if self.turn_task and not self.turn_task.done():
            self.turn_task.cancel()
        self.turn_task = None

    def _start_turn_timer(self):
        self._cancel_timer()
        if not self.finished:
            self.turn_task = asyncio.create_task(self._turn_timeout(self.turn))

    async def _turn_timeout(self, expected_turn):
        try:
            deadline = asyncio.get_running_loop().time() + self.TURN_SECONDS
            last_shown = None
            while not self.finished and self.turn == expected_turn:
                remaining = max(0, int(deadline - asyncio.get_running_loop().time() + 0.999))
                if remaining <= 0:
                    break

                # Refresh the visible countdown every 5 seconds to avoid API rate limits.
                if self.message is not None and (last_shown is None or (last_shown - remaining) >= 5 or remaining <= 5):
                    try:
                        await self.message.edit(
                            embed=ttt_embed(
                                self.board, self.player_x, self.player_o,
                                expected_turn, seconds_left=remaining
                            ),
                            view=self,
                        )
                        last_shown = remaining
                    except discord.NotFound:
                        return
                    except discord.HTTPException:
                        pass

                await asyncio.sleep(min(5, remaining))

            async with self.lock:
                if self.finished or self.turn != expected_turn or self.message is None:
                    return

                self.finished = True
                self.result = "timeout"
                timed_out = self.player_x if expected_turn == self.player_x.id else self.player_o
                winner = self.player_o if timed_out.id == self.player_x.id else self.player_x
                self.winner_member = winner
                ttt_record_result(self.guild_id, self.player_x, self.player_o, winner)
                self._finish_controls()
                try:
                    await self.message.edit(
                        embed=ttt_embed(self.board, self.player_x, self.player_o, None, f"⌛ {timed_out.mention} ran out of time. {winner.mention} wins!"),
                        view=self,
                    )
                    await self.message.reply(embed=ttt_result_embed(self, "win", winner))
                except discord.HTTPException:
                    pass
        except asyncio.CancelledError:
            pass

    async def play_cell(self, interaction, index):
        async with self.lock:
            if self.finished:
                return await interaction.response.send_message("This match has ended. Use Rematch to play again.", ephemeral=True)
            if interaction.user.id != self.turn:
                return await interaction.response.send_message("It's not your turn yet.", ephemeral=True)
            if self.board[index] is not None:
                return await interaction.response.send_message("That tile is already taken.", ephemeral=True)

            self._cancel_timer()
            self.draw_offer_by = None
            self.draw_button.label = "Offer Draw"
            self.draw_button.disabled = False
            symbol = "❌" if interaction.user.id == self.player_x.id else "⭕"
            self.board[index] = symbol
            for child in self.children:
                if isinstance(child, TicTacToeCell) and child.index == index:
                    child.label = symbol
                    child.style = discord.ButtonStyle.danger if symbol == "❌" else discord.ButtonStyle.primary
                    child.disabled = True
            winner_symbol = self.winner()

            if winner_symbol:
                self.finished = True
                self.result = "win"
                self.winner_member = self.player_x if winner_symbol == "❌" else self.player_o
                ttt_record_result(self.guild_id, self.player_x, self.player_o, self.winner_member)
                self._finish_controls()
                try:
                    await interaction.response.edit_message(
                        content=None,
                        embed=ttt_embed(self.board, self.player_x, self.player_o, None, f"🏆 {self.winner_member.mention} wins!"),
                        view=self,
                    )
                    await interaction.followup.send(embed=ttt_result_embed(self, "win", self.winner_member))
                except discord.HTTPException:
                    pass
                return

            if all(self.board):
                self.finished = True
                self.result = "draw"
                ttt_record_result(self.guild_id, self.player_x, self.player_o, None)
                self._finish_controls()
                try:
                    await interaction.response.edit_message(
                        content=None,
                        embed=ttt_embed(self.board, self.player_x, self.player_o, None, "🤝 It's a draw!"),
                        view=self,
                    )
                    await interaction.followup.send(embed=ttt_result_embed(self, "draw"))
                except discord.HTTPException:
                    pass
                return

            self.turn = self.player_o.id if self.turn == self.player_x.id else self.player_x.id
            self._start_turn_timer()
            try:
                await interaction.response.edit_message(
                    content=None,
                    embed=ttt_embed(self.board, self.player_x, self.player_o, self.turn, seconds_left=self.TURN_SECONDS),
                    view=self,
                )
            except discord.HTTPException:
                pass

    def _finish_controls(self):
        self._cancel_timer()
        for child in self.children:
            if isinstance(child, TicTacToeCell):
                child.disabled = True
        self.stop_button.disabled = True
        self.draw_button.disabled = True
        self.restart_button.disabled = False

    async def stop_match(self, interaction):
        async with self.lock:
            if self.finished:
                return await interaction.response.send_message("This match has already ended.", ephemeral=True)
            self.finished = True
            self.result = "stopped"
            self._finish_controls()
            try:
                await interaction.response.edit_message(
                    content=None,
                    embed=ttt_embed(self.board, self.player_x, self.player_o, None, "🛑 Match stopped."),
                    view=self,
                )
                await interaction.followup.send(embed=ttt_result_embed(self, "stopped"))
            except discord.HTTPException:
                pass

    async def offer_draw(self, interaction):
        async with self.lock:
            if self.finished:
                return await interaction.response.send_message("This match has already ended.", ephemeral=True)
            if self.draw_offer_by is not None:
                return await interaction.response.send_message("A draw offer is already waiting for a response.", ephemeral=True)
            self.draw_offer_by = interaction.user.id
            self.draw_button.disabled = True
            self.draw_button.label = "Draw Offered"
            opponent = self.player_o if interaction.user.id == self.player_x.id else self.player_x
            try:
                await interaction.response.edit_message(view=self)
                await interaction.followup.send(
                    f"🤝 {interaction.user.mention} offered a draw. {opponent.mention}, do you accept?",
                    view=TicTacToeDrawResponse(self, interaction.user.id),
                )
            except discord.HTTPException:
                pass

    async def resolve_draw(self, interaction, accepted, offerer_id):
        expected_responder = self.player_o.id if offerer_id == self.player_x.id else self.player_x.id
        if interaction.user.id != expected_responder:
            return await interaction.response.send_message("Only your opponent can respond to this draw offer.", ephemeral=True)
        await interaction.response.defer()
        async with self.lock:
            if self.finished or self.draw_offer_by != offerer_id:
                return await interaction.followup.send("This draw offer is no longer active.", ephemeral=True)
            if accepted:
                self.finished = True
                self.result = "draw"
                self.draw_offer_by = None
                self._cancel_timer()
                ttt_record_result(self.guild_id, self.player_x, self.player_o, None)
                self._finish_controls()
                try:
                    await interaction.edit_original_response(content="🤝 Draw accepted.", view=None)
                except discord.HTTPException:
                    pass
                if self.message:
                    try:
                        await self.message.edit(
                            embed=ttt_embed(self.board, self.player_x, self.player_o, None, "🤝 Draw accepted."),
                            view=self,
                        )
                        await self.message.reply(embed=ttt_result_embed(self, "draw"))
                    except discord.HTTPException:
                        pass
            else:
                self.draw_offer_by = None
                self.draw_button.disabled = False
                self.draw_button.label = "Offer Draw"
                try:
                    await interaction.edit_original_response(content="❌ Draw declined. The match continues.", view=None)
                except discord.HTTPException:
                    pass
                if self.message:
                    try:
                        await self.message.edit(view=self)
                    except discord.HTTPException:
                        pass

    async def restart_match(self, interaction):
        async with self.lock:
            if self.guild_id and not ttt_is_enabled(self.guild_id):
                return await interaction.response.send_message("🔒 Tic Tac Toe is currently disabled by the server owner.", ephemeral=True)
            if not self.finished:
                return await interaction.response.send_message("Rematch is available only after the match ends.", ephemeral=True)
            self.board = [None] * 9
            self.turn = self.player_x.id
            self.finished = False
            self.result = None
            self.winner_member = None
            self.draw_offer_by = None
            self.started_at = asyncio.get_running_loop().time()
            for child in self.children:
                if isinstance(child, TicTacToeCell):
                    child.label = "＋"
                    child.disabled = False
                    child.style = discord.ButtonStyle.secondary
            self.stop_button.disabled = False
            self.draw_button.disabled = False
            self.draw_button.label = "Offer Draw"
            self.restart_button.disabled = True
            self._start_turn_timer()
            try:
                await interaction.response.edit_message(
                    content=f"🎮 **Rematch started!** {self.player_x.mention} vs {self.player_o.mention}",
                    embed=ttt_embed(self.board, self.player_x, self.player_o, self.turn, seconds_left=self.TURN_SECONDS),
                    view=self,
                )
            except discord.HTTPException:
                pass

class TicTacToeCell(discord.ui.Button):
    def __init__(self, index, game):
        super().__init__(label="＋", style=discord.ButtonStyle.secondary, row=index // 3)
        self.index = index
        self.game = game

    async def callback(self, interaction):
        if not await self.game.interaction_check(interaction):
            return
        await self.game.play_cell(interaction, self.index)

class TicTacToeStopButton(discord.ui.Button):
    def __init__(self, game):
        super().__init__(label="Stop", emoji="🛑", style=discord.ButtonStyle.danger, row=3)
        self.game = game

    async def callback(self, interaction):
        if not await self.game.interaction_check(interaction):
            return
        await self.game.stop_match(interaction)

class TicTacToeDrawButton(discord.ui.Button):
    def __init__(self, game):
        super().__init__(label="Offer Draw", emoji="🤝", style=discord.ButtonStyle.secondary, row=3)
        self.game = game

    async def callback(self, interaction):
        if not await self.game.interaction_check(interaction):
            return
        await self.game.offer_draw(interaction)

class TicTacToeRestartButton(discord.ui.Button):
    def __init__(self, game):
        super().__init__(label="Rematch", emoji="🔄", style=discord.ButtonStyle.primary, row=3, disabled=True)
        self.game = game

    async def callback(self, interaction):
        if not await self.game.interaction_check(interaction):
            return
        await self.game.restart_match(interaction)

class TicTacToeDrawResponse(discord.ui.View):
    def __init__(self, game, offerer_id):
        super().__init__(timeout=60)
        self.game = game
        self.offerer_id = offerer_id

    @discord.ui.button(label="Accept Draw", emoji="✅", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        await self.game.resolve_draw(interaction, True, self.offerer_id)
        self.stop()

    @discord.ui.button(label="Decline", emoji="✖️", style=discord.ButtonStyle.danger)
    async def decline(self, interaction, button):
        await self.game.resolve_draw(interaction, False, self.offerer_id)
        self.stop()

    async def on_timeout(self):
        if not self.game.finished and self.game.draw_offer_by == self.offerer_id:
            self.game.draw_offer_by = None
            self.game.draw_button.disabled = False
            self.game.draw_button.label = "Offer Draw"
            if self.game.message:
                try:
                    await self.game.message.edit(view=self.game)
                except discord.HTTPException:
                    pass

class TicTacToeLobby(discord.ui.View):
    """Open challenge lobby. The command author is Player X; the joiner is Player O."""
    def __init__(self, creator=None):
        super().__init__(timeout=300)
        self.players = [creator] if creator is not None else []
        self.message = None
        self.lock = asyncio.Lock()
        if creator is not None:
            for child in self.children:
                if isinstance(child, discord.ui.Button) and child.label.startswith("Join Game"):
                    child.label = "Join Game (1/2)"

    @discord.ui.button(label="Join Game (0/2)", emoji="🎮", style=discord.ButtonStyle.success)
    async def join_game(self, interaction, button):
        async with self.lock:
            if interaction.guild and not ttt_is_enabled(interaction.guild.id):
                await interaction.response.send_message("🔒 Tic Tac Toe is currently disabled by the server owner.", ephemeral=True)
                return
            if interaction.user.bot:
                await interaction.response.send_message("Bots can't join this game.", ephemeral=True)
                return
            if any(member.id == interaction.user.id for member in self.players):
                await interaction.response.send_message("You're already in this lobby.", ephemeral=True)
                return
            if len(self.players) >= 2:
                await interaction.response.send_message("This lobby is already full.", ephemeral=True)
                return

            self.players.append(interaction.user)
            player_x, player_o = self.players
            game = TicTacToeView(player_x, player_o, interaction.guild.id)
            await interaction.response.edit_message(
                content=f"🎮 **Match started!**\n❌ Player X: {player_x.mention}\n⭕ Player O: {player_o.mention}",
                embed=ttt_embed(game.board, player_x, player_o, player_x.id, seconds_left=game.TURN_SECONDS),
                view=game
            )
            game.message = await interaction.original_response()
            self.stop()

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⌛ This Tic Tac Toe lobby expired.", view=self)
            except discord.HTTPException:
                pass

class TicTacToeChallenge(discord.ui.View):
    def __init__(self, challenger, opponent):
        super().__init__(timeout=60)
        self.challenger = challenger
        self.opponent = opponent
        self.message = None

    @discord.ui.button(label="Accept", emoji="✅", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        if interaction.guild and not ttt_is_enabled(interaction.guild.id):
            await interaction.response.send_message("🔒 Tic Tac Toe is currently disabled by the server owner.", ephemeral=True)
            return
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message("Only the challenged member can accept.", ephemeral=True)
            return
        game = TicTacToeView(self.challenger, self.opponent, interaction.guild.id)
        try:
            await interaction.response.edit_message(
                content=f"🎮 Challenge accepted! {self.challenger.mention} vs {self.opponent.mention}",
                embed=ttt_embed(game.board, self.challenger, self.opponent, self.challenger.id, seconds_left=game.TURN_SECONDS),
                view=game,
            )
            game.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        self.stop()

    @discord.ui.button(label="Decline", emoji="✖️", style=discord.ButtonStyle.danger)
    async def decline(self, interaction, button):
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message("Only the challenged member can decline.", ephemeral=True)
            return
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=f"❌ {self.opponent.mention} declined the challenge.", embed=None, view=self
        )
        self.stop()

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⌛ Tic Tac Toe challenge expired.", embed=None, view=self)
            except discord.HTTPException:
                pass

def ttt_is_enabled(guild_id: int) -> bool:
    row = database.db.execute(
        "SELECT enabled FROM ttt_settings WHERE guild_id=?",
        (guild_id,)
    ).fetchone()
    return bool(row[0]) if row else True

async def send_ttt_lobby(ctx):
    lobby = TicTacToeLobby()
    lobby.message = await ctx.send(
        embed=discord.Embed(
            title="🎮 NEBULA MANAGER • TIC TAC TOE",
            description=(
                "**Two players can join this lobby.**\n"
                "Click **Join Game** to take a player slot.\n\n"
                "Players joined: **0/2**"
            ),
            color=_theme_colour("accent_primary"),
        ),
        view=lobby,
    )

class GamesCog(commands.Cog):
    """Polls, giveaways, Guess the Number, and Tic Tac Toe games."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
      name="poll",
      description="Create a numbered poll with one vote per member.",
      help=("Create a numbered poll. Put the question on the first line and one option per following line.\n"
            "Usage: `$poll <duration> <question>\n<option 1>\n<option 2>...`\n"
            "Example: `$poll 10m What should we add?\nNew products\nPayment methods\nNew services`\n"
            "Supports 2 or more options using paginated voting (25 choices per page). Votes and closing time survive bot restarts; members can change their vote.")
    )
    @commands.guild_only()
    @discord.app_commands.describe(
      duration='How long it lasts, such as 10m, 2h, or 1d.',
      poll_content='Put the question on the first line and each option on its own following line.'
    )
    async def poll(self, ctx, duration: str, *, poll_content: str):
      lines = [line.strip() for line in poll_content.splitlines() if line.strip()]
      if len(lines) < 3:
        return await ctx.reply("❌ Put the question on the first line, then at least two options on separate lines.", mention_author=False)
      question = lines[0]
      choices = [line.lstrip("-• ").strip() for line in lines[1:] if line.strip()]
      if any(len(x) > 95 for x in choices):
        return await ctx.reply("❌ Each option must be 95 characters or fewer.", mention_author=False)
      await _create_and_start_poll(ctx, duration, question, choices)

    @discord.app_commands.describe(duration='How long it lasts, such as 10m, 2h, or 1d.', winners='The number of giveaway winners.')
    @commands.hybrid_command(description='Start a giveaway with button entry.')
    async def gstart(self, ctx, duration: str, winners: int, *, prize: str):
      """Start a button-entry giveaway. Example: $gstart 1d 2 Netflix Premium."""
      await ensure_mod(ctx, "manage_guild")
      seconds = parse_interval(duration)
      if winners < 1 or winners > 20:
        raise commands.BadArgument("Winner count must be between 1 and 20.")
      if not prize.strip() or len(prize) > 200:
        raise commands.BadArgument("Prize must be between 1 and 200 characters.")
      ends_at = time.time() + seconds
      cursor = database.db.execute(
        "INSERT INTO giveaways (guild_id,channel_id,prize,winners_count,ends_at) VALUES (?,?,?,?,?)",
        (ctx.guild.id, ctx.channel.id, prize.strip(), winners, ends_at)
      )
      giveaway_id = cursor.lastrowid
      database.db.commit()

      embed = discord.Embed(
        title="🎉 Giveaway!",
        description=(
          f"**Prize:** {prize.strip()}\n"
          f"**Winners:** {winners}\n"
          f"**Ends:** <t:{int(ends_at)}:F> (<t:{int(ends_at)}:R>)\n"
          f"**Giveaway ID:** `{giveaway_id}`\n\n"
          "Press the button below to enter!"
        ),
        color=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow()
      )
      embed.set_footer(text="Nebula Manager Giveaways")
      message = await ctx.send(embed=embed, view=GiveawayView(giveaway_id))
      database.db.execute("UPDATE giveaways SET message_id=? WHERE id=?", (message.id, giveaway_id))
      database.db.commit()
      await ctx.reply(f"✅ Giveaway **#{giveaway_id}** started.")

    @discord.app_commands.describe(giveaway_id="The giveaway's ID.")
    @commands.hybrid_command(description='End an active giveaway early.')
    async def gend(self, ctx, giveaway_id: int):
      """End a giveaway early and select its winners."""
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT guild_id FROM giveaways WHERE id=?", (giveaway_id,)).fetchone()
      if not row or row[0] != ctx.guild.id:
        return await ctx.reply("Giveaway not found in this server.")
      winners, error = await finish_giveaway(giveaway_id)
      if error:
        return await ctx.reply(error)
      if winners:
        await ctx.reply(f"✅ Giveaway **#{giveaway_id}** ended and winner(s) were selected.")

    @discord.app_commands.describe(giveaway_id="The giveaway's ID.", duration='How long it lasts, such as 10m, 2h, or 1d.', winners='The number of giveaway winners.')
    @commands.hybrid_command(name="gedit", description="Edit an active giveaway's prize, end time, and winner count.")
    @commands.guild_only()
    async def giveaway_edit(self, ctx, giveaway_id: int, duration: str, winners: int, *, prize: str):
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT channel_id,message_id,ended FROM giveaways WHERE id=? AND guild_id=?",
                       (giveaway_id,ctx.guild.id)).fetchone()
      if not row:
        return await ctx.reply("Giveaway not found.")
      channel_id,message_id,ended = row
      if ended:
        return await ctx.reply("You can only edit an active giveaway.")
      if not 1 <= winners <= 20:
        return await ctx.reply("Winner count must be between 1 and 20.")
      ends_at = time.time() + parse_interval(duration)
      database.db.execute("UPDATE giveaways SET prize=?,winners_count=?,ends_at=? WHERE id=?",
                 (prize[:200],winners,ends_at,giveaway_id))
      database.db.commit()
      channel = ctx.guild.get_channel(channel_id)
      if channel and message_id:
        try:
          message = await channel.fetch_message(message_id)
          embed = discord.Embed(title="🎉 Giveaway!",
            description=f"**Prize:** {prize[:200]}\n**Winners:** {winners}\n**Ends:** <t:{int(ends_at)}:F> (<t:{int(ends_at)}:R>)\n**Giveaway ID:** `{giveaway_id}`\n\nPress the button below to enter!",
            color=_theme_colour("accent_primary"))
          embed.set_footer(text="Nebula Manager Giveaways")
          await message.edit(embed=embed,view=GiveawayView(giveaway_id))
        except discord.HTTPException:
          return await ctx.reply("Giveaway details updated in the database, but I couldn't edit its original message.")
      await ctx.reply(f"✅ Giveaway **#{giveaway_id}** updated.")

    @discord.app_commands.describe(giveaway_id="The giveaway's ID.")
    @commands.hybrid_command(description='Select replacement winner(s) for an ended giveaway.')
    async def greroll(self, ctx, giveaway_id: int):
      """Select new winner(s) from an ended giveaway."""
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT guild_id,ended FROM giveaways WHERE id=?", (giveaway_id,)).fetchone()
      if not row or row[0] != ctx.guild.id:
        return await ctx.reply("Giveaway not found in this server.")
      if not row[1]:
        return await ctx.reply("End the giveaway before rerolling.")
      winners, error = await finish_giveaway(giveaway_id, reroll=True)
      if error:
        return await ctx.reply(error)
      await ctx.reply(
        f"🎲 New winner(s) for giveaway **#{giveaway_id}**: "
        + ", ".join(f"<@{user_id}>" for user_id in winners),
        allowed_mentions=discord.AllowedMentions(users=True)
      )

    @commands.hybrid_command(description='List active giveaways in this server.')
    async def glist(self, ctx):
      """List active giveaways in this server."""
      rows = database.db.execute(
        "SELECT id,prize,winners_count,ends_at FROM giveaways WHERE guild_id=? AND ended=0 ORDER BY ends_at",
        (ctx.guild.id,)
      ).fetchall()
      if not rows:
        return await ctx.reply("There are no active giveaways.")
      lines = [
        f"• **#{gid}** — {str(prize)[:120]} | {count} winner(s) | ends <t:{int(ends)}:R>"
        for gid, prize, count, ends in rows[:25]
      ]
      output = "**Active giveaways:**\n" + "\n".join(lines)
      if len(output) > 1900:
        output = output[:1900].rsplit("\n", 1)[0] + "\n…"
      await ctx.reply(output, allowed_mentions=discord.AllowedMentions.none())

    @discord.app_commands.describe(minimum='The lowest number for the game.', maximum='The highest number for the game.')
    @commands.hybrid_command(name="guessstart", description="Start a number guessing game in this channel.")
    @commands.guild_only()
    async def guess_start(self, ctx, minimum: int = 1, maximum: int = 100):
      if minimum < 0 or maximum > 1000000 or minimum >= maximum:
        raise commands.BadArgument("Choose a valid range: minimum must be lower than maximum, and maximum cannot exceed 1,000,000.")
      existing = database.db.execute(
        "SELECT 1 FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      if existing:
        return await ctx.reply("🎯 A guessing game is already running in this channel. Use `$guessstop` first.")

      answer = random.randint(minimum, maximum)
      database.db.execute(
        """INSERT INTO number_guess_games
          (guild_id,channel_id,answer,minimum,maximum,started_by,started_at,rounds_total,rounds_played)
          VALUES (?,?,?,?,?,?,?,1,0)""",
        (ctx.guild.id, ctx.channel.id, answer, minimum, maximum, ctx.author.id, time.time())
      )
      database.db.commit()
      await _set_guess_channel_lock(ctx.channel, False)
      _schedule_guess_hint(ctx.guild.id, ctx.channel.id, ctx.channel)

      embed = discord.Embed(
        title="🎯 Guess the Number!",
        description=(
          f"I'm thinking of a number between **{minimum:,}** and **{maximum:,}**.\n"
          "Type `$guess <number>` to make a guess.\n"
          "Hints: too high/low, even/odd, and close/far. First correct guess wins!"
        ),
        colour=_theme_colour("accent_primary")
      )
      embed.set_footer(text="Nebula Manager • No cooldown")
      await ctx.reply(embed=embed)

      secret = discord.Embed(
        title="🔐 Your Secret Number",
        description=(
          f"Your game in **{ctx.guild.name}** has started.\n"
          f"The correct number is **{answer:,}**.\n"
          "Keep this private so everyone gets a fair chance!"
        ),
        colour=_theme_colour("accent_primary")
      )
      if not getattr(ctx.author, "bot", False):
        try:
          await ctx.author.send(embed=secret)
        except (discord.Forbidden, discord.HTTPException):
          await ctx.send(
            f"{ctx.author.mention}, I couldn't DM you. Enable server-member DMs to receive the secret number.",
            allowed_mentions=discord.AllowedMentions(users=True)
          )

    @discord.app_commands.describe(guess_input='Enter one number (20) or a range (1-20).')
    @commands.hybrid_command(name="guess", description="Guess a number or test a range (example: 1-20).")
    @commands.guild_only()
    async def guess_number(self, ctx, guess_input: str):
      # Keep this parameter as TEXT so discord.py never tries to convert
      # a range such as 1-20 into an integer before this callback runs.
      raw_guess = str(guess_input).strip().replace("–", "-").replace("—", "-")
      range_match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", raw_guess)
      range_guess = None
      if range_match:
        range_low, range_high = map(int, range_match.groups())
        if range_low > range_high:
          return await ctx.reply("❌ Invalid range. Use the smaller number first, for example `$guess 1-20`.")
        range_guess = (range_low, range_high)
        number_value = None
      else:
        try:
          number_value = int(raw_guess)
        except (TypeError, ValueError):
          return await ctx.reply("❌ Enter a number or a range, for example `$guess 20` or `$guess 1-20`.")

      row = database.db.execute(
        "SELECT answer,minimum,maximum FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      if not row:
        return await ctx.reply("There isn't a game running here. Start one with `$guessstart`.")
      answer, minimum, maximum = row
      if range_guess is not None:
        range_low, range_high = range_guess
        if range_low < minimum or range_high > maximum:
          return await ctx.reply(f"❌ Your range must stay between **{minimum:,}** and **{maximum:,}**.")
        if range_low == range_high:
          number_value = range_low
          range_guess = None
        elif answer < range_low:
          return await ctx.reply(f"⬇️ The secret number is **lower than {range_low:,}**.")
        elif answer > range_high:
          return await ctx.reply(f"⬆️ The secret number is **higher than {range_high:,}**.")
        else:
          return await ctx.reply(f"🎯 The secret number is **inside {range_low:,}–{range_high:,}**. Narrow your range and try again!")

      number = number_value
      starter_row = database.db.execute(
        "SELECT started_by FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      starter_id = starter_row[0] if starter_row else None
      if number < minimum or number > maximum:
        return await ctx.reply(f"Pick a number between **{minimum:,}** and **{maximum:,}**.")

      if number < answer:
        # Only react with + when the guess is below the secret number.
        if ctx.message is not None:
          try:
            await ctx.message.add_reaction("➕")
          except discord.HTTPException:
            pass
        _schedule_guess_hint(ctx.guild.id, ctx.channel.id, ctx.channel)
        return
      if number > answer:
        # Only react with - when the guess is above the secret number.
        if ctx.message is not None:
          try:
            await ctx.message.add_reaction("➖")
          except discord.HTTPException:
            pass
        _schedule_guess_hint(ctx.guild.id, ctx.channel.id, ctx.channel)
        return

      task = _guess_hint_tasks.pop((ctx.guild.id, ctx.channel.id), None)
      if task and not task.done():
        task.cancel()
      await _set_guess_channel_lock(ctx.channel, True)

      today = datetime.now(timezone.utc).date().isoformat()
      database.db.execute(
        """INSERT INTO number_guess_scores (guild_id,user_id,wins) VALUES (?,?,1)
          ON CONFLICT(guild_id,user_id) DO UPDATE SET wins=wins+1""",
        (ctx.guild.id, ctx.author.id)
      )
      database.db.execute(
        "INSERT INTO number_guess_wins (guild_id,user_id,game_date) VALUES (?,?,?)",
        (ctx.guild.id, ctx.author.id, today)
      )
      database.db.execute(
        "DELETE FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      )
      database.db.commit()

      embed = discord.Embed(
        title="🏆 Correct Guess!",
        description=f"{ctx.author.mention} guessed **{answer:,}** correctly and won the game!",
        colour=_theme_colour("accent_magenta")
      )
      embed.set_footer(text="Start another game with $guessstart")
      await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions(users=True))

      if starter_id:
        starter = ctx.guild.get_member(starter_id)
        if starter:
          notice = discord.Embed(
            title="🏆 Your Guessing Game Has a Winner!",
            description=(
              f"{ctx.author.mention} won the game in **{ctx.channel.mention}**!\n"
              f"The correct number was **{answer:,}**."
            ),
            colour=_theme_colour("accent_magenta")
          )
          if not getattr(starter, "bot", False):
            try:
              await starter.send(embed=notice)
            except (discord.Forbidden, discord.HTTPException):
              pass

    @commands.hybrid_command(name="guesshint", description="Give a hint for the active number game.")
    @commands.guild_only()
    async def guess_hint(self, ctx):
      row = database.db.execute(
        "SELECT answer,minimum,maximum FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      if not row:
        return await ctx.reply("There isn't a game running in this channel.")
      task = _guess_hint_tasks.pop((ctx.guild.id, ctx.channel.id), None)
      if task and not task.done():
        task.cancel()
      await ctx.reply("🔒 Giving a hint — chat will briefly pause.")
      await _send_guess_hint(ctx.channel, row[0], row[1], row[2], temporary_lock=True)
      _schedule_guess_hint(ctx.guild.id, ctx.channel.id, ctx.channel)

    @commands.hybrid_command(name="guessstop", description="Stop the active number game in this channel.")
    @commands.guild_only()
    async def guess_stop(self, ctx):
      task = _guess_hint_tasks.pop((ctx.guild.id, ctx.channel.id), None)
      if task and not task.done():
        task.cancel()
      await _set_guess_channel_lock(ctx.channel, False)
      result = database.db.execute(
        "DELETE FROM number_guess_games WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      )
      database.db.commit()
      if result.rowcount:
        await ctx.reply("🛑 The guessing game has been stopped.")
      else:
        await ctx.reply("There isn't a game running in this channel.")

    @commands.hybrid_command(name="guessleaderboard", aliases=["guesslb"], description="Show the all-time number game leaderboard.")
    @commands.guild_only()
    async def guess_leaderboard(self, ctx):
      await _send_guess_leaderboard(ctx, daily=False)

    @commands.command(name="guessdaily", help="Show today's number game leaderboard.")
    @commands.guild_only()
    async def guess_daily(self, ctx):
      await _send_guess_leaderboard(ctx, daily=True)

    @commands.command(name="tttmode", help="Enable or disable Tic Tac Toe: $tttmode on/off")
    @commands.guild_only()
    async def tttmode(self, ctx, mode: str):
        if not is_main_owner(ctx.author):
            ctx._nebula_denied = True
            await ctx.reply("⛔ Only the Main Owner can use this command.", mention_author=False)
            return
        mode = mode.lower()
        if mode not in ("on", "off"):
            await ctx.reply("Usage: `$tttmode on` or `$tttmode off`", mention_author=False)
            return
        enabled = 1 if mode == "on" else 0
        database.db.execute(
            """INSERT INTO ttt_settings (guild_id, enabled) VALUES (?, ?)
               ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled""",
            (ctx.guild.id, enabled)
        )
        database.db.commit()
        if enabled:
            await ctx.reply("✅ Tic Tac Toe is now enabled. All three `$ttt` modes are available.")
        else:
            await ctx.reply("🔒 Tic Tac Toe is now disabled. All three `$ttt` modes are unavailable.")

    @commands.command(name="tttp", help="Send a public Tic Tac Toe panel for two members to join.")
    @commands.guild_only()
    async def tttpanel(self, ctx):
        if not ttt_is_enabled(ctx.guild.id):
            await ctx.reply("🔒 Tic Tac Toe is currently disabled by the server owner.", mention_author=False)
            return
        await send_ttt_lobby(ctx)

    @commands.command(name="ttt", help="Play Tic Tac Toe: $ttt | $ttt @member | $ttt @player1 @player2")
    async def ttt(self, ctx, player1: Optional[discord.Member] = None, player2: Optional[discord.Member] = None):
        if ctx.guild is None:
            await ctx.send("Tic Tac Toe can only be played in a server.")
            return
        if not ttt_is_enabled(ctx.guild.id):
            await ctx.reply("🔒 Tic Tac Toe is currently disabled by the server owner.", mention_author=False)
            return
        if player1 is None and player2 is None:
            # Dedicated $ttt lobby. Keep $tttp and its send_ttt_lobby panel untouched.
            lobby = TicTacToeLobby(ctx.author)
            lobby.message = await ctx.send(
                embed=discord.Embed(
                    title="🎮  TIC TAC TOE • OPEN CHALLENGE",
                    description=(
                        f"**{ctx.author.mention} is looking for an opponent!**\n"
                        f"❌ **Player X:** {ctx.author.mention} (challenge creator)\n"
                        "⭕ **Player O:** Waiting for a player...\n\n"
                        "Tap **Join Game (1/2)** to become Player O.\n\n"
                        "**How to play**\n"
                        "• The command author is automatically Player X and moves first.\n"
                        "• One other member joins as Player O.\n"
                        "• Each turn has a live countdown.\n"
                        "• Wins, draws, streaks and match statistics are tracked."
                    ),
                    color=_theme_colour("accent_primary"),
                ),
                view=lobby,
            )
            return
        if player1 is not None and player2 is None:
            opponent = player1
            if opponent.id == ctx.author.id or opponent.bot:
                await ctx.send("Choose another human member to challenge.")
                return
            challenge = TicTacToeChallenge(ctx.author, opponent)
            challenge.message = await ctx.send(
                f"🎯 {opponent.mention}, {ctx.author.mention} challenged you to Tic Tac Toe!",
                embed=discord.Embed(
                    title="Tic Tac Toe Challenge",
                    description=f"{ctx.author.mention} wants to play against you.\nAccept or decline below.",
                    color=_theme_colour("accent_primary"),
                ),
                view=challenge,
            )
            return
        if player1.id == player2.id or player1.bot or player2.bot:
            await ctx.send("Choose two different human members.")
            return
        game = TicTacToeView(player1, player2, ctx.guild.id)
        game.message = await ctx.send(
            f"🎮 Match started: {player1.mention} vs {player2.mention}",
            embed=ttt_embed(game.board, player1, player2, player1.id, seconds_left=game.TURN_SECONDS),
            view=game,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GamesCog(bot))
