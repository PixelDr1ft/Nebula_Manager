"""Nebula Manager core bot, NebulaBot lifecycle, permissions, Help UI, and event orchestrator."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import discord
from discord.ext import commands

import database
from theme import NEBULA_THEME, THEME_PANEL_DEFAULT_HEX, _hex_to_rgb, _theme_colour, _theme_rgb

try:
    import PIL
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    print(f"[WELCOME] Pillow installed successfully (version {PIL.__version__}).", flush=True)
    print("[WELCOME] Image generation ready.", flush=True)
except ImportError as pillow_error:
    PIL = None
    Image = ImageDraw = ImageFont = ImageFilter = None
    print(f"[WELCOME] Pillow is NOT installed: {pillow_error}", flush=True)
print("DISCORD CHECK:", discord.__version__, discord.__file__, flush=True)

PREFERRED_GEMINI_MODEL = "gemini-3.5-flash-lite"

# Keep database aliases synchronized for Cogs and backward-compatible imports.
database.ensure_database_ready()
DB_PATH = database.DB_PATH
db = database.db

_COMPAT_NAMESPACES: list[tuple[dict[str, Any], dict[str, Any]]] = []


def register_compat_namespace(ns: dict[str, Any], initial_snapshot: dict[str, Any]) -> None:
    """Register an entrypoint module namespace for test monkeypatch resolution."""
    for idx, (existing_ns, _) in enumerate(_COMPAT_NAMESPACES):
        if existing_ns is ns:
            _COMPAT_NAMESPACES[idx] = (ns, initial_snapshot)
            return
    _COMPAT_NAMESPACES.append((ns, initial_snapshot))


def resolve_runtime_hook(name: str, default: Callable[..., Any]) -> Callable[..., Any]:
    """Resolve monkeypatched test hooks on compatibility facade modules if overridden."""
    for ns, initial in reversed(_COMPAT_NAMESPACES):
        if name in ns and ns[name] is not initial.get(name):
            return ns[name]
    return default


class NebulaBot(commands.Bot):
    """Modular Discord Bot loading all 7 Cogs and registering persistent views in setup_hook."""

    COG_EXTENSIONS = (
        "cogs.moderation",
        "cogs.tickets",
        "cogs.shop_orders",
        "cogs.ai_assistant",
        "cogs.ltc_wallet",
        "cogs.games",
        "cogs.analytics",
    )

    async def load_all_cogs(self) -> None:
        for ext in self.COG_EXTENSIONS:
            if ext not in self.extensions:
                await self.load_extension(ext)

    def register_persistent_views(self, include_db_views: bool = False) -> None:
        """Register stateless persistent discord.ui.View instances before Gateway connect."""
        if getattr(self, "_stateless_views_registered", False):
            return
        from cogs.shop_orders import NebulaPublicOrderPanel, OrderStaffActionView
        from cogs.tickets import ExchangeDirectionView, TicketControlView, TicketPanelView

        self.add_view(NebulaPublicOrderPanel())
        self.add_view(OrderStaffActionView())
        self.add_view(TicketPanelView(["buy", "sell", "middleman", "support", "exchange"]))
        self.add_view(ExchangeDirectionView())
        self.add_view(TicketControlView())
        self._stateless_views_registered = True

    async def register_db_persistent_views(self) -> None:
        """Register message-specific DB-backed persistent views after Gateway ready."""
        from cogs.games import GiveawayView
        from cogs.shop_orders import (
            OrderFollowupPingStaffView,
            OrderFollowupView,
            OrderStaffActionView,
            OrderTransferDecisionView,
        )
        from cogs.tickets import TicketInactivityView

        pending_transfers = database.db.execute(
            "SELECT id,claimed_by,pending_transfer_to FROM shop_orders "
            "WHERE pending_transfer_to IS NOT NULL AND status NOT IN ('Completed','Cancelled')"
        ).fetchall()
        for order_id, old_owner, target_id in pending_transfers:
            self.add_view(OrderTransferDecisionView(order_id, old_owner, target_id))

        active_orders = database.db.execute(
            "SELECT claimed_by,status,channel_id,message_id FROM shop_orders "
            "WHERE status NOT IN ('Completed','Cancelled') AND message_id IS NOT NULL"
        ).fetchall()
        for claimed_by, status, channel_id, message_id in active_orders:
            if claimed_by:
                try:
                    order_channel = self.get_channel(channel_id)
                    if order_channel:
                        await order_channel.fetch_message(message_id)
                        self.add_view(OrderStaffActionView(claimed_by, status), message_id=message_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        followup_orders = database.db.execute(
            "SELECT id,followup_state FROM shop_orders WHERE followup_state IN ('offered','created')"
        ).fetchall()
        for followup_order_id, followup_state in followup_orders:
            if followup_state == "offered":
                self.add_view(OrderFollowupView(followup_order_id))
            elif followup_state == "created":
                self.add_view(OrderFollowupPingStaffView(followup_order_id))

        for (inactive_channel_id,) in database.db.execute(
            "SELECT channel_id FROM ticket_activity WHERE alerted=1"
        ).fetchall():
            self.add_view(TicketInactivityView(inactive_channel_id))

        active_giveaways = database.db.execute(
            "SELECT id,message_id FROM giveaways WHERE ended=0"
        ).fetchall()
        for giveaway_id, message_id in active_giveaways:
            if message_id:
                self.add_view(GiveawayView(giveaway_id), message_id=message_id)

    async def setup_hook(self) -> None:
        self._setup_hook_ran = True
        await self.load_all_cogs()
        self.register_persistent_views(include_db_views=False)

PREFIX = "$"

START_TIME = time.time()

BOT_COMMAND_LOG_CHANNEL_ID = 1578838013050359929

DEFAULT_WELCOME_ROLE_ID = 1523349331271356450

intents = discord.Intents.default()

def dynamic_prefix(client, message):
  if message.guild is not None:
    row = database.db.execute("SELECT prefix FROM guild_settings WHERE guild_id=?", (message.guild.id,)).fetchone()
    if row and row[0]:
      return row[0]
  return PREFIX

intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True

bot = NebulaBot(command_prefix=dynamic_prefix, intents=intents, help_command=None)

async def send_action_log(guild, channel_column, title, actor, target, details, colour):
  """Send one detailed moderation or role action record to its configured log channel."""
  if guild is None:
    return
  allowed_columns = {"moderation_channel_id", "role_channel_id"}
  if channel_column not in allowed_columns:
    return
  row = database.db.execute(
    f"SELECT {channel_column} FROM action_log_channels WHERE guild_id=?",
    (guild.id,)
  ).fetchone()
  channel_id = row[0] if row and row[0] else None

  # Also honor $setlogchannel's bot_log_channels configuration.
  log_kind = "moderation" if channel_column == "moderation_channel_id" else "roles"
  configured = database.db.execute(
    "SELECT channel_id FROM bot_log_channels WHERE guild_id=? AND kind=?",
    (guild.id, log_kind)
  ).fetchone()
  if not channel_id and configured and configured[0]:
    channel_id = configured[0]

  # Support the older $modlog destination for moderation actions.
  if not channel_id and channel_column == "moderation_channel_id":
    legacy = database.db.execute("SELECT modlog_channel_id FROM guild_settings WHERE guild_id=?", (guild.id,)).fetchone()
    channel_id = legacy[0] if legacy and legacy[0] else None
  if not channel_id:
    return
  channel = guild.get_channel(channel_id)
  if channel is None:
    try:
      channel = await bot.fetch_channel(channel_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      return
  if not isinstance(channel, discord.TextChannel):
    return
  embed = discord.Embed(title=title, description=details[:3500], colour=colour, timestamp=discord.utils.utcnow())
  embed.add_field(name="Moderator", value=f"{actor.mention} (`{actor.id}`)", inline=True)
  embed.add_field(name="Target", value=f"{target.mention} (`{target.id}`)" if hasattr(target, "mention") else str(target), inline=True)
  embed.add_field(name="Server", value=f"{guild.name} (`{guild.id}`)", inline=False)
  embed.set_footer(text=f"Nebula Manager • Moderation Audit • {guild.name}")
  try:
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
  except discord.HTTPException:
    pass

class HigherRankModerationAttempt(commands.CommandError):
  pass

class HigherRankRoleAttempt(commands.CommandError):
  pass

MAIN_OWNER_ROLE_ID = 1541478859839381594

STAFF_MUTE_TEMP_STRIP_ROLE_IDS = (
  1552656403196289094,
  1523349331288129668,
  1547184879073108001,
  1547279561413103659,
  1523349331288129667,
)

def is_main_owner(member: discord.Member) -> bool:
  return (
    member.id == member.guild.owner_id
    or any(role.id == MAIN_OWNER_ROLE_ID for role in getattr(member, "roles", ()))
  )

def is_manager(member: discord.Member) -> bool:
  # Main Owner role bypasses all bot-side permission checks, alongside the
  # actual server owner and Discord administrators.
  return is_main_owner(member) or member.guild_permissions.administrator

async def ensure_main_owner(ctx: commands.Context):
  if ctx.guild is None or not is_main_owner(ctx.author):
    raise commands.CheckFailure("Only the Nebula Main Owner can manage bot command permissions.")

def is_ticket_performance_staff(member: discord.Member) -> bool:
  if is_manager(member) or member.guild_permissions.manage_channels:
    return True
  _, _, view_role_id, claim_role_id, _, _ = database.ticket_settings(member.guild.id)
  allowed_roles = {rid for rid in (view_role_id, claim_role_id) if rid}
  return any(role.id in allowed_roles for role in member.roles)

def require_ticket_performance_access(ctx: commands.Context):
  if ctx.guild is None or not is_ticket_performance_staff(ctx.author):
    raise commands.CheckFailure("Only the Main Owner and authorized ticket staff can view staff performance.")

def bot_can_manage_roles() -> bool:
  return True

def _has_custom_command_role(ctx: commands.Context, command_name: Optional[str] = None) -> bool:
  if ctx.guild is None:
    return False
  target_name = command_name or (ctx.command.name if ctx.command is not None else None)
  if not target_name:
    return False
  allowed_role_ids = database.configured_roles(ctx.guild.id, target_name)
  if not allowed_role_ids:
    return False
  return any(role.id in allowed_role_ids for role in getattr(ctx.author, "roles", ()))

def _is_ticket_staff_member(guild_id: int, member: object) -> bool:
  if not isinstance(member, discord.Member):
    return False
  if is_manager(member) or member.guild_permissions.manage_channels or member.guild_permissions.administrator:
    return True
  return is_ticket_performance_staff(member)

async def ensure_mod(ctx: commands.Context, permission: str = "manage_guild", allow_custom_role: bool = True):
  if is_manager(ctx.author):
    return
  if allow_custom_role and _has_custom_command_role(ctx):
    return
  if not getattr(ctx.author.guild_permissions, permission, False):
    raise commands.MissingPermissions([permission])

@bot.check
async def custom_command_access(ctx: commands.Context):
  if ctx.guild is None:
    return False
  if is_manager(ctx.author):
    return True

  if ctx.command is not None:
    locked = database.db.execute(
      "SELECT 1 FROM locked_commands WHERE guild_id=? AND command_name=?",
      (ctx.guild.id, ctx.command.qualified_name.casefold())
    ).fetchone()
    if locked:
      raise commands.CheckFailure(
        f"`{PREFIX}{ctx.command.qualified_name}` is currently locked by a server manager."
      )

    allowed_role_ids = database.configured_roles(ctx.guild.id, ctx.command.name)
    if allowed_role_ids:
      return any(role.id in allowed_role_ids for role in ctx.author.roles)

  # When no custom role rule exists, each command's normal Discord
  # permission decorator (if any) remains in force.
  return True

async def ensure_ai_action_access(ctx: commands.Context, command_name: str, permission: str):
  effective_name = {"timeout": "mute", "untimeout": "unmute"}.get(command_name, command_name)
  if ctx.guild is not None and not is_manager(ctx.author):
    locked = database.db.execute(
      "SELECT 1 FROM locked_commands WHERE guild_id=? AND command_name=?",
      (ctx.guild.id, effective_name.casefold())
    ).fetchone()
    if locked:
      raise commands.CheckFailure(
        f"`{PREFIX}{effective_name}` is currently locked by a server manager."
      )
    allowed_role_ids = database.configured_roles(ctx.guild.id, effective_name)
    if allowed_role_ids:
      if not any(role.id in allowed_role_ids for role in ctx.author.roles):
        raise commands.MissingPermissions([f"custom role access for {effective_name}"])
      return
  await ensure_mod(ctx, permission, allow_custom_role=False)

async def hierarchy_check(
  ctx: commands.Context,
  target: discord.Member,
  stupid_response: bool = True,
  role_response: bool = False,
):
  if target.id == ctx.guild.owner_id:
    raise commands.BadArgument("You cannot modify the server owner.")
  if target.id == ctx.author.id and not is_manager(ctx.author):
    raise commands.BadArgument("You cannot use this command on yourself.")
  if is_main_owner(target) and ctx.author.id != ctx.guild.owner_id and target.id != ctx.author.id:
    if role_response:
      raise HigherRankRoleAttempt()
    if stupid_response:
      raise HigherRankModerationAttempt()
    raise commands.BadArgument("You cannot modify a Nebula Main Owner.")
  if ctx.author.id != ctx.guild.owner_id and not is_main_owner(ctx.author) and target.top_role >= ctx.author.top_role:
    if role_response:
      raise HigherRankRoleAttempt()
    if stupid_response:
      raise HigherRankModerationAttempt()
    raise commands.BadArgument("Your highest role must be above the target's highest role.")
  if target.top_role >= ctx.guild.me.top_role:
    raise commands.BadArgument("My highest role must be above the target's highest role.")

def parse_duration(value: str) -> timedelta:
  match = re.fullmatch(r"(\d+)([smhd])", value.lower())
  if not match:
    raise commands.BadArgument("Use a duration such as 30s, 10m, 2h, or 1d.")
  amount = int(match.group(1))
  unit = match.group(2)
  return timedelta(seconds=amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])

def command_default_permission(command: commands.Command) -> str:
  mapping = {
    "ban": "ban_members", "unban": "ban_members", "tempban": "ban_members",
    "kick": "kick_members", "softban": "ban_members",
    "mute": "moderate_members", "unmute": "moderate_members", "muted": "moderate_members",
    "purge": "manage_messages", "purgeuser": "manage_messages", "say": "manage_messages", "sayai": "manage_messages",
    "embed": "manage_messages", "embedai": "manage_messages", "an": "mention_everyone", "anai": "mention_everyone",
    "announceai": "mention_everyone", "suggestai": "use_application_commands",
    "sticky": "manage_messages", "unsticky": "manage_messages",
    "slowmode": "manage_channels", "slowmodeoff": "manage_channels",
    "lock": "manage_channels", "unlock": "manage_channels", "nuke": "manage_channels",
    "hide": "manage_channels", "unhide": "manage_channels",
    "lockdown": "manage_guild", "unlockdown": "manage_guild",
    "role": "manage_roles", "removerole": "manage_roles", "promo": "manage_roles", "demo": "manage_roles",
    "fill": "manage_roles", "rr": "manage_roles", "nick": "manage_nicknames",
    "resetnick": "manage_nicknames",
    "deafen": "deafen_members", "undeafen": "deafen_members",
    "mvac": "moderate_members", "munvac": "moderate_members",
    "steal": "manage_emojis_and_stickers",
    "history": "view_audit_log", "bans": "ban_members", "auditlog": "view_audit_log", "auditsearch": "view_audit_log",
    "perm": "manage_guild", "unperm": "manage_guild",
    "permlist": "manage_guild", "permcheck": "manage_guild",
    "permclear": "manage_guild", "permreset": "manage_guild",
    "permall": "manage_guild", "permsfor": "manage_guild",
    "roleperms": "manage_guild", "rolecommands": "manage_guild",
    "roleaccess": "manage_guild", "commandroles": "manage_guild",
    "rolecompare": "manage_guild", "commandlock": "manage_guild", "commandunlock": "manage_guild",
    "blacklist": "manage_guild", "unblacklist": "manage_guild", "ultraimmune": "manage_guild",
    "filter": "manage_guild", "autoreset": "manage_channels", "autorole": "manage_guild",
    "autoreact": "manage_guild", "autoresponder": "manage_guild", "welcome": "manage_guild",
    "modchannel": "manage_guild", "rolechannel": "manage_guild", "sync": "manage_guild",
    "paymentadd": "manage_guild", "paymenthistory": "manage_channels", "restock": "manage_guild", "restockai": "manage_messages",
    "orderpanel": "manage_guild", "orderdone": "manage_channels", "ordercancel": "manage_channels",
    "orderinfo": "manage_channels", "orders": "manage_channels", "orderstatus": "manage_channels",
    "shophealthai": "manage_guild", "auditai": "view_audit_log", "pollai": "use_application_commands",
    "ticketpanel": "manage_guild", "exchangepanel": "manage_guild", "ticketsetup": "manage_guild",
    "ticketlimit": "manage_guild", "ticketlimitoff": "manage_guild", "ticketlog": "manage_guild",
    "ticketviewrole": "manage_guild", "ticketclaimrole": "manage_guild", "ticketcategory": "manage_guild",
    "ticketlock": "manage_channels", "ticketrename": "manage_channels",
    "add": "manage_channels", "remove": "manage_channels", "transfer": "manage_channels",
    "close": "manage_channels", "cancelclose": "manage_channels", "transcript": "manage_channels", "ticketai": "manage_channels", "summaryai": "manage_channels", "claim": "manage_channels",
    "unclaim": "manage_channels", "alert": "manage_channels", "alertlog": "manage_channels",
    "alertstats": "manage_channels", "hold": "manage_channels",
    "aion": "administrator", "aioff": "administrator", "aistatus": "manage_guild", "tttmode": "administrator",
    "forcestop": "administrator", "forceon": "administrator", "auditclear": "administrator",
    "spam": "administrator",
  }
  return mapping.get(command.name, "use_application_commands")

async def can_role_use_command(guild: discord.Guild, role: discord.Role, command: commands.Command):
  custom = database.configured_roles(guild.id, command.name)
  if custom:
    return role.id in custom
  if command.name in {"help", "ping", "botinfo", "serverinfo", "userinfo",
            "avatar", "roleinfo", "channelinfo", "uptime"}:
    return True
  perm = command_default_permission(command)
  return getattr(role.permissions, perm, False) or role.permissions.administrator

def get_role(guild: discord.Guild, role_id: int) -> Optional[discord.Role]:
  return guild.get_role(role_id)

VAC_MEMBER_ROLE_ID = 1523349331271356450

ANONYMOUS_LOG_COMMANDS = {"say", "embed", "sayai", "embedai"}

def _is_anonymous_log_command(command) -> bool:
  if command is None:
    return False
  name = (getattr(command, "qualified_name", None) or getattr(command, "name", "") or "").casefold().strip()
  return name in ANONYMOUS_LOG_COMMANDS

async def _send_say_style_message(ctx, *, content: Optional[str] = None, embed: Optional[discord.Embed] = None) -> None:
  """Send an anonymous bot message for say/embed and their AI variants."""
  if ctx.interaction is not None:
    if ctx.interaction.response.is_done():
      await ctx.interaction.followup.send("✅ Done", ephemeral=True)
    else:
      await ctx.interaction.response.send_message("✅ Done", ephemeral=True)
    await ctx.channel.send(content=content, embed=embed, allowed_mentions=discord.AllowedMentions.none())
  else:
    cmd_msg = getattr(ctx, "message", None)
    if cmd_msg is not None:
      try:
        await cmd_msg.delete()
      except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        pass
    await ctx.channel.send(content=content, embed=embed, allowed_mentions=discord.AllowedMentions.none())

async def _reply_ai_writer_error(ctx, text: str) -> None:
  if ctx.interaction is not None:
    if ctx.interaction.response.is_done():
      await ctx.interaction.followup.send(text, ephemeral=True)
    else:
      await ctx.interaction.response.send_message(text, ephemeral=True)
  else:
    await ctx.reply(text, mention_author=False)

def _parse_ai_title_body(text: str, *, default_title: str) -> tuple[str, str]:
  """Parse 'TITLE: ...\\nBODY: ...' output into clean (title, body) strings."""
  raw = (text or "").strip()
  if not raw:
    return default_title, ""
  title = default_title
  body = raw
  title_match = re.match(r"^(?:\*\*)?TITLE(?:\*\*)?\s*:\s*(.+?)(?:\r?\n|$)", raw, re.IGNORECASE)
  if title_match:
    parsed_title = title_match.group(1).strip().strip("*`")
    if parsed_title:
      title = parsed_title[:200]
    remainder = raw[title_match.end():].strip()
    body = re.sub(r"^(?:\*\*)?BODY(?:\*\*)?\s*:\s*", "", remainder, count=1, flags=re.IGNORECASE).strip() or raw
  return title, body[:3500]

OWNER_ID = int(os.getenv("BOT_OWNER_ID", "0") or 0)

STAFF_IDS = {int(x) for x in os.getenv("BOT_STAFF_IDS", "").replace(" ", "").split(",") if x.isdigit()}

SPAM_INTERVAL = 0.4

SPAM_OWNER_LIMIT = 10000

SPAM_STAFF_LIMIT = 20

def is_owner_or_staff(user_id):
  return user_id is not None and (user_id == OWNER_ID or user_id in STAFF_IDS)

@bot.command(name="botconfig", help="Show configured Nebula Manager channels and settings.")
@commands.guild_only()
async def bot_config_command(ctx):
  await ensure_mod(ctx,"manage_guild")
  settings=database.db.execute("SELECT prefix,brand_name,footer_text,modlog_channel_id,welcome_channel_id FROM guild_settings WHERE guild_id=?",(ctx.guild.id,)).fetchone()
  prefix_value,brand,footer,modlog,welcome = settings if settings else (PREFIX,None,None,None,None)
  embed=discord.Embed(title="⚙️ Nebula Manager Configuration",colour=_theme_colour("accent_primary"))
  embed.add_field(name="Prefix",value=f"`{prefix_value or PREFIX}`",inline=True)
  embed.add_field(name="Brand",value=brand or "Nebula Shop",inline=True)
  embed.add_field(name="Footer",value=footer or "Default",inline=True)
  embed.add_field(name="Moderation log",value=f"<#{modlog}>" if modlog else "Not set",inline=True)
  embed.add_field(name="Welcome channel",value=f"<#{welcome}>" if welcome else "Not set",inline=True)
  await ctx.reply(embed=embed)

@bot.command(name="botstatus", help="Check bot, database and gateway health.")
@commands.guild_only()
async def bot_status_command(ctx):
  database.db.execute("SELECT 1").fetchone()
  latency=round(bot.latency*1000)
  embed=discord.Embed(title="🟣 Nebula Manager Status",colour=_theme_colour("success"))
  embed.add_field(name="Gateway",value="Connected" if bot.is_ready() else "Not ready",inline=True)
  embed.add_field(name="Latency",value=f"{latency} ms",inline=True)
  embed.add_field(name="Database",value="SQLite responding",inline=True)
  embed.add_field(name="Uptime",value=f"<t:{int(START_TIME)}:R>",inline=True)
  await ctx.reply(embed=embed)

@bot.command(name="setlogchannel", help="Set a log channel: moderation, roles, tickets, or errors.")
@commands.guild_only()
async def set_log_channel(ctx, kind: str, channel: discord.TextChannel):
  await ensure_mod(ctx,"manage_guild")
  kind=kind.lower()
  if kind not in {"moderation","roles","tickets","errors","staff"}:
    return await ctx.reply("Use: `$setlogchannel moderation|roles|tickets|errors|staff #channel`")
  database.db.execute("INSERT INTO bot_log_channels(guild_id,kind,channel_id) VALUES (?,?,?) ON CONFLICT(guild_id,kind) DO UPDATE SET channel_id=excluded.channel_id",
             (ctx.guild.id,kind,channel.id))
  database.db.commit()
  await ctx.reply(f"✅ {kind.title()} logs set to {channel.mention}.")

class HelpCommandDropdown(discord.ui.Select):
  def __init__(self, parent):
    self.parent_view = parent
    self._refresh_options()
    super().__init__(
      placeholder="Select a command…",
      min_values=1,
      max_values=1,
      options=self._options,
    )

  def _refresh_options(self):
    start = self.parent_view.page_index * 25
    page_entries = self.parent_view.entries[start:start + 25]
    self._options = []
    for item in page_entries:
      name = str(item["name"]).strip().lstrip("$=! ")
      description = (item.get("description") or "View command details").replace("\n", " ").replace("\n", " ").strip()
      self._options.append(discord.SelectOption(
        label=name[:100],
        value=name[:100],
        description=description[:100] or "View command details",
      ))

  async def callback(self, interaction: discord.Interaction):
    await self.parent_view.command_selected(interaction, self.values[0])

class HelpCommandSearchModal(discord.ui.Modal, title="Search All Commands"):
  query = discord.ui.TextInput(
    label="Command name or keyword",
    placeholder="Search all commands (e.g. ban, ticket, role)...",
    required=True,
    min_length=1,
    max_length=100,
  )

  def __init__(self, owner_id: int, entries, prefix="!"):
    super().__init__(timeout=180)
    self.owner_id = owner_id
    self.entries = list(entries)
    self.prefix = str(prefix)

  async def on_submit(self, interaction: discord.Interaction):
    if interaction.user.id != self.owner_id:
      return await interaction.response.send_message(
        "Only the person who opened this help menu can search it.", ephemeral=True
      )

    query = str(self.query.value).strip().lower().lstrip("$=! ")
    matches = []
    for item in self.entries:
      name = str(item.get("name", "")).strip().lstrip("$=! ")
      description = str(item.get("description") or "").replace("\n", " ").replace("\n", " ").lower()
      usage = str(item.get("usage") or "").lower()
      aliases_value = item.get("aliases") or []
      aliases = " ".join(str(alias) for alias in aliases_value) if isinstance(aliases_value, (list, tuple, set)) else str(aliases_value)
      searchable = f"{name} {description} {usage} {aliases}".lower()
      if query in searchable:
        matches.append(item)

    # Prefix matches first: typing "b" puts ban, baninfo, etc. at the top.
    def match_rank(item):
      name = str(item.get("name", "")).strip().lstrip("$=! ").lower()
      aliases_value = item.get("aliases") or []
      alias_names = [str(alias).lower() for alias in aliases_value] if isinstance(aliases_value, (list, tuple, set)) else [str(aliases_value).lower()]
      if name.startswith(query) or any(alias.startswith(query) for alias in alias_names):
        return 0
      if query in name or any(query in alias for alias in alias_names):
        return 1
      return 2

    matches.sort(key=match_rank)

    if not matches:
      return await interaction.response.send_message(
        f"No commands matched **{self.query.value.strip()}**. Try another command name or keyword.",
        ephemeral=True,
      )

    results_view = HelpCommandSelectView(self.owner_id, matches, show_search_button=False, prefix=self.prefix)
    embed = discord.Embed(
      title="🔎 Search Results • All Commands",
      description=(
        f"Found **{len(matches)}** command(s) for **{self.query.value.strip()}**. "
        "Choose a result to view its description, usage and examples."
      ),
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Showing results 1–{min(25, len(matches))} of {len(matches)}")
    await interaction.response.send_message(embed=embed, view=results_view, ephemeral=True)

class HelpCommandSelectView(discord.ui.View):
  """Immediate command dropdown with 25-option pages."""
  def __init__(self, owner_id: int, entries, show_search_button: bool = True, prefix="!"):
    super().__init__(timeout=600)
    self.owner_id = owner_id
    self.entries = list(entries)
    self.prefix = str(prefix)
    self.page_index = 0
    self.total_pages = max(1, (len(self.entries) + 24) // 25)
    self.command_select = HelpCommandDropdown(self)
    self.add_item(self.command_select)

    # The initial browse menu has global search; filtered results do not.
    if show_search_button:
      self.text_search_button = discord.ui.Button(
        label="Type to Search", emoji="🔎",
        style=discord.ButtonStyle.success, row=2
      )
      self.text_search_button.callback = self.open_text_search
      self.add_item(self.text_search_button)

    self._add_navigation()

  async def open_text_search(self, interaction: discord.Interaction):
    await interaction.response.send_modal(
      HelpCommandSearchModal(self.owner_id, self.entries, self.prefix)
    )

  def _add_navigation(self):
    if self.total_pages > 1:
      self.previous_button = discord.ui.Button(
        label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary,
        disabled=True, row=1
      )
      self.next_button = discord.ui.Button(
        label="Next", emoji="▶️", style=discord.ButtonStyle.primary,
        disabled=self.total_pages <= 1, row=1
      )
      self.previous_button.callback = self.previous_page
      self.next_button.callback = self.next_page
      self.add_item(self.previous_button)
      self.add_item(self.next_button)

  def _refresh(self):
    self.command_select._refresh_options()
    self.command_select.options = self.command_select._options
    if self.total_pages > 1:
      self.previous_button.disabled = self.page_index <= 0
      self.next_button.disabled = self.page_index >= self.total_pages - 1

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.owner_id:
      await interaction.response.send_message(
        "Only the person who opened this command menu can use it.", ephemeral=True
      )
      return False
    return True

  async def previous_page(self, interaction: discord.Interaction):
    self.page_index = max(0, self.page_index - 1)
    self._refresh()
    embed = discord.Embed(
      title="🔎 Nebula Manager • Select a Command",
      description="Choose a command from the dropdown to view its description, usage and examples.",
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Commands {self.page_index * 25 + 1}–{min((self.page_index + 1) * 25, len(self.entries))} of {len(self.entries)} • Menu page {self.page_index + 1}/{self.total_pages}")
    await interaction.response.edit_message(embed=embed, view=self)

  async def next_page(self, interaction: discord.Interaction):
    self.page_index = min(self.total_pages - 1, self.page_index + 1)
    self._refresh()
    embed = discord.Embed(
      title="🔎 Nebula Manager • Select a Command",
      description="Choose a command from the dropdown to view its description, usage and examples.",
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Commands {self.page_index * 25 + 1}–{min((self.page_index + 1) * 25, len(self.entries))} of {len(self.entries)} • Menu page {self.page_index + 1}/{self.total_pages}")
    await interaction.response.edit_message(embed=embed, view=self)

  async def command_selected(self, interaction: discord.Interaction, selected: str):
    item = next((entry for entry in self.entries
                 if str(entry["name"]).strip().lstrip("$=! ") == selected), None)
    if item is None:
      return await interaction.response.send_message(
        "That command could not be found. Please reopen the help menu.", ephemeral=True
      )

    name = str(item["name"]).strip().lstrip("$=! ")
    description = (item.get("description") or "No description available.").replace("\n", " ").replace("\n", " ").strip()
    embed = discord.Embed(
      title=f"📘 Command Help • {self.prefix}{name}",
      description=description[:4000],
      colour=_theme_colour("accent_primary"),
    )
    modes = []
    if item.get("prefix"):
      modes.append(f"`{self.prefix}{name}`")
    if item.get("slash"):
      modes.append(f"`/{name}`")
    embed.add_field(name="Available as", value=" • ".join(modes) or "Prefix command", inline=False)
    usage = item.get("usage") or f"{self.prefix}{name}"
    embed.add_field(name="Usage", value=f"`{str(usage)[:1000]}`", inline=False)
    example = item.get("example") or item.get("examples")
    if example:
      if isinstance(example, (list, tuple)):
        example = "\n".join(str(value) for value in example[:5])
      example_lines = [line.strip().strip("`") for line in str(example).replace("\n", "\n").splitlines() if line.strip()]
      embed.add_field(name="Example" if len(example_lines) == 1 else "Examples",
                      value="\n".join(f"`{line}`" for line in example_lines[:5])[:1024], inline=False)
    aliases = item.get("aliases") or []
    if aliases:
      embed.add_field(name="Aliases", value=", ".join(f"`{alias}`" for alias in aliases)[:1024], inline=False)
    await interaction.response.edit_message(embed=embed, view=self)

class LegacyEmbedPager(discord.ui.View):
  def __init__(self, owner_id, embeds):
    super().__init__(timeout=600)
    self.owner_id = owner_id
    self.embeds = embeds
    self.index = 0
    self.previous.disabled = True
    self.next.disabled = len(embeds) <= 1

  async def interaction_check(self, interaction):
    if interaction.user.id != self.owner_id:
      await interaction.response.send_message("Only the person who opened this menu can use it.", ephemeral=True)
      return False
    return True

  @discord.ui.button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary)
  async def previous(self, interaction, button):
    self.index = max(0, self.index - 1)
    self.previous.disabled = self.index == 0
    self.next.disabled = self.index >= len(self.embeds) - 1
    await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

  @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary)
  async def next(self, interaction, button):
    self.index = min(len(self.embeds) - 1, self.index + 1)
    self.previous.disabled = self.index == 0
    self.next.disabled = self.index >= len(self.embeds) - 1
    await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

class HelpCategoryDropdown(discord.ui.Select):
  def __init__(self, parent):
    self.parent_view = parent
    options = [discord.SelectOption(label="🏠 Home Overview", value="__home__", description="Return to the command center dashboard.")]
    for label, items in parent.category_groups:
      if items:
        options.append(discord.SelectOption(label=label[:100], value=label[:100], description=f"Browse {len(items)} commands."[:100]))
    super().__init__(placeholder="Jump to a command category…", min_values=1, max_values=1, options=options, row=0)

  async def callback(self, interaction: discord.Interaction):
    await self.parent_view.select_category(interaction, self.values[0])

class HelpPager(discord.ui.View):
  """Interactive command center with category jumping, paging, search and opt-in DM."""
  def __init__(self, owner_id: int, embeds=None, entries=None, prefix="!"):
    super().__init__(timeout=600)
    self.owner_id = owner_id
    self.entries = list(entries or [])
    self.prefix = str(prefix)
    help_dir = os.path.dirname(os.path.abspath(__file__))
    self.mascot_path = os.path.join(help_dir, "nebula_manager_mascot.webp")
    self.banner_path = os.path.join(help_dir, "nebula_manager_banner.webp")
    self.category_groups = []
    order = ["🛡️ Moderation", "👑 Roles & Perms", "🎟️ Tickets", "🛒 Shop & Orders", "💰 Litecoin", "📊 Logging & Analytics", "⚙️ Automation & Setup", "🎮 Games & Community", "🛠️ Utility & Info"]
    for label in order:
      grouped = [item for item in self.entries if item.get("category") == label]
      if grouped:
        self.category_groups.append((label, grouped))
    # Keep any populated category not represented in the preferred overview.
    known = {label for label, _ in self.category_groups}
    for item in self.entries:
      label = item.get("category", "🛠️ Utility & Info")
      if label not in known:
        self.category_groups.append((label, [x for x in self.entries if x.get("category") == label]))
        known.add(label)
    self.current_category = None
    self.page_index = 0
    self.category_select = HelpCategoryDropdown(self)
    self.add_item(self.category_select)
    self.search_button = discord.ui.Button(label="Search", emoji="🔍", style=discord.ButtonStyle.secondary, row=1)
    self.search_button.callback = self.open_search
    self.add_item(self.search_button)
    self.dm_button = discord.ui.Button(label="Send Full List to DM", emoji="📩", style=discord.ButtonStyle.primary, row=1)
    self.dm_button.callback = self.send_full_list_dm
    self.add_item(self.dm_button)
    self.back_button = discord.ui.Button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary, row=2, disabled=True)
    self.back_button.callback = self.previous_page
    self.add_item(self.back_button)
    self.next_button = discord.ui.Button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary, row=2, disabled=True)
    self.next_button.callback = self.next_page
    self.add_item(self.next_button)

  def home_embed(self):
    embed = discord.Embed(
      title="NEBULA MANAGER • COMMAND CENTER",
      description=(
        "Your all-in-one server management bot.\n\n"
        f"Prefix: `{self.prefix}`  •  Commands: `{len(self.entries)}`  •  Categories: `{len(self.category_groups)}`\n\n"
        "📂 **Command Categories**\n"
        "🛡️ **Moderation** — Server moderation & control\n"
        "👑 **Roles & Perms** — Role, permission & staff tools\n"
        "🎟️ **Tickets** — Ticket system & support\n"
        "🛒 **Shop & Orders** — Orders, restock & shop management\n"
        "💰 **Litecoin** — LTC wallet & payment tools\n"
        "📊 **Logging & Analytics** — Logs, audit & server stats\n"
        "⚙️ **Automation & Setup** — Auto roles, welcome, prefix & setup\n"
        "🎮 **Games & Community** — Fun games & community tools\n"
        "🛠️ **Utility & Info** — Helpful & information commands"
      ),
      colour=_theme_colour("accent_primary"),
    )
    # Show the mascot as the embed thumbnail and the wide command-center banner below.
    embed.set_thumbnail(url="attachment://nebula_manager_mascot.webp")
    embed.set_image(url="attachment://nebula_manager_banner.webp")
    embed.set_footer(text="Nebula Manager • Select a category to explore")
    return embed

  def category_embed(self):
    label, items = self.category_groups[self.category_index()]
    page_size = 8
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    chunk = items[self.page_index * page_size:(self.page_index + 1) * page_size]
    subtitles = {
      "🛡️ Moderation": "Server moderation & member management tools.",
      "👑 Roles & Perms": "Role, permission & staff management tools.",
      "🎟️ Tickets": "Ticket creation, support and staff workflows.",
      "🛒 Shop & Orders": "Orders, restock and shop management tools.",
      "💰 Litecoin": "LTC wallet and payment tools.",
      "📊 Logging & Analytics": "Logs, audit trails and server statistics.",
      "⚙️ Automation & Setup": "Auto roles, welcome, prefix and setup tools.",
      "🎮 Games & Community": "Games and community features.",
      "🛠️ Utility & Info": "Helpful utilities and information commands.",
    }
    lines = []
    for item in chunk:
      name = str(item.get("name", "")).strip().lstrip("$=! ")
      modes = []
      if item.get("prefix"):
        modes.append(f"`{self.prefix}{name}`")
      if item.get("slash"):
        modes.append("(/slash)")
      command_text = " ".join(modes) if modes else f"`{name}`"
      description = str(item.get("description") or "No description provided.").replace("\n", " ").strip()
      lines.append(f"• {command_text} — {description[:180]}")
    embed = discord.Embed(
      title=f"{label} • Command Directory",
      description=(subtitles.get(label, "Commands in this category.") + "\n\n" + "\n".join(lines))[:4000],
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Page {self.page_index + 1} / {total_pages} • {len(items)} commands")
    return embed

  def category_index(self):
    return next((i for i, (label, _) in enumerate(self.category_groups) if label == self.current_category), 0)

  def refresh_navigation(self):
    if self.current_category is None:
      self.back_button.disabled = True
      self.next_button.disabled = True
      return
    items = self.category_groups[self.category_index()][1]
    total_pages = max(1, (len(items) + 7) // 8)
    self.back_button.disabled = self.page_index <= 0
    self.next_button.disabled = self.page_index >= total_pages - 1

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.owner_id:
      await interaction.response.send_message("Only the person who opened this command center can use it.", ephemeral=True)
      return False
    return True

  async def select_category(self, interaction, selected):
    if selected == "__home__":
      self.current_category = None
      self.page_index = 0
      self.refresh_navigation()
      home_files = []
      if os.path.isfile(self.mascot_path) and os.path.isfile(self.banner_path):
        home_files = [
          discord.File(self.mascot_path, filename="nebula_manager_mascot.webp"),
          discord.File(self.banner_path, filename="nebula_manager_banner.webp"),
        ]
      return await interaction.response.edit_message(
        embed=self.home_embed(), view=self, attachments=home_files
      )
    if not any(label == selected for label, _ in self.category_groups):
      return await interaction.response.send_message("That category is no longer available.", ephemeral=True)
    self.current_category = selected
    self.page_index = 0
    self.refresh_navigation()
    await interaction.response.edit_message(embed=self.category_embed(), view=self, attachments=[])

  async def previous_page(self, interaction):
    self.page_index = max(0, self.page_index - 1)
    self.refresh_navigation()
    await interaction.response.edit_message(embed=self.category_embed(), view=self, attachments=[])

  async def next_page(self, interaction):
    items = self.category_groups[self.category_index()][1]
    self.page_index = min(max(0, (len(items) - 1) // 8), self.page_index + 1)
    self.refresh_navigation()
    await interaction.response.edit_message(embed=self.category_embed(), view=self, attachments=[])

  async def open_search(self, interaction):
    await interaction.response.send_modal(HelpCommandSearchModal(self.owner_id, self.entries, self.prefix))

  async def send_full_list_dm(self, interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
      pages = [self.entries[i:i + 10] for i in range(0, len(self.entries), 10)] or [[]]
      for page_no, page in enumerate(pages, 1):
        embed = discord.Embed(title="🌌 Nebula Manager • Full Command List", colour=_theme_colour("accent_primary"))
        for item in page:
          name = str(item.get("name", "")).strip().lstrip("$=! ")
          modes = []
          if item.get("prefix"):
            modes.append(f"`{self.prefix}{name}`")
          if item.get("slash"):
            modes.append(f"`/{name}`")
          embed.add_field(name=" • ".join(modes) or name, value=str(item.get("description") or "No description available.")[:900], inline=False)
        embed.set_footer(text=f"Page {page_no}/{len(pages)} • {len(self.entries)} registered commands")
        await interaction.user.send(embed=embed)
      await interaction.followup.send("📩 The full command list has been sent to your DMs.", ephemeral=True)
    except (discord.Forbidden, discord.HTTPException):
      await interaction.followup.send("⚠️ I couldn't DM you right now. Enable server DMs or try again shortly.", ephemeral=True)

@discord.app_commands.describe(category="Optional: a command name, category ('tickets'), or a natural-language question like 'how do I mute someone?'.")
@bot.hybrid_command(name="help", aliases=["commands"], description="Show paginated Nebula Manager command help or find commands in plain English.")
async def help(ctx, *, category: Optional[str] = None):
  """Show paginated categorized help in-channel and alphabetical detailed help by DM."""
  entries = {}

  known_help_descriptions = {
    "perm": "Configure which members or roles can use a specific command.",
    "permall": "View or manage command permission settings across all commands.",
    "permcheck": "Check the permission settings for a command.",
    "permclear": "Clear custom permission restrictions for a command.",
    "permlist": "List the commands with custom permission settings.",
    "permreset": "Reset custom command permission settings.",
    "permsfor": "List the commands a member or role is permitted to use.",
    "prefix": "View or change the server's command prefix.",
    "promo": "Promote a member using the configured role promotion rules.",
    "commandlock": "Temporarily disable a command for regular members in this server.",
    "commandunlock": "Restore a command that was previously locked in this server.",
    "promolimit": "Configure the maximum role a promoter can assign.",
    "promolist": "List the configured promotion rules.",
  }

  def fallback_help_description(name):
    clean = name.casefold().strip()
    if clean in known_help_descriptions:
      return known_help_descriptions[clean]
    readable = name.replace("_", " ").strip()
    return f"Use this command to manage {readable}. Run `{ctx.clean_prefix}help {name}` for usage details."

  def normalize_command_name(name):
    # Command registry names are bare names; defensively remove accidental
    # prefix characters so the configured prefix is added exactly once later.
    return str(name).strip().lstrip("$=!").strip()

  def add_entry(name, description, prefix=False, slash=False):
    name = normalize_command_name(name)
    item = entries.setdefault(name, {"name": name, "description": "",
                                     "prefix": False, "slash": False,
                                     "aliases": [], "usage": "", "examples": []})
    candidate = (description or "").strip()
    if candidate.casefold() in {"no description available", "no description available."}:
      candidate = ""
    if candidate and not item["description"]:
      item["description"] = candidate
    if not item["description"]:
      item["description"] = fallback_help_description(name)
    item["prefix"] = item["prefix"] or prefix
    item["slash"] = item["slash"] or slash

  def walk_prefix(command):
    if command.hidden:
      return
    name = command.qualified_name
    description = (command.help or command.description or command.short_doc or "No description available.").strip()
    add_entry(name, description, prefix=True)
    item = entries[normalize_command_name(name)]
    item["aliases"] = list(dict.fromkeys(item["aliases"] + list(getattr(command, "aliases", []) or [])))
    item["usage"] = f"{ctx.clean_prefix}{command.qualified_name} {command.signature}".strip()
    generated_examples = build_command_examples(command, ctx.clean_prefix)
    if generated_examples:
      item["examples"] = generated_examples
    if isinstance(command, commands.Group):
      for child in command.commands:
        walk_prefix(child)

  def walk_slash(command, parent_name=""):
    name = f"{parent_name} {command.name}".strip()
    description = (getattr(command, "description", None) or "No description available.").strip()
    add_entry(name, description, slash=True)
    for child in getattr(command, "commands", []):
      walk_slash(child, name)

  for command in bot.commands:
    walk_prefix(command)
  for command in bot.tree.get_commands():
    walk_slash(command)

  entries.pop("help", None)
  entries.pop("commands", None)

  # Include server-specific custom aliases in the searchable help index.
  if ctx.guild is not None:
    try:
      custom_alias_rows = database.db.execute(
        "SELECT alias,target_command FROM custom_command_aliases WHERE guild_id=?",
        (ctx.guild.id,)
      ).fetchall()
      for alias, target in custom_alias_rows:
        target_name = normalize_command_name(target)
        target_item = entries.get(target_name)
        if target_item is not None:
          target_item["aliases"] = list(dict.fromkeys(target_item["aliases"] + [str(alias)]))
    except Exception as exc:
      print(f"[HELP] Could not load custom command aliases: {type(exc).__name__}: {exc}")
  # Keep command registration order; category grouping below controls display order.
  registered = list(entries.values())

  # `$help ticket` filters the ticket category; `$help a` filters names beginning with A.
  if category:
    key = category.casefold().strip()
    if key in {"game", "games"}:
      found = [item for item in registered if item["name"].split()[0].casefold() in {"ttt", "tttp", "tttmode"}]
      heading = "🎮 Games Commands"
    elif key in {"ticket", "tickets"}:
      found = [item for item in registered if item["name"].split()[0].casefold() in {'add', 'buy', 'cancelclose', 'close', 'hold', 'middleman', 'panel', 'panelbs', 'remove', 'sell', 'summaryai', 'support', 'supportpanel', 'ticketai', 'ticketcategory', 'ticketclaim', 'ticketclaimrole', 'ticketconfig', 'ticketkick', 'ticketlimit', 'ticketlimitoff', 'ticketlock', 'ticketlog', 'ticketpanel', 'ticketpingrole', 'ticketrename', 'ticketstats', 'ticketunclaim', 'ticketviewrole', 'ticketwelcome', 'transcript', 'transfer'}]
      heading = "🎟️ Ticket Commands"
    elif len(key) == 1 and key.isalpha():
      found = [item for item in registered if item["name"].casefold().startswith(key)]
      heading = f"🔤 Commands Starting With {key.upper()}"
    else:
      exact_item = next((item for item in registered if item["name"].casefold() == key), None)
      exact_command = bot.get_command(key) if exact_item else None
      if exact_command is not None:
        detail = (exact_command.help or exact_command.description or exact_command.short_doc or "No description available.").strip()
        usage = f"{ctx.clean_prefix}{exact_command.qualified_name} {exact_command.signature}".strip()
        detail_embed = discord.Embed(
          title=f"📘 Command Help • {ctx.clean_prefix}{exact_command.qualified_name}",
          description=detail[:4000], colour=_theme_colour("accent_primary")
        )
        detail_embed.add_field(name="Usage", value=f"`{usage[:1000]}`", inline=False)
        if exact_command.qualified_name == "welcome":
          detail_embed.add_field(
            name="Welcome Controls",
            value=(
              f"`{ctx.clean_prefix}welcome on` — Enable welcome messages.\n"
              f"`{ctx.clean_prefix}welcome off` — Disable welcome messages.\n"
              f"`{ctx.clean_prefix}welcome set #channel` — Set the welcome channel.\n"
              f"`{ctx.clean_prefix}welcome role @role` — Set the automatic role for new members.\n"
              f"`{ctx.clean_prefix}welcome message <text>` — Edit the welcome text.\n"
              f"`{ctx.clean_prefix}welcome banner <1-6>` — Choose welcome branding (Style 1 is the purple cosmic design).\n"
              f"`{ctx.clean_prefix}welcome preview` — Preview the current welcome embed and image.\n"
              f"`{ctx.clean_prefix}welcome settings` — View the current welcome configuration."
            ),
            inline=False,
          )
          detail_embed.add_field(
            name="Examples",
            value=(
              f"`{ctx.clean_prefix}welcome set #welcome` — Send welcomes in #welcome.\n"
              f"`{ctx.clean_prefix}welcome role @Member` — Assign the Member role to new joins.\n"
              f"`{ctx.clean_prefix}welcome banner 1` — Use Cosmic Marketplace branding.\n"
              f"`{ctx.clean_prefix}welcome preview` — Preview the current design."
            ),
            inline=False,
          )
        if exact_command.qualified_name == "commandlock":
          detail_embed.description = (
            f"Lock a command for regular members. Example: `{ctx.clean_prefix}commandlock purge`. "
            f"Use `{ctx.clean_prefix}commandunlock purge` to restore it."
          )[:4000]
        elif exact_command.qualified_name == "commandunlock":
          detail_embed.description = (
            f"Unlock a previously locked command. Example: `{ctx.clean_prefix}commandunlock purge`."
          )[:4000]
        elif exact_command.qualified_name == "commandalias":
          detail_embed.add_field(
            name="Examples",
            value=(
              f"`{ctx.clean_prefix}commandalias add si serverinfo` — Create `{ctx.clean_prefix}si` for `{ctx.clean_prefix}serverinfo`.\n"
              f"`{ctx.clean_prefix}commandalias add p ping` — Create `{ctx.clean_prefix}p` for `{ctx.clean_prefix}ping`.\n"
              f"`{ctx.clean_prefix}commandalias list` — Show this server's shortcuts.\n"
              f"`{ctx.clean_prefix}commandalias remove si` — Remove `{ctx.clean_prefix}si`.\n"
              f"`{ctx.clean_prefix}commandalias clear` — Remove every custom shortcut."
            ),
            inline=False,
          )
        if exact_command.qualified_name == "ttt":
          detail_embed.add_field(
            name="Examples",
            value=(
              f"`{ctx.clean_prefix}ttt` — Post an open challenge panel; another member joins with the button.\n"
              f"`{ctx.clean_prefix}ttt @member` — Challenge one specific member.\n"
              f"`{ctx.clean_prefix}ttt @player1 @player2` — Start a match between two selected members."
            ),
            inline=False,
          )
        if exact_command.qualified_name == "rc":
          detail_embed.add_field(
            name="Examples",
            value=(
              f"`{ctx.clean_prefix}rc` — Check reactions on the default message.\n"
              f"`{ctx.clean_prefix}rc @member` — Check whether one member reacted to the default message.\n"
              f"`{ctx.clean_prefix}rc 123456789012345678` — Check everyone on another message.\n"
              f"`{ctx.clean_prefix}rc @member 123456789012345678` — Check one member on another message.\n"
              f"`{ctx.clean_prefix}rc <message link>` — Check everyone using a message link."
            ),
            inline=False,
          )
          detail_embed.add_field(
            name="Default Message",
            value="`1525175190118600705` (used when no message ID or link is provided).",
            inline=False,
          )
        if exact_command.qualified_name == "snipe":
          detail_embed.add_field(
            name="Examples",
            value=(
              f"`{ctx.clean_prefix}snipe` — Show the latest deleted message (position 1).\n"
              f"`{ctx.clean_prefix}snipe 2` — Show the deleted message before the latest.\n"
              f"`{ctx.clean_prefix}snipe 3` — Show the third latest deleted message.\n"
              f"`{ctx.clean_prefix}snipe 10` — Show the tenth latest deleted message.\n"
              f"`{ctx.clean_prefix}snipe2` — Compact form of `{ctx.clean_prefix}snipe 2`.\n"
              f"`{ctx.clean_prefix}snipe10` — Compact form of `{ctx.clean_prefix}snipe 10`."
            ),
            inline=False,
          )
          detail_embed.add_field(
            name="How history works",
            value=(
              "Position `1` is always the newest deletion in this channel. "
              "Higher numbers go further back. Results reply to and mention the "
              "member who ran the command. History is kept in memory until the "
              f"bot restarts or `{ctx.clean_prefix}cs` clears it."
            ),
            inline=False,
          )
        if exact_command.qualified_name == "cs":
          detail_embed.add_field(
            name="Example",
            value=f"`{ctx.clean_prefix}cs` — Clear saved snipe history for this server.",
            inline=False,
          )
        if exact_command.aliases:
          detail_embed.add_field(name="Aliases", value=", ".join(f"`{alias}`" for alias in exact_command.aliases), inline=False)
        detail_embed.set_footer(text="Nebula Manager • Detailed command guide")
        return await ctx.reply(embed=detail_embed, mention_author=False)
      found = [item for item in registered if key in item["name"].casefold() or key in item["description"].casefold()]
      heading = f"🌌 Nebula Manager • {category.title()}"
    if not found:
      from cogs.ai_assistant import (
        _build_ai_command_catalog,
        _generate_ai_writer_text,
        _sanitize_ai_error_text,
        _select_relevant_ai_commands,
      )
      nl_catalog = _build_ai_command_catalog(ctx.guild.id if ctx.guild else None, ctx.clean_prefix)
      nl_matches = _select_relevant_ai_commands(category, nl_catalog, limit=8)
      can_use_ai = (
        (ctx.guild is None or database.ai_is_enabled(ctx.guild.id, ctx.channel))
        and bool((os.getenv("GEMINI_API_KEY") or "").strip())
      )
      if nl_matches and can_use_ai:
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
          await ctx.defer()
        cand_lines = "\n".join(
          f"- {ctx.clean_prefix}{c['name']}: {c['description']} | Usage: {c['usage']} | Access: {c['permission']}"
          for c in nl_matches
        )
        finder_sys = (
          "You are Nebula Manager's command finder. Given the user's natural-language request and ONLY the real commands below, "
          "recommend the 2–4 best matching commands with exact syntax and 1 short example each. "
          "NEVER invent command names or flags not listed.\n\nAvailable matching commands:\n" + cand_lines
        )
        try:
          async with ctx.typing():
            ai_guide = await _generate_ai_writer_text(ctx.guild, category, finder_sys, max_tokens=550)
          finder_embed = discord.Embed(
            title="🔎 Natural-Language Command Finder",
            description=ai_guide[:3900],
            colour=_theme_colour("accent_primary"),
          )
          finder_embed.set_footer(text=f"Query: {category[:80]} • Run {ctx.clean_prefix}help <command> for full details")
          return await ctx.reply(embed=finder_embed, mention_author=False)
        except Exception as exc:
          print(f"[HELP FINDER FALLBACK] {type(exc).__name__}: {_sanitize_ai_error_text(str(exc))}")

      if nl_matches:
        lines = [
          f"**`{m['usage']}`** — {m['description'][:110]}"
          for m in nl_matches[:6]
        ]
        fallback_embed = discord.Embed(
          title="🔎 Closest Matching Commands",
          description="\n".join(lines)[:3900],
          colour=_theme_colour("accent_primary"),
        )
        fallback_embed.set_footer(text=f"Query: {category[:80]} • Run {ctx.clean_prefix}help <command> for details")
        return await ctx.reply(embed=fallback_embed, mention_author=False)

      return await ctx.reply(f"No commands matched **{category}**.", mention_author=False)
    lines = []
    for item in found:
      display_name = item["name"].lstrip("$")
      modes = " • ".join(part for part, enabled in ((f"`{ctx.clean_prefix}{display_name}`", item["prefix"]),
                                                    (f"`/{display_name}`", item["slash"])) if enabled)
      lines.append(f"**{modes or display_name}** — {item['description'][:115]}")
    chunks = [lines[i:i+12] for i in range(0, len(lines), 12)]
    embeds = []
    for i, chunk in enumerate(chunks, 1):
      e = discord.Embed(title=heading, description="\n".join(chunk)[:4000], colour=_theme_colour("accent_primary"))
      e.set_footer(text=f"{len(found)} matching commands • Page {i}/{len(chunks)}")
      embeds.append(e)
    view = None
    if len(embeds) > 1:
      for result_item in found:
        result_item["category"] = "🛠️ Utility & Info"
      view = HelpPager(ctx.author.id, entries=found, prefix=ctx.clean_prefix)
    return await ctx.reply(embed=embeds[0], view=view, mention_author=False)

  category_order = [
    ("🛡️ Moderation", {"ban", "unban", "kick", "tempban", "mute", "unmute", "bans", "muted", "purge", "slowmode", "lock", "unlock", "nuke", "stupid"}),
    ("👑 Roles & Perms", {"promo", "demo", "role", "fill", "addrole", "removerole", "perm", "permall", "permcheck", "permclear", "permlist", "permreset", "permsfor", "immune", "ultraimmune", "modlimit", "promolimit", "promolist"}),
    ("🎟️ Tickets", {'add', 'buy', 'cancelclose', 'close', 'hold', 'middleman', 'panel', 'panelbs', 'remove', 'sell', 'summaryai', 'support', 'supportpanel', 'ticketai', 'ticketcategory', 'ticketclaim', 'ticketclaimrole', 'ticketconfig', 'ticketkick', 'ticketlimit', 'ticketlimitoff', 'ticketlock', 'ticketlog', 'ticketpanel', 'ticketpingrole', 'ticketrename', 'ticketstats', 'ticketunclaim', 'ticketviewrole', 'ticketwelcome', 'transcript', 'transfer'}),
    ("🛒 Shop & Orders", {"restockchannel", "restockrole", "restock", "restockai", "shophealthai", "order", "orderpanel", "orderinfo", "ordercancel", "orderdone", "orderlist", "orderstatus", "orderstats", "myorders", "ordersearch", "orderhistory", "orderfeedback", "customer", "blacklist", "unblacklist", "blacklistcheck", "paymentadd", "paymenthistory", "paymentremove", "setorderpriority", "stopdmorder", "startdmorder", "dmorderstatus", "exchangepanel"}),
    ("💰 Litecoin", {"setaddy", "setaddress", "addy", "mybal", "bal", "ltcprice"}),
    ("📊 Logging & Analytics", {"modchannel", "rolechannel", "modstats", "cmndstats", "cmdstats", "commandstats", "auditlog", "auditsearch", "auditai", "auditclear", "staffperformance", "staffstats", "staffleaderboard", "staffreport", "staffcompare", "staffhistory", "alertlog", "alertstats", "stats", "boosts"}),
    ("⚙️ Automation & Setup", {"aion", "aioff", "aistatus", "prefix", "brandname", "footertext", "commandalias", "commandlock", "commandunlock", "filter", "modlog", "welcome", "welcomeoff", "welcometext", "welcomeconfig", "autorole", "autoreset", "setlogchannel", "botconfig", "botstatus", "autoreact", "autoresponder", "sticky", "unsticky", "remind"}),
    ("🎮 Games & Community", {"ai", "rr", "poll", "pollai", "giveaway", "echo", "announce", "an", "anai", "announceai", "sayai", "embedai", "reband", "spam", "suggest", "suggestai", "suggestchannel", "ttt", "tttp", "tttmode", "guessstart", "guess", "guesshint", "guessstop", "guessleaderboard", "guesslb", "guessdaily", "vouch", "vouches", "leaderboard", "lb", "top", "vouchchannel"}),
    ("🛠️ Utility & Info", {"userinfo", "avatar", "roleinfo", "serverinfo", "ping", "nick", "snipe", "cs", "history", "sync", "rc", "banner", "steal", "help", "commands"}),
  ]

  def help_category(name):
    root = name.split()[0].casefold()
    for label, names in category_order:
      if root in names:
        return label
    return "🛠️ Utility & Info"

  grouped = {}
  for item in registered:
    item["category"] = help_category(item["name"])
    grouped.setdefault(item["category"], []).append(item)

  # Preserve the category ordering used by the channel help board.
  field_groups = []
  for label, _ in category_order:
    items = grouped.pop(label, [])
    if items:
      field_groups.append((label, items))
  for label, items in grouped.items():
    field_groups.append((label, items))

  # Display commands by category, preserving their original registration order
  # within each category instead of sorting command names A-Z.
  registered = [item for _, items in field_groups for item in items]
  for help_item in registered:
    help_item["description"] = str(help_item.get("description") or "").replace("`$", f"`{ctx.clean_prefix}")
    if help_item.get("usage"):
      help_item["usage"] = str(help_item["usage"]).replace("$", ctx.clean_prefix, 1)
    if help_item.get("examples"):
      help_item["examples"] = [str(example).replace("$", ctx.clean_prefix, 1) for example in help_item["examples"]]

  def help_description(item):
    description = (item.get("description") or "").strip()
    if description and description.casefold() not in {"no description available.", "no description available"}:
      return description

    known_descriptions = {
      "perm": "Configure which members or roles can use a specific command.",
      "permall": "View or manage command permission settings across all commands.",
      "permcheck": "Check the permission settings for a command.",
      "permclear": "Clear custom permission restrictions for a command.",
      "permlist": "List the commands with custom permission settings.",
      "permreset": "Reset custom command permission settings.",
      "permsfor": "List the commands a member or role is permitted to use.",
      "prefix": "View or change the server's command prefix.",
      "promo": "Promote a member using the configured role promotion rules.",
      "promolimit": "Configure the maximum role a promoter can assign.",
      "promolist": "List the configured promotion rules.",
    }
    command_name = item["name"].casefold().strip()
    if command_name in known_descriptions:
      return known_descriptions[command_name]
    return fallback_help_description(item["name"])

  # Build the category-jump command center. Full-list DMs are now opt-in via a button.
  help_category_count = len({item.get("category", "🛠️ Utility & Info") for item in registered})
  pager = HelpPager(ctx.author.id, entries=registered, prefix=ctx.clean_prefix)
  home = pager.home_embed()
  if os.path.isfile(pager.mascot_path) and os.path.isfile(pager.banner_path):
    # Attach both images to the same Help message.
    await ctx.reply(
      embed=home,
      view=pager,
      files=[
        discord.File(pager.mascot_path, filename="nebula_manager_mascot.webp"),
        discord.File(pager.banner_path, filename="nebula_manager_banner.webp"),
      ],
      mention_author=False,
    )
  else:
    await ctx.reply(embed=home, view=pager, mention_author=False)

@bot.hybrid_command(name="sync", description='Sync registered slash commands to this server.')
@commands.cooldown(1, 30, commands.BucketType.guild)
async def sync_commands(ctx):
  """Sync commands already registered in the Discord slash-command tree."""
  await ensure_mod(ctx, "manage_guild")
  try:
    guild_ref = discord.Object(id=ctx.guild.id)
    # Clear old guild-only registrations first, then copy the current source tree.
    # This removes stale slash commands after commands are renamed or deleted.
    bot.tree.clear_commands(guild=guild_ref)
    bot.tree.copy_global_to(guild=guild_ref)
    synced = await bot.tree.sync(guild=guild_ref)
    await ctx.reply(
      f"✅ Synced **{len(synced)}** Nebula Manager slash command(s) to this server. "
      "Current slash commands have been refreshed; removed/renamed guild commands are cleared. "
      "Hybrid commands also remain available with the `$` prefix."
    )
  except discord.Forbidden:
    await ctx.reply("⚠️ Discord rejected the sync. Check the bot's application-command access and invite scopes.")
  except discord.HTTPException as exc:
    await ctx.reply(f"⚠️ Discord could not sync the commands: `{exc}`")

def parse_interval(value: str) -> int:
  m = re.fullmatch(r"(\d+)(s|m|h|d)", value.lower())
  if not m:
    raise commands.BadArgument("Use a duration such as 30m, 12h, or 1d.")
  n, unit = int(m.group(1)), m.group(2)
  seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
  if seconds < 60 or seconds > 365 * 86400:
    raise commands.BadArgument("Interval must be between 1 minute and 365 days.")
  return seconds

def has_ultraimmune(member: discord.Member) -> bool:
  ids = {r[0] for r in database.db.execute(
    "SELECT role_id FROM ultraimmune_roles WHERE guild_id=?", (member.guild.id,)
  ).fetchall()}
  return any(role.id in ids for role in member.roles)

@bot.command()
async def prefix(ctx, new_prefix: str):
  await ensure_mod(ctx, "manage_guild")
  if len(new_prefix) > 5 or not new_prefix.strip() or " " in new_prefix:
    raise commands.BadArgument("Prefix must be 1–5 characters with no spaces.")
  database.db.execute("INSERT INTO guild_settings(guild_id,prefix) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET prefix=excluded.prefix",
        (ctx.guild.id, new_prefix))
  database.db.commit()
  await ctx.reply(f"✅ Prefix changed to `{new_prefix}`.")

@bot.command()
async def brandname(ctx, *, name: str):
  await ensure_mod(ctx, "manage_guild")
  database.db.execute("INSERT INTO guild_settings(guild_id,brand_name) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET brand_name=excluded.brand_name",
        (ctx.guild.id, name[:80]))
  database.db.commit()
  await ctx.reply(f"✅ Nebula Manager server branding set to **{name[:80]}**.")

@bot.command()
async def footertext(ctx, *, text_value: str):
  await ensure_mod(ctx, "manage_guild")
  database.db.execute("INSERT INTO guild_settings(guild_id,footer_text) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET footer_text=excluded.footer_text",
        (ctx.guild.id, text_value[:150]))
  database.db.commit()
  await ctx.reply("✅ Embed footer text saved.")

@bot.command()
async def modlog(ctx, channel: discord.TextChannel):
  await ensure_mod(ctx, "manage_guild")
  database.db.execute("INSERT INTO guild_settings(guild_id,modlog_channel_id) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET modlog_channel_id=excluded.modlog_channel_id",
        (ctx.guild.id, channel.id))
  database.db.commit()
  await ctx.reply(f"✅ Moderation log channel set to {channel.mention}.")

def explain_command_failure(error, *, command=None, prefix="$", source="prefix"):
  """Return a user-friendly cause and concrete recovery steps for command logs."""
  original = getattr(error, "original", error)
  raw = str(original or error).strip()
  lower = raw.casefold()

  usage = None
  if command is not None and source == "prefix":
    parts = [f"{prefix}{command.qualified_name}"]
    for name, parameter in command.clean_params.items():
      required = parameter.default is parameter.empty
      parts.append(f"<{name.replace('_', ' ')}>" if required else f"[{name.replace('_', ' ')}]")
    usage = " ".join(parts)

  if isinstance(error, commands.MissingRequiredArgument):
    name = error.param.name.replace("_", " ")
    return (f"The required '{name}' argument was not provided.",
            f"Run the command with its missing {name} value. Example: {usage or 'check the command usage in $help'}.")
  if "converting to \"int\" failed" in lower or "converting to 'int' failed" in lower:
    parameter = "number"
    import re
    match = re.search(r'parameter [\"\']([^\"\']+)', raw, re.IGNORECASE)
    if match:
      parameter = match.group(1).replace("_", " ")
    fix = f"Enter a whole number for '{parameter}' (digits only)."
    if command is not None and command.name == "spam":
      fix += " Correct format: $spam <count> <message> — for example, $spam 2 hi."
    elif usage:
      fix += f" Correct format: {usage}."
    return (f"The '{parameter}' value could not be converted to a whole number. The value supplied was not numeric.", fix)
  if isinstance(error, commands.MissingPermissions):
    perms = ", ".join(error.missing_permissions).replace("_", " ")
    return (f"The user does not have the required Discord permission(s): {perms}.",
            "Ask a server administrator to grant the required permission, or use an account with the correct role.")
  if isinstance(error, commands.BotMissingPermissions):
    perms = ", ".join(error.missing_permissions).replace("_", " ")
    return (f"Nebula Manager is missing the Discord permission(s): {perms}.",
            "Grant the bot the listed permissions in the server/channel and check its role position, then retry.")
  if isinstance(error, commands.CommandOnCooldown):
    return ("The command is on cooldown and was used again too soon.",
            f"Wait about {max(1, int(error.retry_after))} second(s), then try again.")
  if isinstance(error, commands.CheckFailure):
    return ("A command access check did not pass. The user may lack an allowed role or required server condition.",
            "Check the command's allowed roles/permissions with the server owner, then retry with an authorized account.")
  if isinstance(error, commands.BadArgument):
    return (raw[:700] or "One or more arguments were not in the expected format.",
            f"Check the argument types and format, then retry. Expected usage: {usage}." if usage else "Check the command's usage in $help and provide arguments in the required format.")
  if isinstance(error, commands.CommandNotFound):
    return ("The command name was not recognized.", "Check the spelling and use $help to see available commands.")
  if isinstance(error, discord.Forbidden):
    return ("Discord denied the action because the bot lacks access or permission.",
            "Check the bot's channel permissions, server permissions, and role hierarchy, then retry.")
  if isinstance(error, discord.NotFound):
    return ("The requested Discord member, channel, message, or other object could not be found.",
            "Verify the target and its ID; it may have been deleted or may not belong to this server.")
  if isinstance(error, discord.HTTPException) and getattr(error, "status", None) == 429:
    return ("Discord rate-limited the request.", "Wait briefly before retrying; avoid repeatedly running the command.")
  return (raw[:700] or type(original).__name__,
          "Review the command usage and the bot's permissions/role access. If it keeps failing, send this log to the bot owner for investigation.")

async def send_bot_command_log(guild, *, user, command_name, channel=None, status="SUCCESS", error=None, source="prefix", command=None, prefix="$", jump_url=None):
  """Send an audit record, with diagnosis and recovery steps for failures."""
  if guild is None:
    return
  log_channel = guild.get_channel(BOT_COMMAND_LOG_CHANNEL_ID)
  if log_channel is None:
    try:
      log_channel = await bot.fetch_channel(BOT_COMMAND_LOG_CHANNEL_ID)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      return
  colour = _theme_colour("success") if status == "SUCCESS" else _theme_colour("danger")
  embed = discord.Embed(
    title=("✅ Command executed" if status == "SUCCESS" else "❌ Command failed"),
    colour=colour,
    timestamp=discord.utils.utcnow()
  )
  embed.add_field(name="Command", value=f"`{command_name}`", inline=True)
  embed.add_field(name="Status", value=status, inline=True)
  embed.add_field(name="Used by", value=f"{user.mention} (`{user.id}`)", inline=False)
  if channel is not None:
    embed.add_field(name="Channel", value=f"{channel.mention} (`{channel.id}`)", inline=False)
  embed.add_field(name="Type", value=source, inline=True)
  if jump_url:
    embed.add_field(name="Jump to command", value=f"[Open original command]({jump_url})", inline=False)
  if error:
    why, fix = explain_command_failure(error, command=command, prefix=prefix, source=source)
    embed.add_field(name="Why it failed", value=why[:1024], inline=False)
    embed.add_field(name="How to fix it", value=fix[:1024], inline=False)
  embed.set_footer(text="Nebula Manager • Command audit log")
  try:
    # Keep the user's mention inside the embed's Used by field.
    # Embed mentions are display-only and do not send a notification.
    await log_channel.send(
      embed=embed,
      allowed_mentions=discord.AllowedMentions.none(),
    )
  except (discord.Forbidden, discord.HTTPException):
    pass

@bot.event
async def on_message(message):
  if message.guild and not message.author.bot and isinstance(message.author, discord.Member):
    # Enforce blocked-terms filtering BEFORE auto-reactions, autoresponders,
    # sticky reposts, and AFK handling so filtered messages cannot trigger side effects.
    if not has_ultraimmune(message.author) and not message.author.guild_permissions.manage_guild:
      rows = database.db.execute("SELECT kind,phrase FROM blocked_terms WHERE guild_id=?", (message.guild.id,)).fetchall()
      content = message.content.lower()
      blocked = False
      for kind, phrase in rows:
        if (kind == "word" and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", content)) or (kind == "message" and phrase in content):
          blocked = True
          break
      if blocked:
        try:
          await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          pass
        try:
          await message.channel.send(
            f"{message.author.mention}, that word or message is not allowed here.",
            delete_after=5,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
          )
        except (discord.Forbidden, discord.HTTPException):
          pass
        return

    # Auto-react rules only add emoji reactions; they never send text replies.
    react_rows = database.db.execute(
      "SELECT trigger,match_mode,emoji FROM autoreactors WHERE guild_id=?",
      (message.guild.id,)
    ).fetchall()
    content_folded = (message.content or "").casefold()
    for react_trigger, react_mode, react_emoji in react_rows:
      matched = False
      if react_mode == "user":
        # React when the configured user is explicitly mentioned, but skip
        # messages that are replies to a message authored by that user.
        try:
          target_id = int(react_trigger)
          mentions_target = any(mentioned.id == target_id for mentioned in message.mentions)
          replying_to_target = False

          if mentions_target and message.reference:
            referenced_message = message.reference.resolved
            if isinstance(referenced_message, discord.Message):
              replying_to_target = referenced_message.author.id == target_id
            elif message.reference.message_id:
              try:
                referenced_message = await message.channel.fetch_message(message.reference.message_id)
                replying_to_target = referenced_message.author.id == target_id
              except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                # If the referenced message cannot be fetched, retain the
                # explicit-mention behavior rather than silently suppressing it.
                replying_to_target = False

          matched = mentions_target and not replying_to_target
        except (TypeError, ValueError):
          matched = False
      elif react_mode == "word":
        matched = react_trigger in content_folded
      if matched:
        try:
          try:
            emoji_values = json.loads(react_emoji)
            if not isinstance(emoji_values, list):
              emoji_values = [str(react_emoji)]
          except (json.JSONDecodeError, TypeError):
            emoji_values = [str(react_emoji)]
          for reaction_emoji in emoji_values:
            try:
              await message.add_reaction(reaction_emoji)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException, discord.InvalidArgument):
              continue
        except Exception:
          pass

    # Autoresponders run on ordinary messages, never on bot commands.
    prefix_values = await bot.get_prefix(message)
    if isinstance(prefix_values, str):
      prefix_values = [prefix_values]
    matched_cmd_prefix = next((prefix for prefix in prefix_values if message.content.startswith(prefix)), None)
    is_command_message = matched_cmd_prefix is not None
    invoked_word = (
      message.content[len(matched_cmd_prefix):].lstrip().split(maxsplit=1)[0].casefold()
      if is_command_message and message.content[len(matched_cmd_prefix):].strip()
      else ""
    )
    autoresponder_matched = False
    if message.content and not is_command_message:
      ar_rows = database.db.execute(
        "SELECT trigger,reply,match_mode FROM autoresponders WHERE guild_id=? ORDER BY LENGTH(trigger) DESC",
        (message.guild.id,)
      ).fetchall()
      lowered_content = message.content.casefold().strip()
      for trigger, reply, match_mode in ar_rows:
        matched = lowered_content == trigger if match_mode == "exact" else trigger in lowered_content
        if matched:
          autoresponder_matched = True
          try:
            await message.reply(reply, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
          except discord.HTTPException:
            pass
          break

    if invoked_word not in {"sticky", "unsticky", "purge", "purgeuser", "close"}:
      sticky_row = database.db.execute(
        "SELECT content,message_id FROM sticky_messages WHERE guild_id=? AND channel_id=?",
        (message.guild.id, message.channel.id)
      ).fetchone()
      if sticky_row:
        sticky_content, old_sticky_id = sticky_row
        try:
          if old_sticky_id:
            try:
              old_sticky = await message.channel.fetch_message(old_sticky_id)
              await old_sticky.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
              pass
          new_sticky = await message.channel.send(
            sticky_content,
            allowed_mentions=discord.AllowedMentions.none()
          )
          database.db.execute(
            "UPDATE sticky_messages SET message_id=? WHERE guild_id=? AND channel_id=?",
            (new_sticky.id, message.guild.id, message.channel.id)
          )
          database.db.commit()
        except discord.HTTPException:
          pass

    if not is_command_message and not BOT_FORCE_STOPPED:
      from cogs.analytics import _process_activity_xp
      await _process_activity_xp(message)

    if database.db.execute("SELECT 1 FROM tickets WHERE channel_id=? AND guild_id=?",(message.channel.id,message.guild.id)).fetchone():
      database.db.execute("INSERT INTO ticket_activity (channel_id,guild_id,last_activity,alerted) VALUES (?,?,?,0) "
            "ON CONFLICT(channel_id) DO UPDATE SET last_activity=excluded.last_activity,alerted=0",
            (message.channel.id,message.guild.id,time.time()))
      ticket_owner_row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (message.channel.id,)).fetchone()
      _, _, view_role_id, claim_role_id, _, _ = database.ticket_settings(message.guild.id)
      is_ticket_staff = (
          message.author.guild_permissions.manage_channels
          or message.author.guild_permissions.administrator
          or any(role.id in {view_role_id, claim_role_id} for role in message.author.roles if role.id)
      )
      if ticket_owner_row and message.author.id != ticket_owner_row[0] and is_ticket_staff:
        database.db.execute("INSERT INTO ticket_staff_activity(channel_id,user_id,last_activity) VALUES (?,?,?) "
                   "ON CONFLICT(channel_id,user_id) DO UPDATE SET last_activity=excluded.last_activity",
                   (message.channel.id,message.author.id,time.time()))
        database.record_ticket_performance(
          message.guild.id, message.channel.id, message.author.id, "reply",
          message.channel.created_at.timestamp()
        )
      elif ticket_owner_row and message.author.id == ticket_owner_row[0]:
        # Resolve every outstanding reminder for this ticket on the creator's reply.
        database.db.execute(
          "UPDATE ticket_alert_history SET replied_at=?,reply_message_id=? "
          "WHERE channel_id=? AND customer_id=? AND replied_at IS NULL",
          (time.time(), message.id, message.channel.id, message.author.id)
        )

        hold_row = database.db.execute("SELECT staff_id,created_at FROM ticket_hold WHERE channel_id=?", (message.channel.id,)).fetchone()
        if hold_row:
          staff_id, hold_created_at = int(hold_row[0]), float(hold_row[1])
          staff_member = message.guild.get_member(staff_id)
          hold_embed = discord.Embed(
            title="📩  CUSTOMER REPLIED — HOLD RELEASED",
            description=f"The ticket creator has replied in {message.channel.mention}. Your hold notification has been completed.",
            colour=_theme_colour("success"),
            timestamp=message.created_at
          )
          hold_embed.add_field(name="Customer", value=message.author.mention, inline=True)
          hold_embed.add_field(name="Held by", value=f"<@{staff_id}>", inline=True)
          held_seconds = max(0, int(message.created_at.timestamp() - hold_created_at))
          hours, remainder = divmod(held_seconds, 3600)
          minutes, seconds = divmod(remainder, 60)
          duration_parts = []
          if hours:
            duration_parts.append(f"{hours}h")
          if minutes:
            duration_parts.append(f"{minutes}m")
          duration_parts.append(f"{seconds}s")
          hold_duration = " ".join(duration_parts)
          hold_embed.add_field(name="Held since", value=f"<t:{int(hold_created_at)}:R>", inline=True)
          hold_embed.add_field(name="⏱️ Total hold time", value=f"**{hold_duration}**", inline=True)
          reply_preview = message.content[:700] if message.content else "[Message contains an attachment or no text]"
          hold_embed.add_field(name="Customer's message", value=reply_preview, inline=False)
          hold_embed.add_field(name="Open ticket", value=f"[Jump to customer reply]({message.jump_url})", inline=False)
          hold_embed.set_footer(text="Nebula Manager • Ticket Hold System")
          if message.guild.icon:
            hold_embed.set_thumbnail(url=message.guild.icon.url)
          try:
            await message.channel.send(
              content=f"<@{staff_id}>", embed=hold_embed,
              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
            )
            if staff_member:
              await staff_member.send(embed=hold_embed, allowed_mentions=discord.AllowedMentions.none())
          except discord.HTTPException:
            pass
          database.db.execute("DELETE FROM ticket_hold WHERE channel_id=?", (message.channel.id,))
      database.db.commit()
    own_afk = database.db.execute("SELECT 1 FROM afk_status WHERE guild_id=? AND user_id=?",
               (message.guild.id, message.author.id)).fetchone()
    if own_afk:
      database.db.execute("DELETE FROM afk_status WHERE guild_id=? AND user_id=?",
            (message.guild.id, message.author.id))
      database.db.commit()
      try:
        await message.channel.send(f"👋 Welcome back {message.author.mention}! AFK removed.",
                      delete_after=6, allowed_mentions=discord.AllowedMentions(users=True))
      except discord.HTTPException:
        pass
    for mentioned in message.mentions:
      if mentioned.id == message.author.id or mentioned.bot:
        continue
      afk_row = database.db.execute("SELECT reason,since FROM afk_status WHERE guild_id=? AND user_id=?",
                 (message.guild.id, mentioned.id)).fetchone()
      if afk_row:
        afk_reason, afk_since = afk_row
        # Keep the public AFK notice in the channel.
        try:
          await message.channel.send(
            f"💤 {mentioned.display_name} is AFK: {afk_reason} (since <t:{int(afk_since)}:R>).",
            delete_after=8,
            allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
          pass

        # DM the AFK member a notification card for the mention.
        try:
          notification = discord.Embed(
            title="You were pinged while AFK",
            colour=_theme_colour("accent_primary"),
            timestamp=message.created_at
          )
          notification.add_field(name="From", value=str(message.author), inline=False)
          notification.add_field(
            name="Server",
            value=f"{message.guild.name} • `{message.guild.id}`",
            inline=False
          )
          notification.add_field(name="Channel", value=message.channel.mention, inline=True)
          message_text = message.content[:1000] if message.content else "[No text content]"
          if message.attachments:
            attachment_names = ", ".join(item.filename for item in message.attachments[:5])
            message_text += f"\nAttachments: {attachment_names}"
          notification.add_field(name="Message", value=message_text[:1024], inline=False)
          notification.add_field(name="Reason", value=afk_reason[:1000], inline=False)
          notification.add_field(name="Jump to message", value=f"[Open original message]({message.jump_url})", inline=False)
          await mentioned.send(embed=notification)
        except (discord.Forbidden, discord.HTTPException):
          # DMs may be disabled or the bot may be blocked.
          pass

    # AI chat triggers: respond when pinged (@Nebula) or when standalone "Nebula"
    # is said in chat (case-insensitive), only if AI is enabled for this server
    # and the message is not a bot command or autoresponder match.
    if (
      not is_command_message
      and not autoresponder_matched
      and not BOT_FORCE_STOPPED
      and database.ai_is_enabled(message.guild.id, message.channel)
      and bot.user is not None
    ):
      from cogs import ai_assistant as _ai_mod
      is_bot_ping = any(mentioned.id == bot.user.id for mentioned in message.mentions)
      is_nebula_keyword = bool(_ai_mod._NEBULA_KEYWORD_RE.search(message.content or ""))
      if is_bot_ping or is_nebula_keyword:
        cleaned_prompt = re.sub(rf"<@!?{bot.user.id}>", "", message.content or "").strip()
        active_prefix = _ai_mod._get_active_prefix(message.guild.id)
        allow_owner_ping = _ai_mod._is_owner_identity_query(cleaned_prompt)
        reply_allowed_mentions = _ai_mod._build_ai_allowed_mentions(allow_owner_ping=allow_owner_ping)
        has_attachments = bool(getattr(message, "attachments", ()))
        if not cleaned_prompt and not has_attachments:
          try:
            await message.reply(
              f"Hey {message.author.mention}, what can I help you with?",
              allowed_mentions=reply_allowed_mentions,
            )
          except discord.HTTPException:
            pass
        else:
          try:
            async with message.channel.typing():
              reply_context = await _ai_mod._get_referenced_message_text(message)
              image_parts = await _ai_mod._extract_image_parts(message)
              effective_prompt = cleaned_prompt or ("Please describe and analyze the attached image." if image_parts else "")
              if not effective_prompt:
                await message.reply(
                  f"Hey {message.author.mention}, what can I help you with?",
                  allowed_mentions=reply_allowed_mentions,
                )
                return
              chat_ctx = await bot.get_context(message)
              ai_reply = await _ai_mod._run_ai_completion(
                message.guild,
                effective_prompt,
                allow_tools=True,
                ctx=chat_ctx,
                reply_context=reply_context,
                author=message.author,
                channel_id=message.channel.id,
                image_parts=image_parts,
              )
            ai_reply = _ai_mod._normalize_ai_owner_mention(ai_reply, allow_owner_ping)
            chunks = _ai_mod._split_ai_discord_message(ai_reply, first_limit=3650, next_limit=3750)
            footer_base = (
              f"Nebula Manager AI • Part 1/{len(chunks)}"
              if len(chunks) > 1
              else "Nebula Manager • AI Assistant"
            )
            primary_view = _ai_mod.AIResponseLayoutView(
              chunks[0],
              author_id=message.author.id,
              guild_id=message.guild.id,
              channel_id=message.channel.id,
              question=effective_prompt,
              reply_context=reply_context,
              image_parts=image_parts,
              footer_text=footer_base,
              accent_colour=_ai_mod.NEBULA_ACCENT_INT,
              show_actions=True,
            )
            await message.reply(view=primary_view, allowed_mentions=reply_allowed_mentions)
            for idx, extra in enumerate(chunks[1:], start=2):
              extra_view = _ai_mod.AIResponseLayoutView(
                extra,
                footer_text=f"Nebula Manager AI • Part {idx}/{len(chunks)}",
                accent_colour=_ai_mod.NEBULA_ACCENT_INT,
                show_actions=False,
              )
              await message.channel.send(view=extra_view, allowed_mentions=discord.AllowedMentions.none())
          except commands.CommandError as exc:
            try:
              err_view = _ai_mod.AIResponseLayoutView(
                _ai_mod._format_ai_action_error(message.guild, exc),
                accent_colour=_ai_mod.NEBULA_DANGER_INT,
                show_actions=False,
              )
              await message.reply(view=err_view, allowed_mentions=reply_allowed_mentions)
            except discord.HTTPException:
              pass
          except _ai_mod.AIUserFacingError as exc:
            try:
              err_view = _ai_mod.AIResponseLayoutView(
                str(exc),
                accent_colour=_ai_mod.NEBULA_DANGER_INT,
                show_actions=False,
              )
              await message.reply(view=err_view, allowed_mentions=reply_allowed_mentions)
            except discord.HTTPException:
              pass
          except Exception as exc:
            print(f"[AI CHAT TRIGGER ERROR] {type(exc).__name__}: {_ai_mod._sanitize_ai_error_text(str(exc))}")
            try:
              err_view = _ai_mod.AIResponseLayoutView(
                "⚠️ I couldn't get a response from the AI service right now. Please try again in a moment.",
                accent_colour=_ai_mod.NEBULA_DANGER_INT,
                show_actions=False,
              )
              await message.reply(view=err_view, allowed_mentions=reply_allowed_mentions)
            except discord.HTTPException:
              pass

  # Resolve a server-specific shortcut before normal prefix command parsing.
  # The original command is invoked normally, preserving its permission checks and cooldowns.
  if message.guild and not message.author.bot and message.content:
    prefix_values = await bot.get_prefix(message)
    if isinstance(prefix_values, str):
      prefix_values = [prefix_values]
    matched_prefix = next((value for value in prefix_values if message.content.startswith(value)), None)
    if matched_prefix:
      remainder = message.content[len(matched_prefix):]
      parts = remainder.split(maxsplit=1)
      if parts:
        alias_name = parts[0].casefold()
        alias_row = database.db.execute(
          "SELECT target_command FROM custom_command_aliases WHERE guild_id=? AND alias=?",
          (message.guild.id, alias_name)
        ).fetchone()
        if alias_row:
          target_command = bot.get_command(alias_row[0])
          if target_command is not None:
            arguments = f" {parts[1]}" if len(parts) > 1 else ""
            message.content = f"{matched_prefix}{target_command.qualified_name}{arguments}"
  await bot.process_commands(message)

@bot.event
async def on_ready():
  from cogs.ai_assistant import _prewarm_gemini_models
  from cogs.analytics import (
    _send_startup_health_embed,
    auto_backup_worker,
    dashboard_heartbeat_worker,
  )
  from cogs.games import restore_active_polls
  from cogs.moderation import autoreset_worker
  from cogs.shop_orders import ORDER_SUBMISSION_CHANNEL_ID
  from cogs.tickets import ticket_inactivity_worker

  # Recover orders created by earlier DM panels with guild_id=0.
  order_channel = bot.get_channel(ORDER_SUBMISSION_CHANNEL_ID)
  if order_channel is None:
    try:
      order_channel = await bot.fetch_channel(ORDER_SUBMISSION_CHANNEL_ID)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      order_channel = None
  if isinstance(order_channel, discord.TextChannel):
    database.db.execute(
      "UPDATE shop_orders SET guild_id=? WHERE guild_id=0 AND channel_id=?",
      (order_channel.guild.id, order_channel.id),
    )
    database.db.commit()

  if not getattr(bot, "_polls_restored", False):
    await restore_active_polls()
    bot._polls_restored = True

  if not getattr(bot, "_views_registered", False):
    bot.register_persistent_views(include_db_views=False)
    await bot.register_db_persistent_views()
    bot._views_registered = True

  if not hasattr(bot, "_autoreset_task") or bot._autoreset_task.done():
    bot._autoreset_task = asyncio.create_task(autoreset_worker())
  if not hasattr(bot, "_ticket_inactivity_task") or bot._ticket_inactivity_task.done():
    bot._ticket_inactivity_task = asyncio.create_task(ticket_inactivity_worker())
  if not getattr(bot, "_ai_prewarmed", False):
    bot._ai_prewarmed = True
    asyncio.create_task(_prewarm_gemini_models())
  if not hasattr(bot, "_dashboard_heartbeat_task") or bot._dashboard_heartbeat_task.done():
    bot._dashboard_heartbeat_task = asyncio.create_task(dashboard_heartbeat_worker())
  if not hasattr(bot, "_auto_backup_task") or bot._auto_backup_task.done():
    bot._auto_backup_task = asyncio.create_task(auto_backup_worker())
  if not getattr(bot, "_startup_health_sent", False):
    bot._startup_health_sent = True
    asyncio.create_task(_send_startup_health_embed())
  print(f"Logged in as {bot.user} (ID: {bot.user.id})")

def build_command_examples(command, prefix="$"):
  """Create a practical syntax example from a command's required parameters."""
  if command is None:
    return []
  parts = [f"{prefix}{command.qualified_name}"]
  for name, parameter in command.clean_params.items():
    if parameter.default is not parameter.empty:
      continue
    key = name.casefold()
    if any(word in key for word in ("member", "user", "target", "moderator")):
      value = "@Member"
    elif "role" in key:
      value = "@Role"
    elif "channel" in key:
      value = "#channel"
    elif any(word in key for word in ("count", "amount", "number", "limit", "days", "hours")):
      value = "5"
    elif "command" in key:
      value = "ban"
    elif any(word in key for word in ("reason", "message", "text", "content", "item", "query", "note")):
      value = "example text"
    else:
      value = f"<{name.replace('_', ' ')}>"
    parts.append(value)
  return [" ".join(parts)]

@bot.event
async def on_command_error(ctx, error):
  prefix_value = str(ctx.clean_prefix or PREFIX)
  if getattr(ctx, "interaction", None) is not None:
    setattr(ctx.interaction, "_nebula_logged_error", True)
  if not isinstance(error, commands.CommandNotFound) and not _is_anonymous_log_command(ctx.command):
    await send_bot_command_log(
      ctx.guild, user=ctx.author,
      command_name=(ctx.command.qualified_name if ctx.command else str(ctx.invoked_with or "unknown")),
      channel=ctx.channel, status="FAILED", error=error,
      source="slash" if ctx.interaction is not None else "prefix",
      command=ctx.command, prefix=str(ctx.prefix or PREFIX),
      jump_url=(ctx.message.jump_url if ctx.interaction is None and getattr(ctx, "message", None) is not None else None)
    )
  if isinstance(error, commands.CommandNotFound):
    return
  if isinstance(error, HigherRankRoleAttempt):
    row = (
      database.db.execute("SELECT message FROM role_messages WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      if ctx.guild else None
    )
    message = row[0] if row else (
      "You cannot change the roles of someone with an equal or higher role."
    )
    try:
      return await ctx.reply(
        message,
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none()
      )
    except discord.HTTPException:
      return
  if isinstance(error, HigherRankModerationAttempt):
    row = (
      database.db.execute("SELECT message FROM stupid_messages WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      if ctx.guild else None
    )
    message = row[0] if row else (
      "You cannot ban or mute someone with an equal or higher role."
    )
    try:
      return await ctx.reply(message, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
      return
  if isinstance(error, commands.MissingPermissions):
    command_label = f"{prefix_value}{ctx.command.qualified_name}" if ctx.command else f"{prefix_value}{ctx.invoked_with or 'command'}"
    message = f"You can't use **{command_label}** because you aren't authorized to use it."
  elif isinstance(error, commands.BotMissingPermissions):
    message = "I am missing a required Discord permission or role position."
  elif isinstance(error, commands.MissingRequiredArgument):
    message = f"Missing required information: {error.param.name.replace('_', ' ')}."
  elif isinstance(error, commands.BadArgument):
    message = str(error)
  elif isinstance(error, commands.CheckFailure):
    command_label = f"{prefix_value}{ctx.command.qualified_name}" if ctx.command else f"{prefix_value}{ctx.invoked_with or 'command'}"
    message = f"You can't use **{command_label}** because you aren't authorized to use it."
  elif isinstance(error, commands.CommandOnCooldown):
    message = "Please wait before using this command again."
  else:
    print(f"Command error: {repr(error)}")
    original_error = getattr(error, "original", error)
    message = str(original_error).strip()[:1000] or "An unexpected error occurred while running this command."
    cmd_label = f"{prefix_value}{ctx.command.qualified_name}" if ctx.command else f"{prefix_value}{ctx.invoked_with or 'command'}"
    await _send_owner_error_alert(
      cmd_label,
      original_error,
      guild=ctx.guild,
      channel=ctx.channel,
      user=ctx.author,
      source="prefix",
    )

  # Show a consistent, readable usage card for every prefix-command error.
  command = ctx.command
  if command is not None:
    usage_parts = [f"{prefix_value}{command.qualified_name}"]
    for param_name, param in command.clean_params.items():
      required = param.default is param.empty
      label = param_name.replace('_', ' ')
      usage_parts.append(f"<{label}>" if required else f"[{label}]")
    usage = " ".join(usage_parts)
    description = (command.help or command.brief or command.short_doc or "Follow the usage format below to run this command correctly.").strip()
  else:
    usage = f"{prefix_value}{ctx.invoked_with or 'command'}"
    description = "Check the command name and try again."

  permission_denied = isinstance(error, (commands.MissingPermissions, commands.BotMissingPermissions, commands.CheckFailure))
  embed = discord.Embed(
    title="⛔ Permission Denied" if permission_denied else "❌ Invalid Command Usage",
    description="You aren't authorized to use this command." if permission_denied else message,
    colour=_theme_colour("danger")
  )
  embed.add_field(name="⚠️ Reason", value=f"> {message[:1000]}", inline=False)
  embed.add_field(name="⌨️ Correct Usage", value=f"```{usage[:900]}```", inline=False)
  examples = build_command_examples(command, prefix_value)
  if not examples:
    examples = [usage]
  embed.add_field(name="💡 Example", value=f"```{examples[0][:900]}```", inline=False)
  embed.set_footer(text="Nebula Manager • Safe & Trusted Moderation")
  if bot.user:
    embed.set_author(name=bot.user.name, icon_url=bot.user.display_avatar.url)
  try:
    if ctx.interaction is not None:
      await ctx.send(embed=embed, ephemeral=True)
    else:
      await ctx.reply(embed=embed, mention_author=False)
  except discord.HTTPException:
    try:
      await ctx.send(embed=embed)
    except discord.HTTPException:
      pass

ERROR_ALERT_DEFAULT_OWNER_ID = int((os.getenv("ERROR_ALERT_OWNER_ID") or "1390380473913573426").strip() or "1390380473913573426")

ERROR_ALERT_COOLDOWN_SECONDS = 60

_error_alert_last_sent: dict[tuple[str, str], float] = {}

async def _send_owner_error_alert(
  command_name: str,
  error: BaseException,
  *,
  guild: Optional[discord.Guild] = None,
  channel=None,
  user=None,
  source: str = "prefix",
) -> None:
  """DM the Main Owner (and log channel for prefix errors) on unexpected command bugs/errors only."""
  enabled, owner_id = database._get_error_alert_settings()
  if not enabled:
    return
  err_type = type(error).__name__
  now = time.time()
  cooldown_key = (str(command_name), err_type)
  if now - _error_alert_last_sent.get(cooldown_key, 0.0) < ERROR_ALERT_COOLDOWN_SECONDS:
    return
  _error_alert_last_sent[cooldown_key] = now

  raw_msg = str(error).strip() or "No error message provided."
  try:
    from cogs.ai_assistant import _sanitize_ai_error_text
    safe_msg = _sanitize_ai_error_text(raw_msg)
  except Exception:
    safe_msg = raw_msg
  safe_msg = safe_msg[:1000]

  embed = discord.Embed(
    title="🚨 Command Bug / Error Alert",
    colour=_theme_colour("danger"),
    timestamp=discord.utils.utcnow(),
  )
  embed.add_field(name="⌨️ Command", value=f"`{str(command_name)[:100]}` ({source})", inline=True)
  embed.add_field(name="❗ Error Type", value=f"`{err_type}`", inline=True)
  if guild is not None:
    embed.add_field(name="🌐 Server", value=f"{guild.name} (`{guild.id}`)", inline=False)
  if channel is not None:
    ch_text = getattr(channel, "mention", None) or f"`#{getattr(channel, 'name', 'unknown')}`"
    embed.add_field(name="📍 Channel", value=str(ch_text)[:120], inline=True)
  if user is not None:
    embed.add_field(name="👤 User", value=f"{user} (`{getattr(user, 'id', '?')}`)", inline=True)
  embed.add_field(name="📝 Details", value=f"```{safe_msg[:950]}```", inline=False)
  embed.set_footer(text="Nebula Manager • Error Alerts • Turn off with $erroralertoff")

  try:
    owner_user = bot.get_user(owner_id)
    if owner_user is None:
      owner_user = await bot.fetch_user(owner_id)
    if owner_user is not None:
      await owner_user.send(embed=embed)
  except (discord.Forbidden, discord.NotFound, discord.HTTPException):
    pass

  if source == "prefix" and BOT_COMMAND_LOG_CHANNEL_ID:
    log_ch = bot.get_channel(BOT_COMMAND_LOG_CHANNEL_ID)
    if isinstance(log_ch, discord.TextChannel):
      try:
        await log_ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
      except discord.HTTPException:
        pass

@bot.command(name="erroralert", help="Show whether owner DM bug/error alerts are ON or OFF.")
@commands.guild_only()
async def error_alert_status(ctx):
  await ensure_main_owner(ctx)
  enabled, owner_id = database._get_error_alert_settings()
  embed = discord.Embed(
    title="🚨 Error & Bug DM Alerts",
    colour=_theme_colour("success") if enabled else _theme_colour("muted"),
  )
  embed.add_field(name="Status", value="🟢 **ON**" if enabled else "⚪ **OFF**", inline=True)
  embed.add_field(name="Alert Recipient", value=f"<@{owner_id}> (`{owner_id}`)", inline=True)
  embed.add_field(name="Anti-Spam Cooldown", value=f"`{ERROR_ALERT_COOLDOWN_SECONDS}s` per command/error", inline=True)
  embed.set_footer(text="Use $erroralerton or $erroralertoff • Only real bugs/errors trigger alerts")
  await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions.none())

@bot.command(name="erroralerton", help="Turn ON owner DM alerts for command bugs/errors.")
@commands.guild_only()
async def error_alert_on(ctx):
  await ensure_main_owner(ctx)
  database._set_error_alert_enabled(True)
  await ctx.reply("🟢 **Error & bug DM alerts are now ON.** You'll only be alerted for real command errors/bugs (not typos, cooldowns, or permission denials).")

@bot.command(name="erroralertoff", help="Turn OFF owner DM alerts for command bugs/errors.")
@commands.guild_only()
async def error_alert_off(ctx):
  await ensure_main_owner(ctx)
  database._set_error_alert_enabled(False)
  await ctx.reply("⚪ **Error & bug DM alerts are now OFF.**")

def _is_bot_owner_id(user_id: int) -> bool:
  return int(user_id) == ERROR_ALERT_DEFAULT_OWNER_ID

@bot.command(name="servers", aliases=["guilds"], help="Owner only: list every server the bot is currently in.")
async def list_bot_servers(ctx):
  if not _is_bot_owner_id(ctx.author.id):
    return await ctx.reply("⛔ Only the bot owner can view the server list.", mention_author=False)
  guilds = sorted(bot.guilds, key=lambda g: (getattr(g, "member_count", 0) or 0), reverse=True)
  if not guilds:
    return await ctx.reply("The bot is not in any servers.")
  lines = []
  for g in guilds:
    me = g.me or g.get_member(bot.user.id) if getattr(bot, "user", None) else None
    can_inv = bool(me and (me.guild_permissions.manage_guild or any(ch.permissions_for(me).create_instant_invite for ch in getattr(g, "text_channels", ()))))
    inv_flag = "✅ invite ok" if can_inv else "❌ no invite perm"
    joined = f"<t:{int(me.joined_at.timestamp())}:R>" if (me and getattr(me, "joined_at", None)) else "unknown"
    lines.append(
      f"• **{g.name}** (`{g.id}`)\n"
      f"  Members: `{getattr(g, 'member_count', '?')}` • Owner: `<@{g.owner_id}>` (`{g.owner_id}`) • Joined: {joined} • {inv_flag}"
    )
  embed = discord.Embed(
    title=f"🌐 Nebula Manager Servers ({len(guilds)})",
    description="\n\n".join(lines)[:4000],
    colour=_theme_colour("accent_primary"),
    timestamp=discord.utils.utcnow(),
  )
  embed.set_footer(text="Use $serverinvite <id> (DMs you link if permitted) or $leaveserver <id>")
  await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions.none())

@bot.command(name="serverinvite", help="Owner only: DM a temporary 1-use invite link for a server if permitted.")
async def server_invite(ctx, server_id: int):
  if not _is_bot_owner_id(ctx.author.id):
    return await ctx.reply("⛔ Only the bot owner can use this command.", mention_author=False)
  guild = bot.get_guild(server_id)
  if guild is None:
    return await ctx.reply(f"❌ I am not in server `{server_id}`.")
  me = guild.me or (guild.get_member(bot.user.id) if getattr(bot, "user", None) else None)
  invite_url = None
  if me and me.guild_permissions.manage_guild:
    try:
      existing = await guild.invites()
      if existing:
        invite_url = existing[0].url
    except (discord.Forbidden, discord.HTTPException):
      pass
  if invite_url is None and me:
    for ch in getattr(guild, "text_channels", ()):
      if ch.permissions_for(me).create_instant_invite:
        try:
          inv = await ch.create_invite(max_age=600, max_uses=1, unique=True, reason="Bot owner verification")
          invite_url = inv.url
          break
        except (discord.Forbidden, discord.HTTPException):
          continue
  if not invite_url:
    return await ctx.reply(f"⚠️ I don't have **Create Instant Invite** or **Manage Server** permission in **{guild.name}** (`{guild.id}`).")
  try:
    await ctx.author.send(f"🔗 Invite link for **{guild.name}** (`{guild.id}`):\n{invite_url}")
    await ctx.reply(f"✅ Sent the invite link for **{guild.name}** to your DMs.")
  except (discord.Forbidden, discord.HTTPException):
    await ctx.reply("⚠️ Couldn't DM you the link (your DMs may be closed). Keeping it out of public chat for safety.")

@bot.command(name="leaveserver", help="Owner only: make the bot leave a server by ID.")
async def leave_server(ctx, server_id: int):
  if not _is_bot_owner_id(ctx.author.id):
    return await ctx.reply("⛔ Only the bot owner can use this command.", mention_author=False)
  guild = bot.get_guild(server_id)
  if guild is None:
    return await ctx.reply(f"❌ I am not in server `{server_id}`.")
  name = guild.name
  await guild.leave()
  await ctx.reply(f"✅ Left server **{name}** (`{server_id}`).")

@bot.event
async def on_guild_join(guild: discord.Guild):
  """Alert the bot owner via DM whenever the bot is added to a new server."""
  _, owner_id = database._get_error_alert_settings()
  inviter_text = "Unknown (no View Audit Log permission)"
  me = guild.me or (guild.get_member(bot.user.id) if getattr(bot, "user", None) else None)
  if me and me.guild_permissions.view_audit_log:
    try:
      async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.bot_add):
        target_id = getattr(entry.target, "id", None)
        if getattr(bot, "user", None) and target_id == bot.user.id and entry.user is not None:
          inviter_text = f"{entry.user.mention} (`{entry.user.id}`)"
          break
      else:
        inviter_text = "Unknown (not found in recent audit log)"
    except (discord.Forbidden, discord.HTTPException):
      inviter_text = "Unknown (audit log unavailable)"

  embed = discord.Embed(
    title="🚨 Bot Added to a New Server!",
    colour=_theme_colour("warning"),
    timestamp=discord.utils.utcnow(),
  )
  embed.add_field(name="🌐 Server", value=f"**{guild.name}** (`{guild.id}`)", inline=False)
  embed.add_field(name="👥 Members", value=f"`{getattr(guild, 'member_count', '?')}`", inline=True)
  embed.add_field(name="👑 Server Owner", value=f"<@{guild.owner_id}> (`{guild.owner_id}`)", inline=True)
  embed.add_field(name="📨 Invited By", value=inviter_text, inline=False)
  embed.add_field(
    name="🛡️ Actions",
    value=f"`$serverinvite {guild.id}` (get invite if permitted)\n`$leaveserver {guild.id}` (remove bot)",
    inline=False,
  )
  embed.set_footer(text="Turn off 'Public Bot' in Discord Developer Portal to block random invites")
  try:
    owner_user = bot.get_user(owner_id) or await bot.fetch_user(owner_id)
    if owner_user is not None:
      await owner_user.send(embed=embed)
  except (discord.Forbidden, discord.NotFound, discord.HTTPException):
    pass

@bot.tree.error
async def log_slash_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
  command_name = interaction.command.qualified_name if interaction.command else "unknown slash command"
  if not getattr(interaction, "_nebula_logged_error", False) and not _is_anonymous_log_command(interaction.command):
    await send_bot_command_log(
      interaction.guild, user=interaction.user, command_name=f"/{command_name}",
      channel=interaction.channel, status="FAILED", error=error, source="slash",
      command=interaction.command
    )

  # Give the caller a private, clear response when a slash command is blocked
  # by Discord permissions or one of the bot's role/access checks.
  original = getattr(error, "original", error)
  permission_error = isinstance(
    original,
    (discord.app_commands.MissingPermissions, discord.app_commands.CheckFailure)
  )
  if BOT_FORCE_STOPPED and not (
    interaction.guild is not None
    and isinstance(interaction.user, discord.Member)
    and is_main_owner(interaction.user)
  ):
    if not interaction.response.is_done():
      try:
        await interaction.response.send_message("🛑 Nebula Manager command access is currently paused.", ephemeral=True)
      except discord.HTTPException:
        pass
    return

  if permission_error:
    embed = discord.Embed(
      title="⛔ Permission Denied",
      description=f"You can't use **/{command_name}** because you aren't authorized to use it.",
      colour=_theme_colour("danger")
    )
    try:
      if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
      else:
        await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
      pass
    return

  print(f"[SLASH ERROR] /{command_name}: {type(original).__name__}: {original}")
  if not isinstance(original, (discord.app_commands.CommandOnCooldown, discord.app_commands.TransformerError, commands.UserInputError)):
    await _send_owner_error_alert(
      f"/{command_name}",
      original,
      guild=interaction.guild,
      channel=interaction.channel,
      user=interaction.user,
      source="slash",
    )
  if not interaction.response.is_done():
    try:
      await interaction.response.send_message(
        "⚠️ Something went wrong while running this command. Please try again.",
        ephemeral=True,
      )
    except discord.HTTPException:
      pass

BOT_FORCE_STOPPED = False

async def _tree_interaction_check(interaction: discord.Interaction) -> bool:
  is_owner = (
    interaction.guild is not None
    and isinstance(interaction.user, discord.Member)
    and is_main_owner(interaction.user)
  )
  if not BOT_FORCE_STOPPED or is_owner:
    return True

  message = "🛑 Nebula Manager command access is currently paused."
  try:
    if not interaction.response.is_done():
      await interaction.response.send_message(message, ephemeral=True)
    else:
      await interaction.followup.send(message, ephemeral=True)
  except discord.HTTPException:
    pass
  return False

@bot.check
async def respect_force_stop(ctx):
  if not BOT_FORCE_STOPPED:
    return True
  if ctx.guild is None or not isinstance(ctx.author, discord.Member):
    return False
  return is_main_owner(ctx.author)

@bot.command(name="forcestop")
@commands.guild_only()
async def force_stop_commands(ctx):
  if not is_main_owner(ctx.author):
    ctx._nebula_denied = True
    return await ctx.reply("⛔ Only the Main Owner can use this command.", mention_author=False)
  global BOT_FORCE_STOPPED
  BOT_FORCE_STOPPED = True
  await ctx.reply("🛑 Nebula Manager command access is now paused. Use `$forceon` or `$botstart` to resume.")

@bot.command(name="forceon", aliases=["botstart"])
@commands.guild_only()
async def force_on_commands(ctx):
  if not is_main_owner(ctx.author):
    ctx._nebula_denied = True
    return await ctx.reply("⛔ Only the Main Owner can use this command.", mention_author=False)
  global BOT_FORCE_STOPPED
  BOT_FORCE_STOPPED = False
  await ctx.reply("✅ Nebula Manager command access has been restored.")


bot.tree.interaction_check = _tree_interaction_check


def ensure_cogs_loaded_sync() -> None:
    """Load all 7 Cogs synchronously when imported outside an active event loop (tests/tooling)."""
    missing = [ext for ext in bot.COG_EXTENSIONS if ext not in bot.extensions]
    if not missing:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(bot.setup_hook())


def run_bot(token: Optional[str] = None) -> None:
    resolved_token = token if token is not None else os.getenv("DISCORD_TOKEN")
    if not resolved_token:
        raise RuntimeError("Set the DISCORD_TOKEN environment variable before starting the bot.")
    bot.run(resolved_token)
    if not getattr(bot, "_setup_hook_ran", False):
        ensure_cogs_loaded_sync()


if __name__ == "__main__":
    run_bot()
