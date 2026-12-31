"""Audit trail, system diagnostics, heartbeat/backups, server stats, and activity XP."""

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
import bot as bot_core
from bot import (
    BOT_COMMAND_LOG_CHANNEL_ID, PREFIX, PREFERRED_GEMINI_MODEL, START_TIME, bot,
    ensure_main_owner, ensure_mod, is_main_owner, is_manager, is_ticket_performance_staff,
    _is_anonymous_log_command, send_bot_command_log,
)

class UserInfoView(discord.ui.View):
  """Interactive Avatar & Roles buttons for $userinfo."""
  def __init__(self, target: discord.Member, *, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.target = target
    self.message = None

  @discord.ui.button(label="🖼️ Avatar", style=discord.ButtonStyle.secondary)
  async def show_avatar(self, interaction: discord.Interaction, button: discord.ui.Button):
    embed = discord.Embed(
      title=f"🖼️ Avatar • {self.target}",
      colour=self.target.top_role.colour if self.target.top_role.colour.value else _theme_colour("accent_primary"),
    )
    embed.set_image(url=self.target.display_avatar.url)
    await interaction.response.send_message(embed=embed, ephemeral=True)

  @discord.ui.button(label="🎭 Roles", style=discord.ButtonStyle.secondary)
  async def show_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
    roles = [r.mention for r in reversed(self.target.roles) if not r.is_default()]
    desc = " ".join(roles) if roles else "No roles assigned."
    if len(desc) > 3900:
      desc = desc[:3880].rsplit(" ", 1)[0] + " …"
    embed = discord.Embed(
      title=f"🎭 Roles • {self.target} ({len(roles)})",
      description=desc,
      colour=self.target.top_role.colour if self.target.top_role.colour.value else _theme_colour("accent_primary"),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

def _safe_calculate(expression: str):
  if len(expression) > 120:
    raise ValueError("Expression is too long.")
  tree = ast.parse(expression, mode="eval")
  allowed_binary = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
  allowed_unary = (ast.UAdd, ast.USub)

  def evaluate(node):
    if isinstance(node, ast.Expression):
      return evaluate(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
      return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, allowed_binary):
      left, right = evaluate(node.left), evaluate(node.right)
      if isinstance(node.op, ast.Pow) and abs(right) > 100:
        raise ValueError("Exponent is too large.")
      result = {
        ast.Add: lambda: left + right,
        ast.Sub: lambda: left - right,
        ast.Mult: lambda: left * right,
        ast.Div: lambda: left / right,
        ast.FloorDiv: lambda: left // right,
        ast.Mod: lambda: left % right,
        ast.Pow: lambda: left ** right,
      }[type(node.op)]()
      if isinstance(result, (int, float)) and abs(result) > 10**100:
        raise ValueError("Result is too large.")
      return result
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, allowed_unary):
      value = evaluate(node.operand)
      return value if isinstance(node.op, ast.UAdd) else -value
    raise ValueError("Use numbers, parentheses, and + - * / // % ** only.")

  return evaluate(tree)

def write_nebula_audit(guild_id, actor_id, category, action, details="", target_id=None,
                       channel_id=None, message_id=None, created_at=None):
  """Persist one audit event. Records are never auto-expired."""
  database.db.execute(
    "INSERT INTO nebula_audit_events "
    "(guild_id,actor_id,target_id,category,action,details,channel_id,message_id,created_at) "
    "VALUES (?,?,?,?,?,?,?,?,?)",
    (int(guild_id), int(actor_id) if actor_id else None,
     int(target_id) if target_id else None, str(category)[:40],
     str(action)[:100], str(details)[:1500], int(channel_id) if channel_id else None,
     int(message_id) if message_id else None, float(created_at or time.time()))
  )
  database.db.commit()

def audit_full_access(ctx):
  return bool(
    ctx.guild and (
      ctx.author.id == ctx.guild.owner_id
      or ctx.author.guild_permissions.administrator
      or ctx.author.guild_permissions.view_audit_log
      or is_manager(ctx.author)
    )
  )

def audit_ticket_staff_access(ctx):
  return bool(ctx.guild and is_ticket_performance_staff(ctx.author))

def audit_actor_allowed(ctx):
  return audit_full_access(ctx) or audit_ticket_staff_access(ctx)

def audit_format_row(ctx, row):
  event_id, actor_id, target_id, category, action, details, channel_id, message_id, created_at = row
  actor = f"<@{actor_id}>" if actor_id else "Unknown / system"
  target = f"<@{target_id}>" if target_id else "—"
  location = f"<#{channel_id}>" if channel_id else "—"
  jump = f" • [Jump](https://discord.com/channels/{ctx.guild.id}/{channel_id}/{message_id})" if channel_id and message_id else ""
  return (
    f"**#{event_id} · {discord.utils.escape_markdown(action)}**  · `{category}`\n"
    f"Actor: {actor}  • Target: {target}\n"
    f"Where: {location}  • <t:{int(created_at)}:f>{jump}\n"
    f"{discord.utils.escape_markdown(details or 'No extra details')[:500]}"
  )

class AuditLogPagerView(discord.ui.View):
  """Paginated & category-filterable view for $auditlog and $auditsearch."""

  def __init__(
    self,
    ctx,
    rows: list,
    *,
    title: str = "🌌 NEBULA — PERMANENT AUDIT LOG",
    footer_text: str = "Permanent records • No automatic expiry • Main Owner controls deletion",
    full_access: bool = True,
    per_page: int = 8,
    timeout: float = 180,
  ):
    super().__init__(timeout=timeout)
    self.ctx = ctx
    self.author_id = ctx.author.id
    self.rows = rows
    self.title = title
    self.footer_text = footer_text
    self.full_access = full_access
    self.per_page = per_page
    self.category_filter = "all"
    self.page = 1
    self.message = None
    cats = ["all", "ticket", "order", "moderation", "security", "server", "command", "message"] if full_access else ["all", "ticket", "order"]
    self.cat_select.options = [discord.SelectOption(label=("All Categories" if c == "all" else c.title()), value=c) for c in cats]
    self._sync_controls()

  def _filtered_rows(self) -> list:
    if self.category_filter == "all":
      return self.rows
    return [r for r in self.rows if str(r[3] or "").casefold() == self.category_filter]

  def _build_embed(self) -> discord.Embed:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(self.page, total_pages))
    start = (self.page - 1) * self.per_page
    chunk = filtered[start:start + self.per_page]
    desc = "No matching audit events were found." if not chunk else "\n\n".join(audit_format_row(self.ctx, row) for row in chunk)
    if len(desc) > 4000:
      desc = desc[:3980].rsplit("\n", 1)[0] + "\n…"
    cat_label = "All" if self.category_filter == "all" else self.category_filter.title()
    embed = discord.Embed(
      title=f"{self.title} ({cat_label})",
      description=desc,
      colour=_theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Page {self.page}/{total_pages} • {len(filtered)} event(s) • {self.footer_text}")
    return embed

  def _sync_controls(self) -> None:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.prev_btn.disabled = self.page <= 1
    self.next_btn.disabled = self.page >= total_pages
    for opt in self.cat_select.options:
      opt.default = (opt.value == self.category_filter)

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran this audit command can use these controls.", ephemeral=True)
      return False
    return True

  @discord.ui.select(placeholder="Filter by category…", options=[discord.SelectOption(label="All Categories", value="all")])
  async def cat_select(self, interaction: discord.Interaction, select: discord.ui.Select):
    if not await self._ensure_author(interaction):
      return
    self.category_filter = select.values[0]
    self.page = 1
    self._sync_controls()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="◀ Back", style=discord.ButtonStyle.secondary)
  async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.page = max(1, self.page - 1)
    self._sync_controls()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
  async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.page += 1
    self._sync_controls()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    try:
      await interaction.response.defer()
      if interaction.message is not None:
        await interaction.message.delete()
    except discord.HTTPException:
      pass

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

def record_command_usage(guild_id, user_id, command_name):
  """Persist successful command usage per server, member and command."""
  if not guild_id or not user_id or not command_name:
    return
  normalized = str(command_name).casefold().strip()
  if normalized == "commandstats":
    return
  database.db.execute(
    "INSERT INTO command_usage_stats (guild_id,user_id,command_name,uses,last_used) "
    "VALUES (?,?,?,?,?) ON CONFLICT(guild_id,user_id,command_name) "
    "DO UPDATE SET uses=uses+1,last_used=excluded.last_used",
    (int(guild_id), int(user_id), normalized, 1, time.time())
  )
  database.db.commit()

async def dashboard_heartbeat_worker():
  heartbeat_path = os.path.join(database._PROJECT_ROOT, "dashboard_heartbeat.json")
  temp_path = heartbeat_path + ".tmp"

  while not bot.is_closed():
    if bot.is_ready():
      now = time.time()
      payload = {
        "timestamp": now,
        "uptime_seconds": max(0, int(now - START_TIME)),
        "latency_ms": round(bot.latency * 1000, 2)
      }

      try:
        with open(temp_path, "w", encoding="utf-8") as heartbeat_file:
          json.dump(payload, heartbeat_file)
        os.replace(temp_path, heartbeat_path)
      except OSError as exc:
        print(f"[Dashboard Heartbeat] Write failed: {exc}", flush=True)

    await asyncio.sleep(30)

async def auto_backup_worker():
  await bot.wait_until_ready()
  while not bot.is_closed():
    try:
      saved = await asyncio.to_thread(database._run_scheduled_sqlite_backup, 7)
      print(f"[AUTO BACKUP] Saved SQLite backup: {os.path.basename(saved)}")
    except Exception as exc:
      print(f"[AUTO BACKUP ERROR] {type(exc).__name__}: {exc}")
    await asyncio.sleep(86400)

def _build_health_embed(guild: Optional[discord.Guild] = None, *, startup: bool = False) -> discord.Embed:
  """Build a live bot health embed shared by startup reporting and $health."""
  try:
    integrity = database.db.execute("PRAGMA integrity_check").fetchone()[0]
  except Exception as exc:
    integrity = f"error ({type(exc).__name__})"
  try:
    db_size_kb = os.path.getsize(database.DB_PATH) / 1024.0
    db_size_label = f"{db_size_kb / 1024:.2f} MB" if db_size_kb >= 1024 else f"{db_size_kb:.0f} KB"
  except OSError:
    db_size_label = "unknown"

  latest_backup = "None yet"
  try:
    backup_dir = Path(database.DB_PATH).resolve().parent / ".nebula_backups"
    if backup_dir.is_dir():
      backups = sorted(backup_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)
      if backups:
        latest_backup = backups[0].name
  except OSError:
    pass

  raw_latency = getattr(bot, "latency", 0.0)
  latency_ms = "N/A" if (raw_latency is None or math.isnan(raw_latency) or math.isinf(raw_latency)) else f"{round(raw_latency * 1000)}ms"
  up_sec = max(0, int(time.time() - START_TIME))
  days, rem = divmod(up_sec, 86400)
  hours, rem = divmod(rem, 3600)
  mins, secs = divmod(rem, 60)
  uptime_label = f"{days}d {hours}h {mins}m {secs}s" if days else f"{hours}h {mins}m {secs}s"

  model = (os.getenv("GEMINI_MODEL") or "").strip() or PREFERRED_GEMINI_MODEL
  gemini_key_set = bool((os.getenv("GEMINI_API_KEY") or "").strip())
  gemini_status = f"`{model}` ({'Key set' if gemini_key_set else 'No key'})"

  is_ok = str(integrity).lower() == "ok" and not bot_core.BOT_FORCE_STOPPED
  colour = _theme_colour("success") if is_ok else _theme_colour("warning")
  title = "🟢 Nebula Manager • Startup Health" if startup else ("🟢 Nebula Manager • System Health" if is_ok else "🟡 Nebula Manager • System Health")

  embed = discord.Embed(title=title, colour=colour, timestamp=discord.utils.utcnow())
  embed.add_field(name="📡 Latency", value=f"`{latency_ms}`", inline=True)
  embed.add_field(name="⏱️ Uptime", value=f"`{uptime_label}`", inline=True)
  embed.add_field(name="🌐 Servers", value=f"`{len(bot.guilds)}`", inline=True)
  embed.add_field(name="🗄️ SQLite", value=f"`{integrity}` • `{db_size_label}`", inline=True)
  embed.add_field(name="💾 Latest Backup", value=f"`{latest_backup}`", inline=True)
  embed.add_field(name="🤖 Gemini AI", value=gemini_status, inline=True)
  if guild is not None:
    try:
      open_tickets = database.db.execute("SELECT COUNT(*) FROM tickets WHERE guild_id=?", (guild.id,)).fetchone()[0]
      active_orders = database.db.execute("SELECT COUNT(*) FROM shop_orders WHERE guild_id=? AND status NOT IN ('Completed','Cancelled')", (guild.id,)).fetchone()[0]
      embed.add_field(name="🎫 Open Tickets", value=f"`{open_tickets}`", inline=True)
      embed.add_field(name="🛒 Active Orders", value=f"`{active_orders}`", inline=True)
    except Exception:
      pass
  embed.add_field(name="⚙️ Mode", value="`Force-stopped`" if bot_core.BOT_FORCE_STOPPED else "`Active`", inline=True)
  embed.set_footer(text=f"Nebula Manager • Python {os.sys.version.split()[0]} • discord.py {discord.__version__}")
  return embed

class HealthRefreshView(discord.ui.View):
  """Interactive Refresh & Close buttons for $health."""
  def __init__(self, author_id: int, guild: Optional[discord.Guild], *, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.guild = guild
    self.message = None

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.user.id != self.author_id:
      return await interaction.response.send_message("⛔ Only the person who ran `$health` can refresh it.", ephemeral=True)
    await interaction.response.edit_message(embed=_build_health_embed(self.guild), view=self)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.user.id != self.author_id:
      return await interaction.response.send_message("⛔ Only the person who ran `$health` can close it.", ephemeral=True)
    try:
      await interaction.response.defer()
      if interaction.message is not None:
        await interaction.message.delete()
    except discord.HTTPException:
      pass

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

DEFAULT_ACTIVITY_TIERS = [
  ("🌱 Active Member", 2000, _theme_colour("success")),
  ("⚡ Regular", 10000, _theme_colour("accent_indigo")),
  ("🔥 Super Active", 30000, _theme_colour("accent_vibrant")),
  ("👑 Server Legend", 100000, _theme_colour("accent_magenta")),
]

ACTIVITY_XP_COOLDOWN_SECONDS = 5

def _activity_is_enabled(guild_id: int) -> tuple[bool, int]:
  row = database.db.execute("SELECT enabled, cooldown_seconds FROM activity_config WHERE guild_id=?", (guild_id,)).fetchone()
  if not row:
    return True, ACTIVITY_XP_COOLDOWN_SECONDS
  return bool(row[0]), max(2, min(int(row[1] or ACTIVITY_XP_COOLDOWN_SECONDS), ACTIVITY_XP_COOLDOWN_SECONDS))

async def _process_activity_xp(message: discord.Message) -> None:
  """Award XP on non-command messages with anti-spam cooldown and unlock activity roles."""
  guild = message.guild
  member = message.author
  if guild is None or not isinstance(member, discord.Member):
    return
  enabled, cooldown = _activity_is_enabled(guild.id)
  if not enabled:
    return
  now = time.time()
  row = database.db.execute(
    "SELECT xp, messages, last_xp_at FROM activity_stats WHERE guild_id=? AND user_id=?",
    (guild.id, member.id),
  ).fetchone()
  if row:
    cur_xp, cur_msgs, last_at = int(row[0]), int(row[1]), float(row[2])
    if now - last_at < cooldown:
      return
  else:
    cur_xp, cur_msgs = 0, 0
  gain = random.randint(15, 25)
  new_xp = cur_xp + gain
  new_msgs = cur_msgs + 1
  database.db.execute(
    "INSERT INTO activity_stats (guild_id, user_id, xp, messages, last_xp_at) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp, messages=excluded.messages, last_xp_at=excluded.last_xp_at",
    (guild.id, member.id, new_xp, new_msgs, now),
  )
  database.db.commit()

  tier_rows = database.db.execute(
    "SELECT role_id, min_xp FROM activity_roles WHERE guild_id=? ORDER BY min_xp ASC",
    (guild.id,),
  ).fetchall()
  if not tier_rows:
    return
  existing_ids = {r.id for r in getattr(member, "roles", ())}
  bot_member = guild.me or guild.get_member(bot.user.id)
  can_manage = bool(bot_member and bot_member.guild_permissions.manage_roles)
  if not can_manage:
    return
  newly_unlocked = []
  for role_id, min_xp in tier_rows:
    if new_xp >= int(min_xp) and int(role_id) not in existing_ids:
      role_obj = guild.get_role(int(role_id))
      if role_obj is not None and role_obj < bot_member.top_role:
        newly_unlocked.append((int(min_xp), role_obj))
  if not newly_unlocked:
    return
  try:
    await member.add_roles(*(r for _, r in newly_unlocked), reason="Nebula Manager activity milestone")
    _, highest_role = max(newly_unlocked, key=lambda item: item[0])
    await message.channel.send(
      f"🎉 Congrats {member.mention}! You reached **{new_xp:,} XP** and unlocked the {highest_role.mention} activity role!",
      allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
    )
  except (discord.Forbidden, discord.HTTPException):
    pass

class ActivityLeaderboardView(discord.ui.View):
  """Paginated leaderboard for $activitytop."""
  def __init__(self, ctx, rows: list, *, per_page: int = 10, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.ctx = ctx
    self.author_id = ctx.author.id
    self.guild = ctx.guild
    self.rows = rows
    self.per_page = per_page
    self.page = 1
    self.message = None
    self._sync_buttons()

  def _build_embed(self) -> discord.Embed:
    total_pages = max(1, (len(self.rows) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(self.page, total_pages))
    start = (self.page - 1) * self.per_page
    chunk = self.rows[start:start + self.per_page]
    lines = []
    for idx, (uid, xp, msgs) in enumerate(chunk, start=start + 1):
      medal = "🥇" if idx == 1 else ("🥈" if idx == 2 else ("🥉" if idx == 3 else f"`#{idx}`"))
      member = self.guild.get_member(int(uid))
      name_str = member.mention if member else f"<@{uid}>"
      lines.append(f"{medal} {name_str} — **{int(xp):,} XP** (`{int(msgs):,}` msgs)")
    embed = discord.Embed(
      title=f"🏆 {self.guild.name} • Activity Leaderboard",
      description="\n".join(lines) if lines else "No activity recorded yet.",
      colour=_theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Page {self.page}/{total_pages} • {len(self.rows)} member(s)")
    return embed

  def _sync_buttons(self) -> None:
    total_pages = max(1, (len(self.rows) + self.per_page - 1) // self.per_page)
    self.prev_btn.disabled = self.page <= 1
    self.next_btn.disabled = self.page >= total_pages

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran `$activitytop` can use these buttons.", ephemeral=True)
      return False
    return True

  @discord.ui.button(label="◀ Back", style=discord.ButtonStyle.secondary)
  async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.page = max(1, self.page - 1)
    self._sync_buttons()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
  async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.page += 1
    self._sync_buttons()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.rows = database.db.execute(
      "SELECT user_id, xp, messages FROM activity_stats WHERE guild_id=? ORDER BY xp DESC",
      (self.guild.id,),
    ).fetchall()
    self._sync_buttons()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    try:
      await interaction.response.defer()
      if interaction.message is not None:
        await interaction.message.delete()
    except discord.HTTPException:
      pass

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

async def _send_startup_health_embed():
  if not BOT_COMMAND_LOG_CHANNEL_ID:
    return
  ch = bot.get_channel(BOT_COMMAND_LOG_CHANNEL_ID)
  if not isinstance(ch, discord.TextChannel):
    return
  try:
    await ch.send(embed=_build_health_embed(getattr(ch, "guild", None), startup=True))
  except Exception:
    pass

class AnalyticsCog(commands.Cog):
    """Audit trail, system diagnostics, heartbeat/backups, server stats, and activity XP."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(description="Check the bot's response latency.")
    async def ping(self, ctx):
      await ctx.reply(f"🏓 Pong! `{round(bot.latency * 1000)}ms`")

    @commands.hybrid_command(description='Show bot information and uptime details.')
    async def botinfo(self, ctx):
      seconds = max(0, int(time.time() - START_TIME))
      days, rem = divmod(seconds, 86400)
      hours, rem = divmod(rem, 3600)
      minutes, secs = divmod(rem, 60)
      uptime_str = f"{days}d {hours}h {minutes}m {secs}s" if days else f"{hours}h {minutes}m {secs}s"
      embed = discord.Embed(
        title="🌌 Nebula Manager",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow(),
      )
      bot_user = getattr(bot, "user", None)
      if bot_user is not None and getattr(bot_user, "display_avatar", None):
        embed.set_thumbnail(url=bot_user.display_avatar.url)
      embed.add_field(name="⌨️ Prefix", value=f"`{PREFIX}`", inline=True)
      embed.add_field(name="🌐 Servers", value=f"`{len(bot.guilds)}`", inline=True)
      embed.add_field(name="🧰 Commands", value=f"`{len(bot.commands)}`", inline=True)
      embed.add_field(name="⏱️ Uptime", value=f"`{uptime_str}`", inline=True)
      embed.add_field(name="🐍 Python", value=f"`{os.sys.version.split()[0]}`", inline=True)
      embed.add_field(name="📚 Library", value=f"`discord.py {discord.__version__}`", inline=True)
      embed.set_footer(text="Nebula Manager • Bot Information")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(description='Show information about this server.')
    async def serverinfo(self, ctx):
      g = ctx.guild
      members = getattr(g, "members", []) or []
      bots = sum(1 for m in members if getattr(m, "bot", False))
      humans = max(0, (g.member_count or len(members)) - bots) if members else None
      member_val = f"**Total:** `{g.member_count}`" + (f"\n**Humans:** `{humans}` • **Bots:** `{bots}`" if humans is not None else "")
      text_cnt = len(getattr(g, "text_channels", []) or [])
      voice_cnt = len(getattr(g, "voice_channels", []) or [])
      embed = discord.Embed(
        title=f"🌌 {g.name}",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow(),
      )
      if getattr(g, "icon", None):
        embed.set_thumbnail(url=g.icon.url)
      if getattr(g, "banner", None):
        embed.set_image(url=g.banner.url)
      embed.add_field(name="👑 Owner", value=f"<@{g.owner_id}>", inline=True)
      embed.add_field(name="🆔 Server ID", value=f"`{g.id}`", inline=True)
      embed.add_field(name="🚀 Boosts", value=f"Tier `{getattr(g, 'premium_tier', 0)}` (`{getattr(g, 'premium_subscription_count', 0)}` boosts)", inline=True)
      embed.add_field(name="👥 Members", value=member_val, inline=True)
      embed.add_field(name="💬 Channels", value=f"`{len(g.channels)}` total (`{text_cnt}` text • `{voice_cnt}` voice)", inline=True)
      embed.add_field(name="🎭 Roles", value=f"`{len(g.roles)}`", inline=True)
      if getattr(g, "created_at", None):
        embed.add_field(name="🕒 Created", value=f"<t:{int(g.created_at.timestamp())}:F> (<t:{int(g.created_at.timestamp())}:R>)", inline=False)
      embed.set_footer(text="Nebula Manager • Server Information")
      await ctx.reply(embed=embed)

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(description='Show information about a server member.')
    async def userinfo(self, ctx, member: Optional[discord.Member] = None):
      member = member or ctx.author
      embed = discord.Embed(title=f"User Info • {member}", colour=member.top_role.colour)
      embed.set_thumbnail(url=member.display_avatar.url)
      embed.add_field(name="User ID", value=f"`{member.id}`", inline=True)
      embed.add_field(name="Bot account", value="Yes" if member.bot else "No", inline=True)
      embed.add_field(name="Account created", value=f"<t:{int(member.created_at.timestamp())}:F>", inline=False)
      if member.joined_at:
        embed.add_field(name="Joined server", value=f"<t:{int(member.joined_at.timestamp())}:F>", inline=False)
      embed.add_field(name="Top role", value=member.top_role.mention, inline=True)
      embed.add_field(name="Role count", value=str(max(0, len(member.roles)-1)), inline=True)
      view = UserInfoView(member)
      sent = await ctx.reply(embed=embed, view=view)
      view.message = sent

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(description="Show a member's profile picture.")
    async def avatar(self, ctx, member: Optional[discord.Member] = None):
      member = member or ctx.author
      await ctx.reply(member.display_avatar.url)

    @discord.app_commands.describe(role='The role to add, remove, or configure.')
    @commands.hybrid_command(description='Show information about a server role.')
    async def roleinfo(self, ctx, role: discord.Role):
      colour = role.color if getattr(role.color, "value", 0) else _theme_colour("accent_primary")
      embed = discord.Embed(title=f"🎭 Role Info • {role.name}", colour=colour, timestamp=discord.utils.utcnow())
      embed.add_field(name="🆔 Role ID", value=f"`{role.id}`", inline=True)
      embed.add_field(name="👥 Members", value=f"`{len(role.members)}`", inline=True)
      embed.add_field(name="📊 Position", value=f"`{role.position}`", inline=True)
      embed.add_field(name="🎨 Color", value=f"`{role.color}`", inline=True)
      embed.add_field(name="📌 Hoisted", value="Yes" if getattr(role, "hoist", False) else "No", inline=True)
      embed.add_field(name="🔔 Mentionable", value="Yes" if getattr(role, "mentionable", False) else "No", inline=True)
      if getattr(role, "created_at", None):
        embed.add_field(name="🕒 Created", value=f"<t:{int(role.created_at.timestamp())}:F> (<t:{int(role.created_at.timestamp())}:R>)", inline=False)
      perms = getattr(role, "permissions", None)
      if perms is not None:
        key_perms = [name.replace("_", " ").title() for name, val in perms if val and name in {"administrator", "manage_guild", "manage_channels", "manage_roles", "manage_messages", "kick_members", "ban_members", "moderate_members"}]
        embed.add_field(name="🛡️ Key Permissions", value=", ".join(key_perms) if key_perms else "Standard permissions", inline=False)
      embed.set_footer(text="Nebula Manager • Role Information")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(description='Show information about this channel.')
    async def channelinfo(self, ctx):
      ch = ctx.channel
      embed = discord.Embed(
        title=f"💬 Channel Info • #{ch.name}",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow(),
      )
      embed.add_field(name="🆔 Channel ID", value=f"`{ch.id}`", inline=True)
      embed.add_field(name="📂 Type", value=f"`{ch.type}`", inline=True)
      embed.add_field(name="🗂️ Category", value=str(getattr(ch, "category", None) or "None"), inline=True)
      slowmode = getattr(ch, "slowmode_delay", 0) or 0
      embed.add_field(name="⏱️ Slowmode", value=f"`{slowmode}s`" if slowmode else "Off", inline=True)
      embed.add_field(name="🔞 NSFW", value="Yes" if getattr(ch, "nsfw", False) else "No", inline=True)
      if getattr(ch, "created_at", None):
        embed.add_field(name="🕒 Created", value=f"<t:{int(ch.created_at.timestamp())}:F>", inline=True)
      topic = (getattr(ch, "topic", None) or "").strip()
      if topic:
        embed.add_field(name="📝 Topic", value=topic[:1000], inline=False)
      embed.set_footer(text="Nebula Manager • Channel Information")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(description='Show how long the bot has been online.')
    async def uptime(self, ctx):
      seconds = max(0, int(time.time() - START_TIME))
      days, rem = divmod(seconds, 86400)
      hours, rem = divmod(rem, 3600)
      minutes, secs = divmod(rem, 60)
      uptime_str = f"{days}d {hours}h {minutes}m {secs}s" if days else f"{hours}h {minutes}m {secs}s"
      started_ts = int(START_TIME)
      embed = discord.Embed(
        title="⏱️ Bot Uptime",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow(),
      )
      embed.add_field(name="🟢 Online For", value=f"**`{uptime_str}`**", inline=True)
      embed.add_field(name="🕒 Started", value=f"<t:{started_ts}:F>\n(<t:{started_ts}:R>)", inline=True)
      embed.set_footer(text="Nebula Manager • Live Uptime")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(name="calc", aliases=["calculator"], description="Calculate a mathematical expression.")
    async def calculator(self, ctx, *, expression: str):
      try:
        result = _safe_calculate(expression.replace(",", ""))
        if isinstance(result, float):
          rendered = f"{result:.12g}"
        else:
          rendered = str(result)
        await ctx.reply(
          f"🧮 **Calculation**\n`{expression[:300]}` = **{rendered}**",
          mention_author=False
        )
      except ZeroDivisionError:
        await ctx.reply("❌ Cannot divide by zero.", mention_author=False)
      except (ValueError, SyntaxError, OverflowError, TypeError):
        await ctx.reply(
          "❌ Invalid calculation. Use numbers, parentheses, and `+ - * / // % **`.",
          mention_author=False
        )

    @commands.hybrid_command(description='Show server or bot statistics.')
    async def stats(self, ctx):
      g = ctx.guild
      await ctx.reply(f"**{g.name} stats**\nMembers: {g.member_count}\nChannels: {len(g.channels)}\nRoles: {len(g.roles)}\nBoosts: {g.premium_subscription_count or 0}")

    @commands.hybrid_command(name="cmndstats", aliases=["cmdstats", "commandstats"], description="Show command usage statistics for this server or a member.")
    @commands.guild_only()
    async def commandstats(self, ctx, member: Optional[discord.Member] = None):
      """Show the most-used commands and usage totals for the server or a selected member."""
      if member:
        rows = database.db.execute(
          "SELECT command_name, uses, last_used FROM command_usage_stats "
          "WHERE guild_id=? AND user_id=? ORDER BY uses DESC, last_used DESC LIMIT 10",
          (ctx.guild.id, member.id)
        ).fetchall()
        total = database.db.execute(
          "SELECT COALESCE(SUM(uses),0) FROM command_usage_stats WHERE guild_id=? AND user_id=?",
          (ctx.guild.id, member.id)
        ).fetchone()[0]
        title = f"📊 Command Stats • {member.display_name}"
        description = f"**Total successful commands:** {total:,}"
        if not rows:
          description += "\n\nNo command usage has been recorded for this member yet."
        else:
          description += "\n\n" + "\n".join(
            f"`{index}.` `${name}` — **{uses:,}** uses"
            for index, (name, uses, _last_used) in enumerate(rows, 1)
          )
      else:
        rows = database.db.execute(
          "SELECT command_name, SUM(uses) AS total_uses "
          "FROM command_usage_stats WHERE guild_id=? "
          "GROUP BY command_name ORDER BY total_uses DESC, command_name ASC LIMIT 10",
          (ctx.guild.id,)
        ).fetchall()
        total = database.db.execute(
          "SELECT COALESCE(SUM(uses),0) FROM command_usage_stats WHERE guild_id=?",
          (ctx.guild.id,)
        ).fetchone()[0]
        members = database.db.execute(
          "SELECT COUNT(DISTINCT user_id) FROM command_usage_stats WHERE guild_id=?",
          (ctx.guild.id,)
        ).fetchone()[0]
        title = "📊 Server Command Statistics"
        description = (
          f"**Total successful commands:** {total:,}\n"
          f"**Members who used commands:** {members:,}"
        )
        if not rows:
          description += "\n\nNo command usage has been recorded yet."
        else:
          description += "\n\n**Most-used commands**\n" + "\n".join(
            f"`{index}.` `${name}` — **{uses:,}** uses"
            for index, (name, uses) in enumerate(rows, 1)
          )

      embed = discord.Embed(
        title=title,
        description=description[:4000],
        colour=_theme_colour("accent_primary")
      )
      embed.set_footer(text="Nebula Manager • Successful command usage")
      await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(description='Show server boost information.')
    async def boosts(self, ctx):
      g = ctx.guild
      await ctx.reply(f"🚀 **Server boosts:** {g.premium_subscription_count or 0}\nBoost level: {g.premium_tier}")

    @discord.app_commands.describe(filter_text="Optional category (ticket/order/mod/security), member mention/ID, or search text.")
    @commands.hybrid_command(name="auditlog", description="View Nebula's permanent audit history.")
    @commands.guild_only()
    async def auditlog(self, ctx, *, filter_text: str = None):
      if not audit_actor_allowed(ctx):
        return await ctx.reply("⛔ You need Main Owner, administrator, View Audit Log, or authorized ticket-staff access.", mention_author=False)
      full_access = audit_full_access(ctx)
      query = "SELECT id,actor_id,target_id,category,action,details,channel_id,message_id,created_at FROM nebula_audit_events WHERE guild_id=?"
      params = [ctx.guild.id]
      if not full_access:
        query += " AND category IN ('ticket','order')"
      if filter_text:
        token = filter_text.strip()
        category = token.casefold().lstrip("#")
        if category in {"ticket", "order", "mod", "moderation", "security", "server", "command", "message"}:
          query += " AND category=?"
          params.append("moderation" if category == "mod" else category)
        else:
          member_match = re.fullmatch(r"<@!?(\d+)>", token)
          numeric_match = re.fullmatch(r"\d{15,22}", token)
          if member_match or numeric_match:
            member_id = int((member_match or numeric_match).group(1) if member_match else token)
            query += " AND (actor_id=? OR target_id=?)"
            params.extend([member_id, member_id])
          else:
            query += " AND (action LIKE ? OR details LIKE ? OR category LIKE ?)"
            params.extend([f"%{token}%", f"%{token}%", f"%{token}%"])
      query += " ORDER BY created_at DESC LIMIT 100"
      rows = database.db.execute(query, params).fetchall()
      view = AuditLogPagerView(ctx, rows, full_access=full_access)
      sent = await ctx.reply(embed=view._build_embed(), view=view, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @commands.hybrid_command(name="auditsearch", description="Search permanent audit history.")
    @commands.guild_only()
    async def auditsearch(self, ctx, *, query: str):
      if not audit_actor_allowed(ctx):
        return await ctx.reply("⛔ You don't have permission to search audit history.", mention_author=False)
      query = query.strip()[:100]
      if not query:
        return await ctx.reply("Usage: `$auditsearch <word, action, user ID, or detail>`")
      full_access = audit_full_access(ctx)
      rows = database.db.execute(
        "SELECT id,actor_id,target_id,category,action,details,channel_id,message_id,created_at "
        "FROM nebula_audit_events WHERE guild_id=? "
        + ("" if full_access else "AND category IN ('ticket','order') ")
        + "AND (action LIKE ? OR details LIKE ? OR category LIKE ? OR CAST(actor_id AS TEXT)=? OR CAST(target_id AS TEXT)=?) "
        "ORDER BY created_at DESC LIMIT 100",
        (ctx.guild.id, f"%{query}%", f"%{query}%", f"%{query}%", query, query)
      ).fetchall()
      view = AuditLogPagerView(ctx, rows, title="🔎 AUDIT SEARCH", footer_text="Search results • Permanent records", full_access=full_access)
      sent = await ctx.reply(embed=view._build_embed(), view=view, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @commands.hybrid_command(name="auditclear", description="Main Owner: permanently clear audit history after confirmation.")
    @commands.guild_only()
    async def auditclear(self, ctx, confirmation: str = None):
      await ensure_main_owner(ctx)
      if (confirmation or "").casefold() != "confirm":
        count = database.db.execute("SELECT COUNT(*) FROM nebula_audit_events WHERE guild_id=?", (ctx.guild.id,)).fetchone()[0]
        return await ctx.reply(
          f"⚠️ This will permanently delete **{count}** stored audit record(s). "
          "To confirm, run `$auditclear confirm`. This action cannot be undone.",
          mention_author=False
        )
      cur = database.db.execute("DELETE FROM nebula_audit_events WHERE guild_id=?", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"🧹 Cleared **{cur.rowcount}** audit record(s).", mention_author=False)

    @commands.Cog.listener("on_command_completion")
    async def persist_command_audit(self, ctx):
      if not ctx.guild or not ctx.command:
        return
      if getattr(ctx, "_nebula_denied", False) or _is_anonymous_log_command(ctx.command):
        return
      name = ctx.command.qualified_name
      lower = name.casefold()
      if lower.startswith(("ticket", "hold", "alert", "close", "reopen")):
        category = "ticket"
      elif "order" in lower or lower in {"buy", "sell", "restock"}:
        category = "order"
      elif lower in {"ban", "kick", "softban", "unban", "tempban", "mute", "unmute", "purge", "purgeuser", "role", "nick", "fill"}:
        category = "moderation"
      else:
        category = "command"
      message = getattr(ctx, "message", None)
      # Do not store raw command arguments: they may contain private customer data,
      # payment details, or other information unrelated to the audit trail.
      source = "slash command" if ctx.interaction is not None else "prefix command"
      write_nebula_audit(
        ctx.guild.id, ctx.author.id, category, f"Command: ${name}",
        details=f"{source} used in #{getattr(ctx.channel, 'name', 'unknown')}",
        channel_id=getattr(ctx.channel, "id", None),
        message_id=(getattr(message, "id", None) if ctx.interaction is None else None)
      )

    @commands.Cog.listener("on_interaction")
    async def audit_component_interaction(self, interaction):
      if not interaction.guild or interaction.type != discord.InteractionType.component:
        return
      data = interaction.data or {}
      custom_id = str(data.get("custom_id") or "unknown")
      lowered = custom_id.casefold()
      if "order" in lowered:
        category = "order"
      elif "ticket" in lowered or "hold" in lowered or "alert" in lowered:
        category = "ticket"
      else:
        category = "command"
      write_nebula_audit(
        interaction.guild.id, interaction.user.id, category,
        f"Component used: {custom_id[:90]}",
        details=f"Interactive component used in #{getattr(interaction.channel, 'name', 'unknown')}",
        channel_id=getattr(interaction.channel, "id", None),
        message_id=getattr(interaction.message, "id", None)
      )

    @commands.Cog.listener("on_message_delete")
    async def audit_deleted_message(self, message):
      if not message.guild or message.author.bot:
        return
      write_nebula_audit(
        message.guild.id, None, "message", "Message deleted",
        details=f"Message authored by {message.author} ({message.author.id}) was deleted in #{message.channel.name}.",
        target_id=message.author.id,
        channel_id=message.channel.id, message_id=message.id
      )

    @commands.Cog.listener("on_message_edit")
    async def audit_edited_message(self, before, after):
      if not before.guild or before.author.bot or before.content == after.content:
        return
      write_nebula_audit(
        before.guild.id, before.author.id, "message", "Message edited",
        details=f"Message by {before.author} ({before.author.id}) was edited.",
        target_id=before.author.id,
        channel_id=before.channel.id, message_id=before.id
      )

    @commands.Cog.listener("on_member_update")
    async def audit_member_update(self, before, after):
      if not before.guild:
        return
      changes = []
      if before.nick != after.nick:
        changes.append(f"Nickname: {before.nick or 'None'} → {after.nick or 'None'}")
      before_roles = {role.id for role in before.roles}
      after_roles = {role.id for role in after.roles}
      added = [role.name for role in after.roles if role.id not in before_roles]
      removed = [role.name for role in before.roles if role.id not in after_roles]
      if added:
        changes.append("Roles added: " + ", ".join(added[:15]))
      if removed:
        changes.append("Roles removed: " + ", ".join(removed[:15]))
      if changes:
        write_nebula_audit(
          before.guild.id, None, "security", "Member updated",
          details=f"Target {after} ({after.id}) • " + " | ".join(changes),
          target_id=after.id
        )

    @commands.Cog.listener("on_guild_channel_create")
    async def audit_channel_create(self, channel):
      if channel.guild:
        write_nebula_audit(channel.guild.id, None, "security", "Channel created",
                           details=f"#{channel.name} ({channel.id})")

    @commands.Cog.listener("on_guild_channel_delete")
    async def audit_channel_delete(self, channel):
      from cogs.moderation import _snipe_cache
      from cogs.tickets import pending_ticket_closures
      _snipe_cache.pop(channel.id, None)
      task = pending_ticket_closures.pop(channel.id, None)
      if task and not task.done():
        task.cancel()
      for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
        database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (channel.id,))
      database.db.commit()
      if channel.guild:
        write_nebula_audit(channel.guild.id, None, "security", "Channel deleted",
                           details=f"#{channel.name} ({channel.id})")

    @commands.Cog.listener("on_guild_role_create")
    async def audit_role_create(self, role):
      write_nebula_audit(role.guild.id, None, "security", "Role created",
                         details=f"{role.name} ({role.id})")

    @commands.Cog.listener("on_guild_role_delete")
    async def audit_role_delete(self, role):
      write_nebula_audit(role.guild.id, None, "security", "Role deleted",
                         details=f"{role.name} ({role.id})")

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(name="modstats", description="Show a moderator's successful moderation command statistics.")
    @commands.guild_only()
    async def mod_stats(self, ctx, member: Optional[discord.Member] = None):
      await ensure_mod(ctx, "manage_guild")
      member = member or ctx.author
      rows = database.db.execute(
        "SELECT command_name,uses,last_used FROM moderator_action_stats "
        "WHERE guild_id=? AND user_id=? ORDER BY uses DESC, command_name ASC",
        (ctx.guild.id, member.id)
      ).fetchall()
      total = sum(row[1] for row in rows)
      if not rows:
        return await ctx.reply(f"ℹ️ No tracked moderation actions found for {member.mention}.")
      details = "\n".join(
        f"**${name}** — {uses} use(s) • last <t:{int(last_used)}:R>"
        for name, uses, last_used in rows[:15]
      )
      embed = discord.Embed(
        title=f"🛡️ Moderator Statistics • {member.display_name}",
        description=details[:3500],
        colour=_theme_colour("accent_primary")
      )
      embed.add_field(name="Total tracked actions", value=f"**{total}**", inline=False)
      embed.set_thumbnail(url=member.display_avatar.url)
      embed.set_footer(text="Counts successful uses of tracked moderation commands since this feature was added")
      await ctx.reply(embed=embed)

    @commands.Cog.listener("on_command_completion")
    async def track_prefix_command_usage(self, ctx):
      if getattr(ctx, "_nebula_denied", False) or getattr(ctx, "interaction", None) is not None:
        return
      if _is_anonymous_log_command(ctx.command):
        return
      if ctx.guild and ctx.command:
        record_command_usage(ctx.guild.id, ctx.author.id, ctx.command.qualified_name)

    @commands.Cog.listener("on_app_command_completion")
    async def track_slash_command_usage(self, interaction, command):
      if _is_anonymous_log_command(command):
        return
      if interaction.guild and interaction.user and command:
        record_command_usage(interaction.guild.id, interaction.user.id, command.qualified_name)

    @commands.Cog.listener("on_command_completion")
    async def log_every_command_success(self, ctx):
      if getattr(ctx, "_nebula_denied", False) or _is_anonymous_log_command(ctx.command):
        return
      await send_bot_command_log(
        ctx.guild, user=ctx.author, command_name=ctx.command.qualified_name,
        channel=ctx.channel, status="SUCCESS",
        source="slash" if ctx.interaction is not None else "prefix",
        jump_url=(ctx.message.jump_url if ctx.interaction is None and getattr(ctx, "message", None) is not None else None)
      )

    @commands.Cog.listener("on_command_completion")
    async def write_moderation_log(self, ctx):
      tracked_actions = {
        "ban", "kick", "softban", "unban", "tempban", "mute", "unmute",
        "purge", "purgeuser", "nuke"
      }
      if not ctx.guild or ctx.command.name not in tracked_actions:
        return
      command_name = ctx.command.name
      database.db.execute(
        "INSERT INTO moderator_action_stats (guild_id,user_id,command_name,uses,last_used) "
        "VALUES (?,?,?,?,?) ON CONFLICT(guild_id,user_id,command_name) "
        "DO UPDATE SET uses=uses+1,last_used=excluded.last_used",
        (ctx.guild.id, ctx.author.id, command_name, 1, time.time())
      )
      database.db.commit()

    @commands.command(name="health", help="Show live bot, SQLite, backup, and Gemini AI health diagnostics.")
    async def health_command(self, ctx):
      if ctx.guild is not None:
        await ensure_mod(ctx, "manage_guild")
      embed = _build_health_embed(ctx.guild)
      view = HealthRefreshView(ctx.author.id, ctx.guild)
      sent = await ctx.reply(embed=embed, view=view, mention_author=False)
      view.message = sent

    @commands.command(name="activitysetup", help="Create default activity milestone roles and enable auto-assignment.")
    @commands.guild_only()
    async def activity_setup(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      bot_member = ctx.guild.me or ctx.guild.get_member(bot.user.id)
      if not bot_member or not bot_member.guild_permissions.manage_roles:
        return await ctx.reply("⛔ I need **Manage Roles** permission to create and assign activity roles.")
      created, reused = [], []
      for role_name, min_xp, colour in DEFAULT_ACTIVITY_TIERS:
        existing = discord.utils.get(ctx.guild.roles, name=role_name)
        if existing is None:
          existing = await ctx.guild.create_role(
            name=role_name, colour=colour, hoist=False, mentionable=False,
            reason="Nebula Manager activity role setup",
          )
          created.append(f"{existing.mention} (`{min_xp:,} XP`)")
        else:
          reused.append(f"{existing.mention} (`{min_xp:,} XP`)")
        database.db.execute(
          "INSERT INTO activity_roles (guild_id, role_id, min_xp, role_name) VALUES (?, ?, ?, ?) "
          "ON CONFLICT(guild_id, role_id) DO UPDATE SET min_xp=excluded.min_xp, role_name=excluded.role_name",
          (ctx.guild.id, existing.id, min_xp, existing.name),
        )
      database.db.execute(
        "INSERT INTO activity_config (guild_id, enabled, cooldown_seconds) VALUES (?, 1, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET enabled=1, cooldown_seconds=?",
        (ctx.guild.id, ACTIVITY_XP_COOLDOWN_SECONDS, ACTIVITY_XP_COOLDOWN_SECONDS),
      )
      database.db.commit()
      embed = discord.Embed(
        title="✅ Activity Roles Configured",
        description=(
          f"Activity XP tracking is **enabled** (`{ACTIVITY_XP_COOLDOWN_SECONDS}s` anti-spam cooldown, **keeps all unlocked roles**, posts short congrats message).\n\n"
          + (f"**Created:** {', '.join(created)}\n" if created else "")
          + (f"**Linked existing:** {', '.join(reused)}\n" if reused else "")
        ),
        colour=_theme_colour("success"),
      )
      embed.set_footer(text="Customize anytime with $activityrole <xp> <@role>")
      await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="activityrole", help="Set or update an activity role threshold. Usage: `$activityrole <xp> <@role>`.")
    @commands.guild_only()
    async def activity_role(self, ctx, min_xp: int, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      if min_xp < 1:
        return await ctx.reply("XP threshold must be at least `1`.")
      database.db.execute(
        "INSERT INTO activity_roles (guild_id, role_id, min_xp, role_name) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(guild_id, role_id) DO UPDATE SET min_xp=excluded.min_xp, role_name=excluded.role_name",
        (ctx.guild.id, role.id, min_xp, role.name),
      )
      database.db.commit()
      await ctx.reply(
        f"✅ Set {role.mention} to unlock at **{min_xp:,} XP**.",
        allowed_mentions=discord.AllowedMentions.none(),
      )

    @commands.command(name="activity", aliases=["rank"], help="Check your or another member's activity XP and next role.")
    @commands.guild_only()
    async def activity_rank(self, ctx, member: Optional[discord.Member] = None):
      target = member or ctx.author
      row = database.db.execute(
        "SELECT xp, messages FROM activity_stats WHERE guild_id=? AND user_id=?",
        (ctx.guild.id, target.id),
      ).fetchone()
      xp, msgs = (int(row[0]), int(row[1])) if row else (0, 0)
      rank_row = database.db.execute(
        "SELECT COUNT(*) + 1 FROM activity_stats WHERE guild_id=? AND xp > ?",
        (ctx.guild.id, xp),
      ).fetchone()
      rank_pos = int(rank_row[0]) if rank_row else 1
      tiers = database.db.execute(
        "SELECT role_id, min_xp, role_name FROM activity_roles WHERE guild_id=? ORDER BY min_xp ASC",
        (ctx.guild.id,),
      ).fetchall()
      unlocked = [f"<@&{rid}>" for rid, mxp, _ in tiers if xp >= int(mxp)]
      next_tier = next(((rid, int(mxp), rname) for rid, mxp, rname in tiers if xp < int(mxp)), None)
      embed = discord.Embed(
        title=f"📊 Activity • {target.display_name}",
        colour=target.top_role.colour if target.top_role.colour.value else _theme_colour("accent_primary"),
      )
      embed.set_thumbnail(url=target.display_avatar.url)
      embed.add_field(name="🏆 Rank", value=f"`#{rank_pos}`", inline=True)
      embed.add_field(name="✨ Total XP", value=f"`{xp:,}`", inline=True)
      embed.add_field(name="💬 Messages", value=f"`{msgs:,}`", inline=True)
      embed.add_field(name="🎖️ Unlocked Roles", value=", ".join(unlocked) if unlocked else "None yet", inline=False)
      if next_tier:
        rid, req_xp, _ = next_tier
        pct = min(100, int((xp / max(1, req_xp)) * 100))
        filled = int(pct / 10)
        bar = "█" * filled + "░" * (10 - filled)
        embed.add_field(
          name="🎯 Next Milestone",
          value=f"<@&{rid}> at **{req_xp:,} XP**\n`[{bar}]` `{pct}%` (`{max(0, req_xp - xp):,} XP` left)",
          inline=False,
        )
      await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="activitytop", aliases=["actlb"], help="View the server activity XP leaderboard.")
    @commands.guild_only()
    async def activity_top(self, ctx):
      rows = database.db.execute(
        "SELECT user_id, xp, messages FROM activity_stats WHERE guild_id=? ORDER BY xp DESC LIMIT 100",
        (ctx.guild.id,),
      ).fetchall()
      view = ActivityLeaderboardView(ctx, rows)
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @commands.command(name="activityon", help="Enable server activity XP & auto-roles.")
    @commands.guild_only()
    async def activity_on(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute(
        "INSERT INTO activity_config (guild_id, enabled, cooldown_seconds) VALUES (?, 1, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET enabled=1",
        (ctx.guild.id, ACTIVITY_XP_COOLDOWN_SECONDS),
      )
      database.db.commit()
      await ctx.reply("✅ Activity XP tracking & auto-roles are now **enabled**.")

    @commands.command(name="activityoff", help="Disable server activity XP & auto-roles.")
    @commands.guild_only()
    async def activity_off(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute(
        "INSERT INTO activity_config (guild_id, enabled, cooldown_seconds) VALUES (?, 0, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET enabled=0",
        (ctx.guild.id, ACTIVITY_XP_COOLDOWN_SECONDS),
      )
      database.db.commit()
      await ctx.reply("⏸️ Activity XP tracking & auto-roles are now **disabled**.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AnalyticsCog(bot))
