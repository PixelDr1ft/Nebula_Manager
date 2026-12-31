"""Moderation, permissions, vacation roles, snipes, reminders, welcome cards, and reaction roles."""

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
try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
except ImportError:
    Image = ImageDraw = ImageFont = ImageFilter = None
import bot as bot_core
from bot import (
    DEFAULT_WELCOME_ROLE_ID, LegacyEmbedPager, MAIN_OWNER_ROLE_ID, OWNER_ID, PREFIX,
    SPAM_INTERVAL, SPAM_OWNER_LIMIT, SPAM_STAFF_LIMIT, STAFF_IDS,
    STAFF_MUTE_TEMP_STRIP_ROLE_IDS, VAC_MEMBER_ROLE_ID, _is_anonymous_log_command,
    _reply_ai_writer_error, _send_say_style_message, bot, bot_can_manage_roles,
    can_role_use_command, command_default_permission, ensure_main_owner, ensure_mod,
    get_role, has_ultraimmune, hierarchy_check, is_main_owner, is_manager,
    is_owner_or_staff, parse_duration, parse_interval, send_action_log,
)

async def _apply_member_mute(
  ctx: commands.Context,
  member: discord.Member,
  delta: timedelta,
  duration_text: str,
  reason: str,
) -> datetime:
  """Temporarily remove configured held roles, apply timeout, then immediately restore only those old roles."""
  if delta > timedelta(days=28):
    raise commands.BadArgument("Timeout duration cannot exceed 28 days.")
  until = discord.utils.utcnow() + delta

  bot_member = getattr(ctx.guild, "me", None)
  bot_top_role = getattr(bot_member, "top_role", None)
  matched_roles = [
    r for r in getattr(member, "roles", ())
    if r.id in STAFF_MUTE_TEMP_STRIP_ROLE_IDS and not r.is_default() and not r.managed
  ]
  if matched_roles and not (is_main_owner(ctx.author) or ctx.author.guild_permissions.administrator):
    raise commands.MissingPermissions(["administrator"])
  for role in matched_roles:
    if bot_top_role is not None and role >= bot_top_role:
      raise commands.BadArgument(
        f"My highest role must be above {role.mention} to temporarily remove it before muting."
      )

  if matched_roles:
    await member.remove_roles(*matched_roles, reason=f"Mute compatibility removal by {ctx.author}: {reason}")

  timeout_succeeded = False
  try:
    await member.timeout(delta, reason=f"{ctx.author}: {reason}")
    timeout_succeeded = True
  except (discord.Forbidden, discord.HTTPException) as exc:
    raise commands.BadArgument(
      "I couldn't timeout that member. Make sure my highest role is above their roles and they do not hold another Administrator role."
    ) from exc
  finally:
    if matched_roles:
      restored = False
      for _ in range(2):
        try:
          await member.add_roles(
            *matched_roles,
            reason="Restoring old roles after muting" if timeout_succeeded else "Rollback after failed timeout",
          )
          restored = True
          break
        except (discord.Forbidden, discord.HTTPException) as exc:
          print(f"[MUTE ROLE RESTORE RETRY] {member.id}: {exc}")
          await asyncio.sleep(0.5)
      if not restored:
        print(f"[MUTE ROLE RESTORE FAILED] member={member.id} roles={[r.id for r in matched_roles]}")

  try:
    await member.send(f"🔇 You were timed out in **{ctx.guild.name}** for `{duration_text}`. Reason: {reason}")
  except (discord.Forbidden, discord.HTTPException):
    pass

  log_details = f"**Duration:** {duration_text}\n**Reason:** {reason}\n**Ends:** <t:{int(until.timestamp())}:F>"
  await send_action_log(
    ctx.guild,
    "moderation_channel_id",
    "🔇 Member Muted",
    ctx.author,
    member,
    log_details,
    _theme_colour("warning"),
  )
  return until

async def _delete_messages_safely(channel, messages, *, reason: Optional[str] = None) -> tuple[int, int]:
  """Delete messages while respecting Discord's 100-message and 14-day bulk-delete limits."""
  if not messages:
    return 0, 0
  cutoff = discord.utils.utcnow() - timedelta(days=13, hours=23)
  recent = [m for m in messages if m.created_at and m.created_at > cutoff]
  older = [m for m in messages if not m.created_at or m.created_at <= cutoff]
  deleted_count = 0
  failed_count = 0

  for i in range(0, len(recent), 100):
    batch = recent[i:i + 100]
    if len(batch) == 1:
      try:
        await batch[0].delete()
        deleted_count += 1
      except discord.NotFound:
        pass
      except (discord.Forbidden, discord.HTTPException):
        failed_count += 1
      continue
    try:
      await channel.delete_messages(batch, reason=reason)
      deleted_count += len(batch)
    except discord.HTTPException:
      for msg in batch:
        try:
          await msg.delete()
          deleted_count += 1
        except discord.NotFound:
          pass
        except (discord.Forbidden, discord.HTTPException):
          failed_count += 1

  for idx, msg in enumerate(older):
    try:
      await msg.delete()
      deleted_count += 1
    except discord.NotFound:
      pass
    except (discord.Forbidden, discord.HTTPException):
      failed_count += 1
    if idx + 1 < len(older):
      await asyncio.sleep(0.15)

  return deleted_count, failed_count

async def set_channel_lock(ctx, locked: bool, hidden: bool = False):
  await ensure_mod(ctx, "manage_channels")
  overwrite = ctx.channel.overwrites_for(ctx.guild.default_role)
  if hidden:
    overwrite.view_channel = not locked
  else:
    overwrite.send_messages = not locked
  await ctx.channel.set_permissions(ctx.guild.default_role, overwrite=overwrite)
  await ctx.reply("🔒 Channel updated." if locked else "🔓 Channel updated.")

def valid_command_name(name: str):
  command = bot.get_command(name.lower().lstrip("$"))
  if command is None:
    raise commands.BadArgument("Unknown command. Use `$help` to see command names.")
  return command

async def send_role_command_list(ctx, role, command_names, title="Commands available"):
  # Render the command list as an embed and paginate safely if it is long.
  lines = [f"• **`{str(name).strip().lstrip('$=!')}`**" for name in command_names] or ["None"]
  pages, current, current_len = [], [], 0
  for line in lines:
    if current and current_len + len(line) + 1 > 3500:
      pages.append(current)
      current, current_len = [], 0
    current.append(line)
    current_len += len(line) + 1
  if current:
    pages.append(current)

  embeds = []
  for index, page_lines in enumerate(pages, 1):
    embed = discord.Embed(
      title=f"🔐 {title}",
      description=f"**Role:** {role.mention}\n\n" + "\n".join(page_lines),
      colour=_theme_colour("accent_primary")
    )
    embed.set_footer(text=f"{len(command_names)} commands • Page {index}/{len(pages)}")
    embeds.append(embed)
  view = LegacyEmbedPager(ctx.author.id, embeds) if len(embeds) > 1 else None
  await ctx.reply(embed=embeds[0], view=view, mention_author=False)

async def require_guild_owner(ctx: commands.Context):
  if ctx.guild is None:
    raise commands.NoPrivateMessage()
  if ctx.author.id != ctx.guild.owner_id:
    raise commands.CheckFailure("Only the server owner can use this command.")
  if not ctx.guild.me.guild_permissions.manage_roles:
    raise commands.BotMissingPermissions(["manage_roles"])

_spam_stop = {}  # channel_id -> asyncio.Event

def _extract_suggestion_text_and_image(ctx, suggestion: str) -> tuple[str, Optional[str]]:
  text = (suggestion or "").strip()
  if len(text) < 8:
    raise commands.BadArgument("Please provide a little more detail (at least 8 characters).")
  image_url = None
  attachment = None
  if getattr(ctx, "message", None) and ctx.message.attachments:
    attachment = next((a for a in ctx.message.attachments
                       if (a.content_type and a.content_type.startswith("image/"))
                       or a.filename.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))), None)
  if attachment:
    image_url = attachment.url
  else:
    urls = re.findall(r"https?://\S+", text)
    for url in urls:
      clean_url = url.rstrip(".,)>]")
      if re.search(r"\.(?:png|jpe?g|gif|webp)(?:\?.*)?$", clean_url, re.IGNORECASE):
        image_url = clean_url
        text = text.replace(url, "").strip()
        break
  if len(text) < 8:
    raise commands.BadArgument("Please include at least 8 characters of suggestion text.")
  return text, image_url

async def _post_suggestion_embed(ctx, *, title: str, description: str, image_url: Optional[str] = None) -> None:
  embed = discord.Embed(title=title[:250], description=description[:3500], colour=_theme_colour("accent_primary"))
  embed.add_field(name="Suggested by", value=ctx.author.mention, inline=True)
  embed.add_field(name="Channel", value=ctx.channel.mention, inline=True)
  embed.timestamp = datetime.now(timezone.utc)
  if image_url:
    embed.set_image(url=image_url)
  embed.set_footer(text=f"Suggestion ID: {ctx.message.id if getattr(ctx, 'message', None) else 'Slash command'}")

  target_channel = ctx.channel
  setting = database.db.execute(
    "SELECT channel_id FROM suggestion_settings WHERE guild_id=?", (ctx.guild.id,)
  ).fetchone()
  if setting and setting[0]:
    target_channel = ctx.guild.get_channel(int(setting[0]))
    if target_channel is None:
      try:
        target_channel = await ctx.guild.fetch_channel(int(setting[0]))
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        target_channel = None
    if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
      await ctx.reply(
        "❌ The configured suggestion channel is unavailable. Ask an administrator to run `$suggestchannel #channel` again.",
        mention_author=False
      )
      return

  try:
    posted = await target_channel.send(embed=embed)
  except discord.Forbidden:
    await ctx.reply(
      f"❌ I don't have permission to send suggestions in {target_channel.mention}.",
      mention_author=False
    )
    return
  except discord.HTTPException:
    await ctx.reply("❌ Discord couldn't post your suggestion. Please try again.", mention_author=False)
    return
  for emoji in ("👍", "👎"):
    try:
      await posted.add_reaction(emoji)
    except discord.HTTPException:
      pass
  await ctx.reply(f"✅ Your suggestion has been posted in {target_channel.mention}.", mention_author=False)

async def reset_text_channel(channel: discord.TextChannel, actor=None, send_notice=True):
  guild = channel.guild
  old_name = channel.name
  overwrites = channel.overwrites
  category = channel.category
  position = channel.position
  topic = channel.topic
  slowmode = channel.slowmode_delay
  nsfw = channel.nsfw
  reason = f"Channel reset by {actor}" if actor else "Scheduled automatic channel reset"
  new_channel = await guild.create_text_channel(
    name=old_name, overwrites=overwrites, category=category, topic=topic,
    slowmode_delay=slowmode, nsfw=nsfw, reason=reason
  )
  try:
    await new_channel.edit(position=position)
    await channel.delete(reason=reason)
  except Exception:
    try:
      await new_channel.delete(reason="Rollback duplicate channel after failed autoreset deletion")
    except discord.HTTPException:
      pass
    raise
  if send_notice:
    embed = discord.Embed(
      title="Channel Refreshed",
      description="This channel was just wiped by **Nebula Manager**. Clean slate!",
      color=_theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow()
    )
    await new_channel.send(embed=embed)
  return new_channel

pending_channel_deletions: dict[int, asyncio.Task] = {}

class ChannelDeleteCountdownView(discord.ui.View):
  """Cancellable 5-second countdown button view for $dlt."""

  def __init__(self, channel_id: int, author_id: int):
    super().__init__(timeout=10)
    self.channel_id = int(channel_id)
    self.author_id = int(author_id)

  @discord.ui.button(label="Cancel Deletion", style=discord.ButtonStyle.secondary, emoji="↩️")
  async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
    user = interaction.user
    allowed = user.id == self.author_id or (
      isinstance(user, discord.Member)
      and (is_manager(user) or user.guild_permissions.manage_channels)
    )
    if not allowed:
      return await interaction.response.send_message(
        "⛔ Only the person who ran `$dlt` or a manager with Manage Channels can cancel deletion.",
        ephemeral=True,
      )
    task = pending_channel_deletions.pop(self.channel_id, None)
    if not task or task.done():
      return await interaction.response.send_message(
        "This channel deletion is already finished or cancelled.",
        ephemeral=True,
      )
    task.cancel()
    await interaction.response.edit_message(
      embed=discord.Embed(
        title="✅ Channel Deletion Cancelled",
        description=f"Channel (`{self.channel_id}`) was **not** deleted.",
        colour=_theme_colour("success"),
        timestamp=discord.utils.utcnow(),
      ),
      view=None,
    )

async def autoreset_worker():
  await bot.wait_until_ready()
  last_cache_prune = 0.0
  while not bot.is_closed():
    try:
      now = time.time()
      rows = database.db.execute(
        "SELECT guild_id, channel_id, interval_seconds FROM autoresets WHERE next_run<=?",
        (now,)
      ).fetchall()
      for guild_id, channel_id, interval_seconds in rows:
        guild = bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        if isinstance(channel, discord.TextChannel):
          try:
            new_channel = await reset_text_channel(channel)
            database.db.execute("UPDATE autoresets SET channel_id=?, next_run=? WHERE guild_id=? AND channel_id=?",
                  (new_channel.id, time.time()+interval_seconds, guild_id, channel_id))
          except Exception as exc:
            print(f"Autoreset failed for {channel_id}: {exc}")
            database.db.execute("UPDATE autoresets SET next_run=? WHERE guild_id=? AND channel_id=?",
                  (time.time()+interval_seconds, guild_id, channel_id))
        else:
          database.db.execute("DELETE FROM autoresets WHERE guild_id=? AND channel_id=?", (guild_id, channel_id))
        database.db.commit()

      due_bans = database.db.execute("SELECT guild_id,user_id FROM tempbans WHERE unban_at<=?", (now,)).fetchall()
      for guild_id, user_id in due_bans:
        guild = bot.get_guild(guild_id)
        if guild:
          try:
            await guild.unban(discord.Object(id=user_id), reason="Temporary ban expired")
          except discord.NotFound:
            pass
          except discord.HTTPException as exc:
            print(f"Temporary unban failed for {user_id}: {exc}")
        database.db.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (guild_id, user_id))
        database.db.commit()

      due_reminders = database.db.execute("SELECT id,user_id,channel_id,message,confirm_message_id FROM reminders WHERE remind_at<=?", (now,)).fetchall()
      for reminder_id, user_id, channel_id, message, confirm_message_id in due_reminders:
        rem_embed = discord.Embed(
          title=f"⏰ Reminder #{reminder_id}",
          description=str(message)[:3900],
          colour=_theme_colour("accent_primary"),
          timestamp=discord.utils.utcnow(),
        )
        rem_embed.set_footer(text="Nebula Manager • Reminder")
        channel = bot.get_channel(channel_id)
        if channel:
          try:
            await channel.send(
              content=f"<@{user_id}>",
              embed=rem_embed,
              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
          except discord.HTTPException:
            pass
        # Also deliver reminder directly in the user's DM.
        dm_sent = False
        try:
          target_user = bot.get_user(int(user_id))
          if target_user is None:
            target_user = await bot.fetch_user(int(user_id))
          if target_user is not None:
            dm_embed = rem_embed.copy()
            if channel is not None and getattr(channel, "mention", None):
              dm_embed.add_field(name="📍 Channel", value=channel.mention, inline=True)
            await target_user.send(embed=dm_embed)
            dm_sent = True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
          pass
        # Update the original confirmation message to mark the reminder as done.
        if channel is not None and confirm_message_id:
          try:
            confirm_msg = await channel.fetch_message(int(confirm_message_id))
            delivery_note = "here and via DM" if dm_sent else "here (DMs closed)"
            await confirm_msg.edit(
              content=f"✅ Reminder **#{reminder_id}** done! Notified you {delivery_note}.",
              allowed_mentions=discord.AllowedMentions.none(),
            )
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        database.db.execute("DELETE FROM reminders WHERE id=?", (reminder_id,))
        database.db.commit()
      due_roles = database.db.execute(
        "SELECT guild_id,user_id,role_id FROM temporary_roles WHERE remove_at<=?",
        (now,)
      ).fetchall()
      for guild_id, user_id, role_id in due_roles:
        guild = bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if guild and member is None:
          try:
            member = await guild.fetch_member(user_id)
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            member = None
        role = guild.get_role(role_id) if guild else None
        if member and role:
          try:
            await member.remove_roles(role, reason="Temporary role expired")
          except discord.HTTPException as exc:
            print(f"Temporary role removal failed for {user_id}/{role_id}: {exc}")
        database.db.execute(
          "DELETE FROM temporary_roles WHERE guild_id=? AND user_id=? AND role_id=?",
          (guild_id, user_id, role_id)
        )
        database.db.commit()

      due_giveaways = database.db.execute(
        "SELECT id FROM giveaways WHERE ended=0 AND ends_at<=?",
        (now,)
      ).fetchall()
      for (giveaway_id,) in due_giveaways:
        try:
          from cogs.games import finish_giveaway
          await finish_giveaway(giveaway_id)
        except Exception as exc:
          print(f"Giveaway #{giveaway_id} ending failed: {exc}")

      if now - last_cache_prune >= 3600:
        last_cache_prune = now
        database.db.execute("DELETE FROM edited_message_cache WHERE edited_at < ?", (now - 30 * 86400,))
        database.db.commit()
    except Exception as exc:
      print(f"[AUTORESET WORKER ERROR] {type(exc).__name__}: {exc}")

    await asyncio.sleep(20)

class ModListPagerView(discord.ui.View):
  """Reusable paginated embed view for $bans and $muted."""

  def __init__(self, author_id: int, title: str, empty_text: str, loader, *, per_page: int = 10, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.title = title
    self.empty_text = empty_text
    self.loader = loader
    self.items: list[str] = []
    self.per_page = per_page
    self.page = 1
    self.message = None

  def _build_embed(self) -> discord.Embed:
    total_pages = max(1, (len(self.items) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(self.page, total_pages))
    start = (self.page - 1) * self.per_page
    chunk = self.items[start:start + self.per_page]
    desc = "\n".join(chunk)[:4000] if chunk else self.empty_text
    embed = discord.Embed(
      title=self.title,
      description=desc,
      colour=_theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Page {self.page}/{total_pages} • {len(self.items)} total")
    return embed

  def _sync_buttons(self) -> None:
    total_pages = max(1, (len(self.items) + self.per_page - 1) // self.per_page)
    self.prev_btn.disabled = self.page <= 1
    self.next_btn.disabled = self.page >= total_pages

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran this command can use these buttons.", ephemeral=True)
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
    self.items = await self.loader()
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

_snipe_cache = {}

def _build_snipe_embed(channel, history: list[dict], index: int) -> discord.Embed:
  item = history[index - 1]
  content = item["content"] or "*No text content*"

  embed = discord.Embed(
    title=f"Deleted message {index}",
    description=content[:4000],
    color=_theme_colour("accent_primary"),
    timestamp=item["deleted_at"],
  )
  author = item["author"]
  embed.set_author(name=str(author), icon_url=author.display_avatar.url)

  created_at = item.get("created_at")
  deleted_at = item["deleted_at"]
  embed.add_field(
    name="👤 Message information",
    value=(
      f"**Author**\n{author.mention} · `{author.id}`\n\n"
      f"**Channel**\n{channel.mention}\n\n"
      f"**Saved in this channel**\n`{len(history)}` messages"
    ),
    inline=False,
  )

  # Discord relative timestamps update automatically in clients as time passes.
  sent_timestamp = int(created_at.timestamp()) if created_at else None
  deleted_timestamp = int(deleted_at.timestamp())
  timestamp_lines = []
  if sent_timestamp is not None:
    timestamp_lines.append(
      f"**Sent:** <t:{sent_timestamp}:F> · <t:{sent_timestamp}:R>"
    )
  timestamp_lines.append(
    f"**Deleted:** <t:{deleted_timestamp}:F> · <t:{deleted_timestamp}:R>"
  )
  embed.add_field(
    name="Timestamps",
    value="\n".join(timestamp_lines),
    inline=False,
  )
  embed.add_field(
    name="📚 Snipe details",
    value=f"**Snipe position:** `{index}` of `{len(history)}`",
    inline=False,
  )
  embed.set_footer(text=f"{channel.name} • Newest = 1 • Snipe history is temporary")
  return embed

class SnipePagerView(discord.ui.View):
  """Interactive Back/Next/Refresh/Clear/Close controls for $snipe and $snipeuser."""

  def __init__(
    self,
    author_id: int,
    channel,
    index: int,
    total: int,
    *,
    filter_user_id: Optional[int] = None,
    filter_label: Optional[str] = None,
    timeout: float = 180,
  ):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.channel = channel
    self.index = index
    self.filter_user_id = filter_user_id
    self.filter_label = filter_label
    self.message = None
    self._sync_buttons(total)

  def _filtered_history(self) -> list[dict]:
    history = _snipe_cache.get(self.channel.id, [])
    if self.filter_user_id is None:
      return history
    return [item for item in history if getattr(item.get("author"), "id", None) == self.filter_user_id]

  def _sync_buttons(self, total: int) -> None:
    self.back_btn.disabled = total <= 0 or self.index <= 1
    self.next_btn.disabled = total <= 0 or self.index >= total

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message(
        "⛔ Only the person who ran this snipe command can use these buttons.",
        ephemeral=True,
      )
      return False
    return True

  async def _update_view(self, interaction: discord.Interaction, new_index: int) -> None:
    history = self._filtered_history()
    if not history:
      for child in self.children:
        child.disabled = True
      empty_embed = discord.Embed(
        title="📭 No Deleted Messages Found",
        description=(
          f"No saved deleted messages found for {self.filter_label}."
          if self.filter_label
          else "Snipe history for this channel is now empty."
        ),
        color=_theme_colour("accent_primary"),
      )
      return await interaction.response.edit_message(embed=empty_embed, view=self)
    self.index = max(1, min(new_index, len(history)))
    self._sync_buttons(len(history))
    embed = _build_snipe_embed(self.channel, history, self.index)
    if self.filter_label:
      embed.title = f"Deleted message {self.index} • {self.filter_label}"
    await interaction.response.edit_message(embed=embed, view=self)

  @discord.ui.button(label="◀ Back", style=discord.ButtonStyle.secondary)
  async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index - 1)

  @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
  async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index + 1)

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index)

  @discord.ui.button(label="🗑️ Clear", style=discord.ButtonStyle.danger)
  async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    guild = interaction.guild
    perms = getattr(interaction.user, "guild_permissions", None)
    if guild is not None and not (getattr(perms, "manage_messages", False) or interaction.user.id == guild.owner_id):
      return await interaction.response.send_message(
        "⛔ You need **Manage Messages** permission to clear snipe history.",
        ephemeral=True,
      )
    if self.filter_user_id is None:
      removed = len(_snipe_cache.pop(self.channel.id, []))
      desc = f"Removed `{removed}` saved deleted message(s) in {self.channel.mention}."
    else:
      existing = _snipe_cache.get(self.channel.id, [])
      kept = [item for item in existing if getattr(item.get("author"), "id", None) != self.filter_user_id]
      removed = len(existing) - len(kept)
      if kept:
        _snipe_cache[self.channel.id] = kept
      else:
        _snipe_cache.pop(self.channel.id, None)
      desc = f"Removed `{removed}` saved deleted message(s) from **{self.filter_label or self.filter_user_id}** in {self.channel.mention}."
    for child in self.children:
      child.disabled = True
    cleared_embed = discord.Embed(
      title="🧹 Channel Snipe History Cleared",
      description=desc,
      color=_theme_colour("success"),
    )
    await interaction.response.edit_message(embed=cleared_embed, view=self)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    try:
      await interaction.response.defer()
      if interaction.message is not None:
        await interaction.message.delete()
    except discord.HTTPException:
      for child in self.children:
        child.disabled = True
      if interaction.message is not None:
        await interaction.message.edit(view=self)

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

async def send_snipe(ctx, index: int = 1):
  history = _snipe_cache.get(ctx.channel.id, [])
  if index < 1 or index > len(history):
    stored = len(history)
    if stored:
      available = (
        f"**Available positions:** `1`–`{stored}`\n"
        "`1` is the newest deleted message; higher numbers are older messages."
      )
      next_step = f"Try `$snipe` for the newest message or `$snipe {stored}` for the oldest saved one."
    else:
      available = (
        "**There are no saved deleted messages in this channel.**\n"
        "The bot can only save deletions it detects while it is online and has access to this channel."
      )
      next_step = "Wait for a message to be deleted in this channel, then use `$snipe`."
    error_embed = discord.Embed(
      title="🔎 No Deleted Messages Found" if stored == 0 else "🔎 Snipe Message Not Found",
      color=_theme_colour("warning"),
      description=(
        f"**Requested position:** `{index}`\n"
        f"**Saved messages available:** `{stored}`"
      ),
    )
    if stored:
      error_embed.add_field(
        name="📚 Available history",
        value=(
          f"Positions `1` to `{stored}` are available.\n"
          "Position `1` is the newest deleted message; larger numbers are older."
        ),
        inline=False,
      )
      error_embed.add_field(
        name="➡️ What to do",
        value=f"Try `$snipe` for the newest message or `$snipe {stored}` for the oldest saved one.",
        inline=False,
      )
    else:
      error_embed.add_field(
        name="📭 No saved messages",
        value=(
          "There are no saved deleted messages in this channel yet.\n"
          "The bot can only record messages deleted while it is online and has access to this channel."
        ),
        inline=False,
      )
      error_embed.add_field(
        name="➡️ What to do next",
        value="Wait for a message to be deleted in this channel, then use `$snipe` again.",
        inline=False,
      )
    error_embed.add_field(
      name="⌨️ Usage",
      value="`$snipe` · `$snipe 2` · `$snipe 3`\nCompact forms: `$snipe2` · `$snipe3`",
      inline=False,
    )
    error_embed.set_footer(text="Snipe history is temporary and clears when the bot restarts.")
    return await ctx.reply(
      embed=error_embed,
      mention_author=True,
      allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=True),
    )

  # Reply to the command with a real reply notification; no separate mention message.
  embed = _build_snipe_embed(ctx.channel, history, index)
  view = SnipePagerView(ctx.author.id, ctx.channel, index, len(history))
  sent_msg = await ctx.reply(
    embed=embed,
    view=view,
    mention_author=True,
    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=True),
  )
  view.message = sent_msg

def _build_snipeall_embed(channel, history: list[dict], page: int, per_page: int = 10, filter_label: Optional[str] = None) -> discord.Embed:
  total_pages = max(1, (len(history) + per_page - 1) // per_page)
  page = max(1, min(page, total_pages))
  start = (page - 1) * per_page
  chunk = history[start:start + per_page]
  lines = []
  for offset, item in enumerate(chunk, start=start + 1):
    author = item.get("author")
    author_text = f"{author.mention}" if author is not None else "Unknown"
    snippet = (item.get("content") or "*No text content*").replace("\n", " ").strip()
    if len(snippet) > 90:
      snippet = snippet[:87] + "..."
    deleted_ts = int(item["deleted_at"].timestamp())
    lines.append(f"`#{offset}` {author_text} · <t:{deleted_ts}:R>\n> {snippet}")
  title = f"🗂️ Deleted Messages ({filter_label})" if filter_label else "🗂️ Deleted Messages Overview"
  embed = discord.Embed(
    title=title,
    description="\n".join(lines) if lines else "No deleted messages recorded.",
    color=_theme_colour("accent_primary"),
  )
  embed.set_footer(text=f"{channel.name} • Page {page}/{total_pages} • {len(history)} saved • Newest = #1")
  return embed

class SnipeAllPagerView(discord.ui.View):
  """Paginated overview for $snipeall (10 deleted messages per page)."""

  def __init__(self, author_id: int, channel, page: int, total: int, *, filter_user_id: Optional[int] = None, filter_label: Optional[str] = None, per_page: int = 10, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.channel = channel
    self.page = page
    self.filter_user_id = filter_user_id
    self.filter_label = filter_label
    self.per_page = per_page
    self.message = None
    self._sync_buttons(total)

  def _filtered_history(self) -> list[dict]:
    history = _snipe_cache.get(self.channel.id, [])
    if self.filter_user_id is None:
      return history
    return [item for item in history if getattr(item.get("author"), "id", None) == self.filter_user_id]

  def _sync_buttons(self, total: int) -> None:
    total_pages = max(1, (total + self.per_page - 1) // self.per_page)
    self.prev_page.disabled = total <= 0 or self.page <= 1
    self.next_page.disabled = total <= 0 or self.page >= total_pages

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran `$snipeall` can use these buttons.", ephemeral=True)
      return False
    return True

  async def _update(self, interaction: discord.Interaction, new_page: int) -> None:
    history = self._filtered_history()
    if not history:
      for child in self.children:
        child.disabled = True
      return await interaction.response.edit_message(
        embed=discord.Embed(title="📭 No Deleted Messages Found", color=_theme_colour("accent_primary")),
        view=self,
      )
    total_pages = max(1, (len(history) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(new_page, total_pages))
    self._sync_buttons(len(history))
    embed = _build_snipeall_embed(self.channel, history, self.page, self.per_page, self.filter_label)
    await interaction.response.edit_message(embed=embed, view=self)

  @discord.ui.button(label="◀ Back", style=discord.ButtonStyle.secondary)
  async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update(interaction, self.page - 1)

  @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
  async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update(interaction, self.page + 1)

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_page(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update(interaction, self.page)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_page(self, interaction: discord.Interaction, button: discord.ui.Button):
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

def _build_editsnipe_embed(guild_id: int, channel_id: int, rows: list, index: int) -> discord.Embed:
  message_id, author_id, before_content, edited_at = rows[index - 1]
  embed = discord.Embed(
    title=f"✏️ Edited Message {index} • Previous Content",
    description=before_content or "*Empty message*",
    colour=_theme_colour("warning"),
  )
  embed.add_field(name="Author", value=f"<@{author_id}>", inline=True)
  embed.add_field(name="Original message", value=f"[Jump to message](https://discord.com/channels/{guild_id}/{channel_id}/{message_id})", inline=True)
  embed.add_field(name="Position", value=f"`{index}` of `{len(rows)}`", inline=True)
  embed.timestamp = discord.utils.utcnow()
  return embed

class EditSnipePagerView(discord.ui.View):
  """Interactive Back/Next/Refresh/Clear/Close controls for $editsnipe."""

  def __init__(self, author_id: int, guild_id: int, channel, index: int, total: int, *, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.guild_id = guild_id
    self.channel = channel
    self.index = index
    self.message = None
    self._sync_buttons(total)

  def _fetch_rows(self) -> list:
    return database.db.execute(
      "SELECT message_id,author_id,before_content,edited_at FROM edited_message_cache "
      "WHERE channel_id=? ORDER BY edited_at DESC LIMIT 25",
      (self.channel.id,)
    ).fetchall()

  def _sync_buttons(self, total: int) -> None:
    self.back_btn.disabled = total <= 0 or self.index <= 1
    self.next_btn.disabled = total <= 0 or self.index >= total

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message(
        "⛔ Only the person who ran `$editsnipe` can use these buttons.",
        ephemeral=True,
      )
      return False
    return True

  async def _update_view(self, interaction: discord.Interaction, new_index: int) -> None:
    rows = self._fetch_rows()
    if not rows:
      for child in self.children:
        child.disabled = True
      empty_embed = discord.Embed(
        title="📭 No Edited Messages Found",
        description="Edit-snipe history for this channel is now empty.",
        colour=_theme_colour("warning"),
      )
      return await interaction.response.edit_message(embed=empty_embed, view=self)
    self.index = max(1, min(new_index, len(rows)))
    self._sync_buttons(len(rows))
    embed = _build_editsnipe_embed(self.guild_id, self.channel.id, rows, self.index)
    await interaction.response.edit_message(embed=embed, view=self)

  @discord.ui.button(label="◀ Back", style=discord.ButtonStyle.secondary)
  async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index - 1)

  @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
  async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index + 1)

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    await self._update_view(interaction, self.index)

  @discord.ui.button(label="🗑️ Clear", style=discord.ButtonStyle.danger)
  async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    guild = interaction.guild
    perms = getattr(interaction.user, "guild_permissions", None)
    if guild is not None and not (getattr(perms, "manage_messages", False) or interaction.user.id == guild.owner_id):
      return await interaction.response.send_message(
        "⛔ You need **Manage Messages** permission to clear edit-snipe history.",
        ephemeral=True,
      )
    cur = database.db.execute("DELETE FROM edited_message_cache WHERE channel_id=?", (self.channel.id,))
    database.db.commit()
    for child in self.children:
      child.disabled = True
    cleared_embed = discord.Embed(
      title="🧹 Edit-Snipe History Cleared",
      description=f"Removed `{cur.rowcount}` saved edited message(s) in {self.channel.mention}.",
      colour=_theme_colour("success"),
    )
    await interaction.response.edit_message(embed=cleared_embed, view=self)

  @discord.ui.button(label="✖️ Close", style=discord.ButtonStyle.secondary)
  async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    try:
      await interaction.response.defer()
      if interaction.message is not None:
        await interaction.message.delete()
    except discord.HTTPException:
      for child in self.children:
        child.disabled = True
      if interaction.message is not None:
        await interaction.message.edit(view=self)

  async def on_timeout(self) -> None:
    for child in self.children:
      child.disabled = True
    if self.message is not None:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass

class RemindersView(discord.ui.View):
  """Interactive reminder manager with cancel dropdown, refresh, and close."""

  def __init__(self, author_id: int, rows: list, *, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = author_id
    self.rows = rows
    self.message = None
    self._sync_select()

  def _fetch_rows(self) -> list:
    return database.db.execute(
      "SELECT id,remind_at,message FROM reminders WHERE user_id=? ORDER BY remind_at LIMIT 25",
      (self.author_id,),
    ).fetchall()

  def _build_embed(self) -> discord.Embed:
    if not self.rows:
      desc = "You don't have any pending reminders."
    else:
      lines = [
        f"`{i}.` **#{rid}** — <t:{int(when)}:R>\n> {str(msg)[:140]}"
        for i, (rid, when, msg) in enumerate(self.rows, start=1)
      ]
      desc = "\n\n".join(lines)[:4000]
    embed = discord.Embed(
      title="⏰ Your Active Reminders",
      description=desc,
      colour=_theme_colour("accent_primary"),
      timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"{len(self.rows)} pending reminder(s) • Fires in channel & DM")
    return embed

  def _sync_select(self) -> None:
    if not self.rows:
      self.cancel_select.options = [discord.SelectOption(label="No pending reminders", value="none")]
      self.cancel_select.disabled = True
    else:
      opts = []
      for rid, _when, msg in self.rows[:25]:
        label = f"Cancel #{rid}: {str(msg)[:60]}"
        opts.append(discord.SelectOption(label=label[:100], value=str(rid)))
      self.cancel_select.options = opts
      self.cancel_select.disabled = False

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the owner of these reminders can manage them.", ephemeral=True)
      return False
    return True

  @discord.ui.select(placeholder="Select a reminder to cancel…", options=[discord.SelectOption(label="No pending reminders", value="none")])
  async def cancel_select(self, interaction: discord.Interaction, select: discord.ui.Select):
    if not await self._ensure_author(interaction):
      return
    val = select.values[0]
    if val == "none":
      return await interaction.response.defer()
    rid = int(val)
    database.db.execute("DELETE FROM reminders WHERE id=? AND user_id=?", (rid, self.author_id))
    database.db.commit()
    self.rows = self._fetch_rows()
    self._sync_select()
    await interaction.response.edit_message(embed=self._build_embed(), view=self)

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.rows = self._fetch_rows()
    self._sync_select()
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

def _welcome_font(size: int, bold: bool = False):
  if ImageFont is None:
    return None
  candidates = [
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
  ]
  for candidate in candidates:
    try:
      return ImageFont.truetype(candidate, size)
    except OSError:
      pass
  return ImageFont.load_default()

def _make_nebula_welcome_card(member: discord.Member, avatar_bytes: bytes, style: int = 1) -> io.BytesIO:
  """Render the purple cosmic two-column Nebula Shop welcome card."""
  if Image is None:
    raise RuntimeError("Pillow is not installed")

  width, height = 1400, 700
  bg_obs = _theme_rgb("bg_obsidian")
  bg_mid = _theme_rgb("bg_midnight")
  surf_card = _theme_rgb("surface_card")
  txt_pri = _theme_rgb("text_primary")
  txt_sec = _theme_rgb("text_secondary")
  palettes = {
    1: (_theme_rgb("accent_vibrant"), _theme_rgb("accent_primary"), _theme_rgb("accent_lavender")),
    2: ((238, 190, 92), (170, 119, 48), (255, 225, 155)),
    3: (_theme_rgb("accent_indigo"), _theme_rgb("accent_primary"), _theme_rgb("accent_lavender")),
    4: ((100, 155, 255), _theme_rgb("accent_indigo"), (190, 215, 255)),
    5: (_theme_rgb("accent_lavender"), _theme_rgb("accent_primary"), (240, 225, 255)),
    6: (_theme_rgb("accent_magenta"), _theme_rgb("accent_vibrant"), _theme_rgb("accent_lavender")),
  }
  accent, accent_mid, accent_light = palettes.get(style, palettes[1])

  # Deep obsidian-to-midnight background with harmonized purple glows.
  base = Image.new("RGB", (width, height), bg_obs)
  px = base.load()
  for y in range(height):
    for x in range(width):
      g1 = max(0.0, 1 - (((x-1120)/520)**2 + ((y-150)/390)**2))
      g2 = max(0.0, 1 - (((x-180)/480)**2 + ((y-610)/330)**2))
      px[x, y] = (
        min(255, int(bg_obs[0] + 44*g1 + 18*g2)),
        min(255, int(bg_obs[1] + 18*g1 + 10*g2)),
        min(255, int(bg_obs[2] + 72*g1 + 42*g2)),
      )

  draw = ImageDraw.Draw(base)
  # Subtle stars using an isolated RNG so global random state is never mutated.
  card_rng = random.Random((member.id ^ member.guild.id) & 0xffffffff)
  for _ in range(115):
    sx, sy = card_rng.randint(35, width-35), card_rng.randint(35, height-35)
    r = card_rng.choice((1, 1, 2))
    draw.ellipse((sx-r, sy-r, sx+r, sy+r), fill=accent_light)

  # Glassmorphic dark-violet card frame and divider driven by NEBULA_THEME tokens.
  draw.rounded_rectangle((18, 18, width-18, height-18), radius=42,
                         fill=bg_mid, outline=accent_mid, width=4)
  draw.rounded_rectangle((42, 42, width-42, height-42), radius=32,
                         fill=surf_card, outline=accent, width=2)
  draw.line((865, 95, 865, 565), fill=accent_mid, width=3)

  # Left column: server branding and useful information.
  draw.text((82, 82), "NEBULA SHOP", font=_welcome_font(42, True), fill=txt_pri)
  draw.text((84, 132), "DIGITAL MARKETPLACE", font=_welcome_font(20, True), fill=accent_light)
  draw.text((82, 205), "WELCOME TO", font=_welcome_font(27, True), fill=accent_light)
  draw.text((82, 246), "NEBULA SHOP!", font=_welcome_font(54, True), fill=txt_pri)
  draw.text((85, 318), "A trusted place for smooth and secure", font=_welcome_font(22), fill=txt_sec)
  draw.text((85, 350), "digital services and transactions.", font=_welcome_font(22), fill=txt_sec)

  draw.text((84, 414), "SERVICES", font=_welcome_font(22, True), fill=accent_light)
  draw.text((84, 450), "Blox Fruits  •  Gamepasses  •  Nitro", font=_welcome_font(19, True), fill=txt_pri)
  draw.text((84, 480), "Server Boosts  •  Subscriptions  •  Digital Items", font=_welcome_font(18), fill=txt_sec)
  draw.text((84, 530), "SUPPORT", font=_welcome_font(20, True), fill=accent_light)
  draw.text((84, 562), "Need help? Open a ticket — our team is ready.", font=_welcome_font(17), fill=txt_sec)

  # Right column: member avatar and identity.
  avatar_size = 230
  avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((avatar_size, avatar_size))
  mask = Image.new("L", (avatar_size, avatar_size), 0)
  ImageDraw.Draw(mask).ellipse((0, 0, avatar_size-1, avatar_size-1), fill=255)
  avatar.putalpha(mask)
  ring = Image.new("RGBA", (avatar_size+30, avatar_size+30), (0, 0, 0, 0))
  rd = ImageDraw.Draw(ring)
  rd.ellipse((3, 3, avatar_size+27, avatar_size+27), outline=(*accent, 255), width=9)
  rd.ellipse((12, 12, avatar_size+18, avatar_size+18), outline=(*accent_light, 180), width=3)
  avatar_x, avatar_y = 1045, 115
  base.paste(ring, (avatar_x-15, avatar_y-15), ring)
  base.paste(avatar, (avatar_x, avatar_y), avatar)

  member_number = member.guild.member_count or len(member.guild.members)
  draw = ImageDraw.Draw(base)
  draw.text((925, 390), "WELCOME,", font=_welcome_font(24, True), fill=accent_light)
  display_name = str(member.display_name or member.name or "Member")
  name_font = _welcome_font(38, True)

  # Pillow's default font behavior silently draws tofu boxes for unsupported
  # Unicode (common with decorative Discord display names). Detect missing
  # glyphs and fall back to the account username, then a readable ASCII form.
  try:
    missing_glyph = bytes(name_font.getmask("\U0010ffff"))
    def _has_missing_glyphs(value: str) -> bool:
      return any(bytes(name_font.getmask(char)) == missing_glyph for char in value if not char.isspace())
    if _has_missing_glyphs(display_name):
      display_name = str(member.name or "Member")
    if _has_missing_glyphs(display_name):
      display_name = "".join(char if bytes(name_font.getmask(char)) != missing_glyph else "" for char in display_name)
    display_name = display_name.strip() or "Member"
  except Exception:
    display_name = str(member.name or "Member")

  # Fit the chosen readable name into the right-side identity panel.
  display_name = display_name[:32]
  try:
    while draw.textbbox((0, 0), display_name, font=name_font)[2] > 420 and len(display_name) > 8:
      display_name = display_name[:-1]
  except Exception:
    pass
  draw.text((925, 430), display_name, font=name_font, fill=txt_pri)
  draw.rounded_rectangle((925, 492, 1330, 548), radius=24, fill=_theme_rgb("surface_elevated"), outline=accent_mid, width=2)
  draw.text((960, 505), f"MEMBER  #{member_number}", font=_welcome_font(26, True), fill=txt_pri)

  # Display join time in India local time, without a timezone suffix/label.
  joined = member.joined_at or datetime.now(timezone.utc)
  india_tz = timezone(timedelta(hours=5, minutes=30))
  joined_local = joined.astimezone(india_tz)
  joined_text = joined_local.strftime("JOINED  %d %b %Y  •  %I:%M %p")
  draw.line((75, 625, width-75, 625), fill=accent_mid, width=2)
  draw.text((84, 645), joined_text, font=_welcome_font(19, True), fill=txt_sec)
  draw.text((1000, 645), f"TOTAL MEMBERS  {member_number}", font=_welcome_font(19, True), fill=txt_sec)

  output = io.BytesIO()
  base.save(output, format="PNG", optimize=True)
  output.seek(0)
  return output

def _autoreact_emoji_token(token: str) -> bool:
  # Accept custom Discord emoji markup and common Unicode emoji/symbol ranges.
  return bool(re.fullmatch(r"<a?:[A-Za-z0-9_]+:\d{15,22}>|[\U0001F000-\U0001FAFF\u2600-\u27BF][\ufe0e\ufe0f\U0001F3FB-\U0001F3FF\u200d\U0001F000-\U0001FAFF]*", token))

RC_DEFAULT_MESSAGE_ID = 1525175190118600705

class ReactionCheckView(discord.ui.View):
  """Paginated reacted / not-reacted member list; only the command user controls it."""
  def __init__(self, requester_id: int, reacted_members, not_reacted_members, target_label: str):
    super().__init__(timeout=180)
    self.requester_id = requester_id
    self.reacted_members = reacted_members
    self.not_reacted_members = not_reacted_members
    self.target_label = target_label
    self.page = 0
    self.page_size = 10
    self.page_count = max(
      1,
      (len(reacted_members) + self.page_size - 1) // self.page_size,
      (len(not_reacted_members) + self.page_size - 1) // self.page_size,
    )
    self.previous_button.disabled = True
    self.next_button.disabled = self.page_count <= 1

  def _page_members(self):
    start = self.page * self.page_size
    end = start + self.page_size
    return self.reacted_members[start:end], self.not_reacted_members[start:end]

  def make_embed(self):
    embed = discord.Embed(
      title="📋 Reaction Check",
      description=(
        f"**Message:** {self.target_label}\n"
        f"✅ Reacted: **{len(self.reacted_members)}**  •  "
        f"❌ Not reacted: **{len(self.not_reacted_members)}**  •  "
        f"👥 Total: **{len(self.reacted_members) + len(self.not_reacted_members)}**"
      ),
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Page {self.page + 1}/{self.page_count}")
    return embed

  def make_content(self):
    reacted, not_reacted = self._page_members()
    # Show a readable server display name alongside the actual clickable
    # Discord mention. This keeps the name visible even if a client renders
    # the mention token as @unknown-user.
    def member_line(member):
      # Use the Discord account username, not the server nickname/display name.
      safe_name = discord.utils.escape_markdown(member.name)[:32]
      return f"**{safe_name}** — <@{member.id}>"

    def join_capped(members, budget=850):
      if not members:
        return "—"
      lines = []
      used = 0
      for member in members:
        line = member_line(member)
        if lines and used + len(line) + 1 > budget:
          lines.append(f"… (+{len(members) - len(lines)} more)")
          break
        lines.append(line)
        used += len(line) + 1
      return "\n".join(lines)

    reacted_text = join_capped(reacted)
    not_reacted_text = join_capped(not_reacted)
    content = (
      f"**✅ Reacted ({len(self.reacted_members)})**\n{reacted_text}\n\n"
      f"**❌ Not reacted ({len(self.not_reacted_members)})**\n{not_reacted_text}"
    )
    return content[:1980]

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.requester_id:
      await interaction.response.send_message(
        "Only the person who ran `$rc` can use these buttons.", ephemeral=True
      )
      return False
    return True

  async def update_page(self, interaction: discord.Interaction, step: int):
    self.page = max(0, min(self.page_count - 1, self.page + step))
    self.previous_button.disabled = self.page == 0
    self.next_button.disabled = self.page >= self.page_count - 1
    try:
      await interaction.response.edit_message(
        content=self.make_content(),
        embed=self.make_embed(),
        view=self,
        allowed_mentions=discord.AllowedMentions.none(),
      )
    except discord.HTTPException:
      pass

  @discord.ui.button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary)
  async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
    await self.update_page(interaction, -1)

  @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary)
  async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
    await self.update_page(interaction, 1)

async def find_reaction_check_message(ctx: commands.Context, message_ref: str):
  """Resolve a message link or ID. Bare IDs are searched across this server's text channels."""
  match = re.search(r"discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)", message_ref)
  if match:
    channel_id, message_id = int(match.group(1)), int(match.group(2))
    channel = ctx.guild.get_channel(channel_id) or bot.get_channel(channel_id)
    if channel is None:
      try:
        channel = await bot.fetch_channel(channel_id)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None
    if not hasattr(channel, "fetch_message"):
      return None
    try:
      message = await channel.fetch_message(message_id)
      return message if message.guild and message.guild.id == ctx.guild.id else None
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      return None

  if not message_ref.isdigit():
    return None
  message_id = int(message_ref)
  search_channels = list(ctx.guild.text_channels) + list(getattr(ctx.guild, "threads", ()))
  for channel in search_channels:
    try:
      return await channel.fetch_message(message_id)
    except discord.NotFound:
      continue
    except (discord.Forbidden, discord.HTTPException):
      continue
  return None

RC_WARNING_CHANNEL_ID = 1523349331745181819

RC_STAFF_ROLE_ID = 1523349331288129668

async def _notify_rc_staff_and_channel(guild, member, action: str):
  """DM staff about reaction-check events; no channel notification is sent."""
  if action == "added":
    dm_text = f"""⚠️ **Reaction Check Warning**
{member.mention} reacted with ❌ to the reaction-check message."""
  else:
    dm_text = f"""✅ **Reaction Removed**
{member.mention} removed the ❌ reaction from the reaction-check message."""

  staff_role = guild.get_role(RC_STAFF_ROLE_ID)
  if staff_role is not None:
    for staff_member in staff_role.members:
      if staff_member.bot:
        continue
      try:
        await staff_member.send(
          dm_text,
          allowed_mentions=discord.AllowedMentions.none()
        )
      except (discord.Forbidden, discord.HTTPException):
        # Staff may have DMs disabled or may have blocked the bot.
        pass

class ModerationCog(commands.Cog):
    """Moderation, permissions, vacation roles, snipes, reminders, welcome cards, and reaction roles."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="modchannel", help="Set the channel for ban, kick and mute logs.")
    @commands.guild_only()
    async def mod_channel(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO action_log_channels(guild_id,moderation_channel_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET moderation_channel_id=excluded.moderation_channel_id",
                 (ctx.guild.id,channel.id))
      database.db.commit()
      await ctx.reply(f"✅ Ban, kick and mute logs will be sent to {channel.mention}.")

    @commands.command(name="rolechannel", help="Set the channel for promo and demo logs.")
    @commands.guild_only()
    async def role_channel(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO action_log_channels(guild_id,role_channel_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET role_channel_id=excluded.role_channel_id",
                 (ctx.guild.id,channel.id))
      database.db.commit()
      await ctx.reply(f"✅ Promo and demo logs will be sent to {channel.mention}.")

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.command(description='Ban a member from this server.')
    async def ban(self, ctx, member: discord.Member, *, reason="No reason provided"):
      await ensure_mod(ctx, "ban_members")
      await hierarchy_check(ctx, member, stupid_response=True)
      await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
      await ctx.reply(f"🔨 Banned {member.mention}. Reason: {reason}")
      await send_action_log(ctx.guild,"moderation_channel_id","🔨 Member Banned",ctx.author,member,f"**Reason:** {reason}",_theme_colour("danger"))

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.command(description='Remove a member from this server.')
    async def kick(self, ctx, member: discord.Member, *, reason="No reason provided"):
      await ensure_mod(ctx, "kick_members")
      await hierarchy_check(ctx, member)
      await member.kick(reason=f"{ctx.author}: {reason}")
      await ctx.reply(f"👢 Kicked {member.mention}. Reason: {reason}")
      await send_action_log(ctx.guild,"moderation_channel_id","👢 Member Kicked",ctx.author,member,f"**Reason:** {reason}",_theme_colour("warning"))

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.command(description='Ban and immediately unban a member to remove recent messages.')
    async def softban(self, ctx, member: discord.Member, *, reason="No reason provided"):
      await ensure_mod(ctx, "ban_members")
      await hierarchy_check(ctx, member)
      await member.ban(reason=f"Softban by {ctx.author}: {reason}", delete_message_seconds=86400)
      await ctx.guild.unban(discord.Object(id=member.id), reason="Softban complete")
      await ctx.reply(f"♻️ Softbanned {member.mention}. Their recent messages were removed.")

    @discord.app_commands.describe(user_id='The Discord user ID.')
    @commands.command(description="Remove a ban using the user's Discord ID.")
    async def unban(self, ctx, user_id: int, *, reason="No reason provided"):
      await ensure_mod(ctx, "ban_members")
      try:
        await ctx.guild.unban(discord.Object(id=user_id), reason=f"{ctx.author}: {reason}")
      except discord.NotFound:
        return await ctx.reply("That user is not banned.")
      await ctx.reply(f"✅ Unbanned user ID `{user_id}`.")

    @discord.app_commands.describe(member='The server member this command applies to.', duration='How long it lasts, such as 10m, 2h, or 1d.')
    @commands.command(name="mute", description='Timeout a member for a specified duration.')
    async def mute_member(self, ctx, member: discord.Member, duration: str, *, reason="No reason provided"):
      await ensure_mod(ctx, "moderate_members")
      await hierarchy_check(ctx, member, stupid_response=True)
      delta = parse_duration(duration)
      until = await _apply_member_mute(ctx, member, delta, duration, reason)
      await ctx.reply(
        f"🔇 Timed out {member.mention} for `{duration}`. Ends <t:{int(until.timestamp())}:R>. Reason: {reason}"
      )

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.command(name="unmute", description="Remove a member's active timeout.")
    async def unmute_member(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "moderate_members")
      await hierarchy_check(ctx, member)
      await member.timeout(None, reason=f"Unmuted by {ctx.author}")
      await ctx.reply(f"🔊 Removed timeout from {member.mention}.")
      await send_action_log(ctx.guild,"moderation_channel_id","🔊 Member Unmuted",ctx.author,member,"**Action:** Active timeout removed\n**Reason:** No reason provided",_theme_colour("success"))

    @discord.app_commands.describe(amount='The number of messages to delete.')
    @commands.hybrid_command(description='Delete a specified number of recent messages.')
    async def purge(self, ctx, amount: int):
      await ensure_mod(ctx, "manage_messages")
      if not 1 <= amount <= 500:
        raise commands.BadArgument("Choose a number between 1 and 500.")
      if ctx.interaction is not None:
        await ctx.defer(ephemeral=True)
      cmd_msg = getattr(ctx, "message", None)
      cmd_msg_id = cmd_msg.id if cmd_msg is not None else None
      targets = []
      async for msg in ctx.channel.history(limit=amount + (5 if cmd_msg_id else 0)):
        if cmd_msg_id is not None and msg.id == cmd_msg_id:
          continue
        targets.append(msg)
        if len(targets) >= amount:
          break
      try:
        deleted_count, failed_count = await _delete_messages_safely(
          ctx.channel, targets, reason=f"Purged by {ctx.author}"
        )
      except (discord.Forbidden, discord.HTTPException) as exc:
        return await ctx.reply(f"❌ Couldn't purge messages: `{exc}`", mention_author=False)
      note = f" ({failed_count} couldn't be deleted.)" if failed_count else ""
      summary = f"🧹 Deleted **{deleted_count}** message(s).{note}"
      if ctx.interaction is not None:
        await ctx.interaction.followup.send(summary, ephemeral=True)
      else:
        try:
          await ctx.reply(summary, delete_after=5, mention_author=False)
        except discord.HTTPException:
          await ctx.send(summary, delete_after=5)
        if cmd_msg is not None:
          try:
            await cmd_msg.delete()
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    @commands.command()
    async def purgeuser(self, ctx, member: discord.Member, amount: int = 20):
      await ensure_mod(ctx, "manage_messages")
      if not 1 <= amount <= 200:
        raise commands.BadArgument("Choose a number between 1 and 200.")
      cmd_msg = getattr(ctx, "message", None)
      cmd_msg_id = cmd_msg.id if cmd_msg is not None else None
      matching = []
      async for message in ctx.channel.history(limit=1000):
        if cmd_msg_id is not None and message.id == cmd_msg_id:
          continue
        if message.author.id == member.id:
          matching.append(message)
          if len(matching) >= amount:
            break
      deleted_count, failed_count = await _delete_messages_safely(
        ctx.channel, matching, reason=f"Purged messages from {member} by {ctx.author}"
      )
      note = f" ({failed_count} failed to delete.)" if failed_count else ""
      await ctx.reply(
        f"🧹 Deleted **{deleted_count}** message(s) from {member.mention}.{note}",
        delete_after=5,
        allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False)
      )
      if cmd_msg is not None and member.id == ctx.author.id:
        try:
          await cmd_msg.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          pass

    @discord.app_commands.describe(seconds='Slowmode length in seconds.')
    @commands.hybrid_command(description='Set the message slowmode for this channel.')
    async def slowmode(self, ctx, seconds: int):
      await ensure_mod(ctx, "manage_channels")
      if not 0 <= seconds <= 21600:
        raise commands.BadArgument("Slowmode must be between 0 and 21600 seconds.")
      await ctx.channel.edit(slowmode_delay=seconds)
      await ctx.reply(f"🐢 Slowmode set to {seconds} second(s).")

    @commands.command()
    async def slowmodeoff(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      await ctx.channel.edit(slowmode_delay=0)
      await ctx.reply("✅ Slowmode disabled.")

    @commands.command(name="lockdown", help="Lock every text channel in this server.")
    @commands.guild_only()
    async def lockdown(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      existing = database.db.execute("SELECT 1 FROM lockdown_snapshots WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      if existing:
        return await ctx.reply("A lockdown snapshot already exists. Use `$unlockdown` to restore it first.")
      snapshot = {}
      for channel in ctx.guild.text_channels:
        overwrite = channel.overwrites_for(ctx.guild.default_role)
        snapshot[str(channel.id)] = {
          "send_messages": overwrite.send_messages,
          "view_channel": overwrite.view_channel
        }
      database.db.execute("INSERT INTO lockdown_snapshots(guild_id,overwrites_json,created_at) VALUES (?,?,?)",
                 (ctx.guild.id,json.dumps(snapshot),time.time()))
      database.db.commit()
      failures = 0
      for channel in ctx.guild.text_channels:
        try:
          overwrite = channel.overwrites_for(ctx.guild.default_role)
          overwrite.send_messages = False
          await channel.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason=f"Server lockdown by {ctx.author}")
        except discord.HTTPException:
          failures += 1
      await ctx.reply(f"🔒 Lockdown applied to server channels. Failed channels: **{failures}**. Use `$unlockdown` to restore saved permissions.")

    @commands.command(name="unlockdown", help="Restore permissions saved by the latest lockdown.")
    @commands.guild_only()
    async def undo_lockdown(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      row = database.db.execute("SELECT overwrites_json FROM lockdown_snapshots WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      if not row:
        return await ctx.reply("There is no saved lockdown to undo. `$unlockdown` only works after `$lockdown`.")
      snapshot = json.loads(row[0])
      restored, failures = 0, 0
      for channel_id, values in snapshot.items():
        channel = ctx.guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
          continue
        try:
          overwrite = channel.overwrites_for(ctx.guild.default_role)
          overwrite.send_messages = values.get("send_messages")
          overwrite.view_channel = values.get("view_channel")
          await channel.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason=f"Lockdown undo by {ctx.author}")
          restored += 1
        except discord.HTTPException:
          failures += 1
      database.db.execute("DELETE FROM lockdown_snapshots WHERE guild_id=?", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"🔓 Lockdown undone. Restored **{restored}** channel(s); failures: **{failures}**.")

    @commands.hybrid_command(description='Prevent members from sending messages in this channel.')
    async def lock(self, ctx):
      await set_channel_lock(ctx, True)

    @commands.hybrid_command(description='Allow members to send messages in this channel.')
    async def unlock(self, ctx):
      await set_channel_lock(ctx, False)

    @commands.command()
    async def hide(self, ctx):
      await set_channel_lock(ctx, True, hidden=True)

    @commands.command()
    async def unhide(self, ctx):
      await set_channel_lock(ctx, False, hidden=True)

    @discord.app_commands.describe(member='The server member this command applies to.', role='The role to add, remove, or configure.')
    @commands.hybrid_command(description='Add or remove a role from a member.')
    async def role(self, ctx, member: discord.Member, role: discord.Role):
      await ensure_mod(ctx, "manage_roles")
      await hierarchy_check(ctx, member, role_response=True)
      if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
        raise commands.BadArgument("That role cannot be assigned by me.")
      if role >= ctx.author.top_role and ctx.author.id != ctx.guild.owner_id:
        raise commands.BadArgument("Your highest role must be above that role.")
      if role in member.roles:
        await member.remove_roles(role, reason=f"Role toggled by {ctx.author}")
        await ctx.reply(f"➖ Removed {role.mention} from {member.mention}.")
      else:
        await member.add_roles(role, reason=f"Role toggled by {ctx.author}")
        await ctx.reply(f"➕ Added {role.mention} to {member.mention}.")

    @discord.app_commands.describe(member='The server member this command applies to.', role='The role to add, remove, or configure.')
    @commands.hybrid_command(description='Remove a role from a member.')
    async def removerole(self, ctx, member: discord.Member, role: discord.Role):
      await ensure_mod(ctx, "manage_roles")
      await hierarchy_check(ctx, member, role_response=True)
      if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
        raise commands.BadArgument("That role cannot be removed by me.")
      await member.remove_roles(role, reason=f"Role removed by {ctx.author}")
      await ctx.reply(f"➖ Removed {role.mention} from {member.mention}.")

    @discord.app_commands.describe(member='The server member this command applies to.', target_role='The highest role to include in the role assignment.')
    @commands.hybrid_command(description='Toggle eligible roles up to the selected role for a member.')
    async def fill(self, ctx, member: discord.Member, target_role: discord.Role):
      await ensure_mod(ctx, "manage_roles")
      await hierarchy_check(ctx, member, role_response=True)
      # Never add or remove the configured Member floor role or any role below it.
      fill_floor_role = ctx.guild.get_role(1523349331271356450)
      if fill_floor_role is None:
        raise commands.BadArgument(
          "The configured minimum role (ID: 1523349331271356450) was not found. "
          "Please check that role ID before using $fill."
        )
      # Selecting the protected Member floor is a special clear-all action:
      # remove manageable roles above Member, while keeping Member itself.
      if target_role.id == fill_floor_role.id:
        if target_role.managed or target_role.is_default():
          raise commands.BadArgument("That protected role cannot be used as a fill target.")
        if ctx.author.id != ctx.guild.owner_id and fill_floor_role >= ctx.author.top_role:
          raise commands.BadArgument("Your highest role must be above the Member role.")
        clear_roles = [
          r for r in member.roles
          if not r.is_default() and not r.managed
          and r.position > fill_floor_role.position
          and r < ctx.guild.me.top_role
          and (ctx.author.id == ctx.guild.owner_id or r < ctx.author.top_role)
        ]
        if not clear_roles:
          return await ctx.reply(
            f"{member.mention} has no removable roles above {fill_floor_role.mention}."
          )
        await member.remove_roles(
          *clear_roles,
          reason=f"Role fill cleared all eligible roles above protected Member role by {ctx.author}"
        )
        removed = ", ".join(r.mention for r in sorted(clear_roles, key=lambda x: x.position, reverse=True))
        if len(removed) > 1650:
          removed = removed[:1650].rsplit(", ", 1)[0] + f" … (+more)"
        return await ctx.reply(
          f"➖ Removed **{len(clear_roles)}** role(s) from {member.mention}. "
          f"Protected {fill_floor_role.mention} was kept.\n{removed}",
          allowed_mentions=discord.AllowedMentions.none()
        )

      if target_role.position < fill_floor_role.position:
        raise commands.BadArgument(
          f"The target role must be {fill_floor_role.mention} or above."
        )
      if target_role.is_default() or target_role.managed or target_role >= ctx.guild.me.top_role:
        raise commands.BadArgument("I cannot assign or remove that target role.")
      if target_role >= ctx.author.top_role and ctx.author.id != ctx.guild.owner_id:
        raise commands.BadArgument("Your highest role must be above the target role.")

      eligible_roles = [
        r for r in ctx.guild.roles
        if not r.is_default() and not r.managed
        and fill_floor_role.position < r.position <= target_role.position
        and r < ctx.guild.me.top_role
        and (ctx.author.id == ctx.guild.owner_id or r < ctx.author.top_role)
      ]

      # If the member already has the selected target role, $fill acts as a toggle-off:
      # remove every manageable role in the eligible range, including the target role.
      if target_role in member.roles:
        to_remove = [r for r in eligible_roles if r in member.roles]
        if not to_remove:
          return await ctx.reply("No eligible roles to remove.")
        await member.remove_roles(
          *to_remove,
          reason=f"Role fill cleared through {target_role} by {ctx.author}"
        )
        removed = ", ".join(r.mention for r in sorted(to_remove, key=lambda x: x.position, reverse=True))
        if len(removed) > 1650:
          removed = removed[:1650].rsplit(", ", 1)[0] + " … (+more)"
        return await ctx.reply(
          f"➖ Removed **{len(to_remove)}** role(s) from {member.mention} through {target_role.mention}.\n{removed}",
          allowed_mentions=discord.AllowedMentions.none()
        )

      to_add = [r for r in eligible_roles if r not in member.roles]
      if not to_add:
        return await ctx.reply("No eligible missing roles to add.")
      preview = ", ".join(r.mention for r in sorted(to_add, key=lambda x: x.position, reverse=True))
      if len(preview) > 1650:
        preview = preview[:1650].rsplit(", ", 1)[0] + " … (+more)"
      await ctx.reply(
        f"**Role fill preview for {member.mention}:**\n{preview}\nAdding **{len(to_add)}** role(s) up to {target_role.mention}.",
        allowed_mentions=discord.AllowedMentions.none()
      )
      await member.add_roles(*to_add, reason=f"Role fill through {target_role} by {ctx.author}")
      await ctx.send(
        f"✅ Added **{len(to_add)}** role(s) to {member.mention}.",
        allowed_mentions=discord.AllowedMentions(users=True)
      )

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(description="Change a member's server nickname.")
    async def nick(self, ctx, member: discord.Member, *, nickname: str):
      await ensure_mod(ctx, "manage_nicknames")
      await hierarchy_check(ctx, member)
      await member.edit(nick=nickname[:32], reason=f"Nickname changed by {ctx.author}")
      await ctx.reply(f"✅ Updated {member.mention}'s nickname.")

    @commands.command()
    async def resetnick(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_nicknames")
      await hierarchy_check(ctx, member)
      await member.edit(nick=None, reason=f"Nickname reset by {ctx.author}")
      await ctx.reply(f"✅ Reset {member.mention}'s nickname.")

    @commands.command()
    async def deafen(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "deafen_members")
      await hierarchy_check(ctx, member)
      await member.edit(deafen=True, reason=f"Deafened by {ctx.author}")
      await ctx.reply(f"🔇 Deafened {member.mention}.")

    @commands.command()
    async def undeafen(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "deafen_members")
      await hierarchy_check(ctx, member)
      await member.edit(deafen=False, reason=f"Undeafened by {ctx.author}")
      await ctx.reply(f"🔊 Undeafened {member.mention}.")

    @commands.command()
    async def perm(self, ctx, command_name: str, role: discord.Role):
      await ensure_main_owner(ctx)
      command = valid_command_name(command_name)
      if role.is_default() or role.managed:
        raise commands.BadArgument("@everyone and managed roles cannot be configured.")
      database.set_command_role(ctx.guild.id, command.name, role.id)
      await ctx.reply(f"✅ {role.mention} can now use `${command.name}`. Once configured, only listed roles plus the Main Owner, server owner, and administrators can use it.")

    @commands.command()
    async def unperm(self, ctx, command_name: str, role: discord.Role):
      await ensure_main_owner(ctx)
      command = valid_command_name(command_name)
      database.remove_command_role(ctx.guild.id, command.name, role.id)
      await ctx.reply(f"✅ Removed {role.mention} from `${command.name}` permissions.")

    @commands.command()
    async def permlist(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      rows = database.db.execute("SELECT command_name, role_id FROM command_roles WHERE guild_id=? ORDER BY command_name",
               (ctx.guild.id,)).fetchall()
      if not rows:
        return await ctx.reply("No custom command permissions are configured.")
      grouped = {}
      for name, role_id in rows:
        role_obj = get_role(ctx.guild, role_id)
        grouped.setdefault(name, []).append(role_obj.mention if role_obj else f"Deleted role (`{role_id}`)")
      output = "\n".join(f"**${name}:** {', '.join(roles)}" for name, roles in grouped.items())
      await ctx.reply(output[:1900])

    @commands.command()
    async def permcheck(self, ctx, command_name: str, member: discord.Member):
      await ensure_mod(ctx, "manage_guild")
      command = valid_command_name(command_name)
      custom = database.configured_roles(ctx.guild.id, command.name)
      if custom:
        matching = [r.mention for r in member.roles if r.id in custom]
        result = ", ".join(matching) if matching else "No matching allowed role"
        await ctx.reply(f"`${command.name}` for {member.mention}: **{'Allowed' if matching or is_manager(member) else 'Not allowed'}** ({result})")
      else:
        perm_name = command_default_permission(command)
        allowed = is_manager(member) or getattr(member.guild_permissions, perm_name, False)
        await ctx.reply(f"`${command.name}` for {member.mention}: **{'Allowed' if allowed else 'Not allowed'}** by default Discord permission `{perm_name}`.")

    @commands.command()
    async def permclear(self, ctx, command_name: str):
      await ensure_main_owner(ctx)
      command = valid_command_name(command_name)
      database.clear_command_roles(ctx.guild.id, command.name)
      await ctx.reply(f"✅ Cleared custom role rules for `${command.name}`. Default Discord permissions now apply.")

    @commands.command()
    async def permreset(self, ctx):
      await ensure_main_owner(ctx)
      database.clear_all_permissions(ctx.guild.id)
      await ctx.reply("⚠️ All custom command-role permissions for this server have been reset.")

    @commands.command()
    async def permall(self, ctx, action: str, role: discord.Role):
      await ensure_main_owner(ctx)
      if role.is_default() or role.managed:
        raise commands.BadArgument("@everyone and managed roles cannot be configured.")
      action = action.lower()
      if action not in {"add", "remove"}:
        raise commands.BadArgument("Use `$permall add @role` or `$permall remove @role`.")
      names = [c.name for c in bot.commands if not c.hidden and not c.parent]
      if action == "add":
        for name in names:
          database.set_command_role(ctx.guild.id, name, role.id)
        await ctx.reply(f"✅ {role.mention} has been granted access to all current bot commands.")
      else:
        for name in names:
          database.remove_command_role(ctx.guild.id, name, role.id)
        await ctx.reply(f"✅ Removed {role.mention} from all custom command access lists.")

    @commands.command()
    async def roleperms(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      enabled = [name.replace("_", " ").title() for name, value in role.permissions if value]
      text = ", ".join(enabled) if enabled else "No special permissions"
      await ctx.reply(f"**Discord permissions for {role.mention}:**\n{text}"[:1900])

    @commands.command()
    async def rolecommands(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      allowed = []
      for command in sorted(bot.commands, key=lambda c: c.name):
        if command.hidden or command.parent:
          continue
        if await can_role_use_command(ctx.guild, role, command):
          allowed.append(f"{PREFIX}{command.name}")
      await send_role_command_list(ctx, role, allowed)

    @commands.command(help="Show a role's Discord permissions and allowed bot commands.")
    async def roleaccess(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      enabled = [name.replace("_", " ").title() for name, value in role.permissions if value]
      allowed = []
      for command in sorted(bot.commands, key=lambda c: c.name):
        if not command.hidden and not command.parent and await can_role_use_command(ctx.guild, role, command):
          allowed.append(f"{PREFIX}{command.name}")
      embed = discord.Embed(title=f"🔐 Role Access • {role.name}", colour=_theme_colour("accent_primary"))
      embed.add_field(name="Role", value=role.mention, inline=False)
      embed.add_field(name="Discord permissions", value=", ".join(enabled)[:1024] if enabled else "None", inline=False)
      embed.add_field(name=f"Allowed bot commands ({len(allowed)})", value="\n".join(f"• **`{str(name).strip().lstrip('$=!')}`**" for name in allowed)[:1024] or "None", inline=False)
      await ctx.reply(embed=embed, mention_author=False)

    @commands.command()
    async def commandroles(self, ctx, command_name: str):
      await ensure_mod(ctx, "manage_guild")
      command = valid_command_name(command_name)
      custom = database.configured_roles(ctx.guild.id, command.name)
      if custom:
        roles = [get_role(ctx.guild, rid) for rid in custom]
        names = [r.mention for r in roles if r]
        await ctx.reply(f"**Roles allowed to use `${command.name}`:** {', '.join(names) or 'No existing roles'} (server owner/admin bypass)")
      else:
        await ctx.reply(f"`${command.name}` has no custom role list. Default Discord permission: `{command_default_permission(command)}` (server owner/admin bypass).")

    @commands.command()
    async def rolecompare(self, ctx, role1: discord.Role, role2: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      p1 = {name for name, value in role1.permissions if value}
      p2 = {name for name, value in role2.permissions if value}
      common = sorted(p1 & p2)
      only1 = sorted(p1 - p2)
      only2 = sorted(p2 - p1)
      await ctx.reply(
        f"**Role comparison**\n"
        f"**{role1.name} only:** {', '.join(only1) or 'None'}\n"
        f"**{role2.name} only:** {', '.join(only2) or 'None'}\n"
        f"**Shared:** {', '.join(common) or 'None'}"[:1900]
      )

    @commands.command(name="vac")
    async def vacation(self, ctx):
      """Temporarily remove the caller's roles above the server's Member role."""
      if ctx.guild is None or not isinstance(ctx.author, discord.Member):
        raise commands.NoPrivateMessage()
      member = ctx.author
      if not ctx.guild.me.guild_permissions.manage_roles:
        raise commands.BotMissingPermissions(["manage_roles"])

      member_role = ctx.guild.get_role(VAC_MEMBER_ROLE_ID)
      if member_role is None:
        raise commands.BadArgument(
          f"I couldn't find the configured Member role (`{VAC_MEMBER_ROLE_ID}`). Check VAC_MEMBER_ROLE_ID."
        )
      if member_role not in member.roles:
        raise commands.BadArgument(
          "You don't have the `Member` role. Ask a server moderator to assign it before using vacation."
        )

      existing = database.db.execute(
        "SELECT role_ids FROM vacation_snapshots WHERE guild_id=? AND user_id=?",
        (ctx.guild.id, member.id)
      ).fetchone()
      if existing:
        raise commands.BadArgument(
          "Your vacation mode is already active. Use `$unvac` to restore your saved roles first."
        )

      # Preserve every assignable role above Member; @everyone and Member remain.
      removable = [
        role for role in member.roles
        if role != ctx.guild.default_role
        and role != member_role
        and role.position > member_role.position
        and not role.managed
      ]
      unmanageable = [role for role in removable if role >= ctx.guild.me.top_role]
      if unmanageable:
        names = ", ".join(role.name for role in unmanageable[:5])
        raise commands.BadArgument(
          f"I cannot remove these roles because they are at or above my highest role: {names}. "
          "Move my bot role higher in Server Settings → Roles, then try again."
        )

      role_ids = [role.id for role in removable]
      database.db.execute(
        "INSERT INTO vacation_snapshots (guild_id, user_id, role_ids) VALUES (?, ?, ?)",
        (ctx.guild.id, member.id, json.dumps(role_ids))
      )
      database.db.commit()

      if removable:
        await member.remove_roles(*removable, reason=f"Vacation mode enabled by {member}")
      await ctx.reply(
        f"🌴 Vacation mode enabled for {member.mention}. "
        f"Removed **{len(removable)}** role(s); your `Member` role was kept. "
        "Use `$unvac` when you return to restore your saved roles."
      )

    @commands.command(name="unvac")
    async def unvacation(self, ctx):
      """Restore the caller's saved roles from vacation mode."""
      if ctx.guild is None or not isinstance(ctx.author, discord.Member):
        raise commands.NoPrivateMessage()
      member = ctx.author
      if not ctx.guild.me.guild_permissions.manage_roles:
        raise commands.BotMissingPermissions(["manage_roles"])

      row = database.db.execute(
        "SELECT role_ids FROM vacation_snapshots WHERE guild_id=? AND user_id=?",
        (ctx.guild.id, member.id)
      ).fetchone()
      if not row:
        raise commands.BadArgument("You don't have an active vacation record to restore.")

      saved_ids = json.loads(row[0])
      roles_to_restore = []
      skipped = []
      for role_id in saved_ids:
        role = ctx.guild.get_role(role_id)
        if role is None or role.managed or role >= ctx.guild.me.top_role:
          skipped.append(str(role_id))
          continue
        if role not in member.roles:
          roles_to_restore.append(role)

      if roles_to_restore:
        await member.add_roles(*roles_to_restore, reason=f"Vacation mode ended by {member}")

      # Keep the snapshot if Discord rejects the restoration so it can be retried.
      database.db.execute(
        "DELETE FROM vacation_snapshots WHERE guild_id=? AND user_id=?",
        (ctx.guild.id, member.id)
      )
      database.db.commit()

      result = f"🌴 Welcome back, {member.mention}! Restored **{len(roles_to_restore)}** role(s)."
      if skipped:
        result += f"\n⚠️ Skipped **{len(skipped)}** role(s) that no longer exist or that I cannot manage."
      await ctx.reply(result)

    @commands.command(name="mvac")
    async def mvac(self, ctx):
      """Owner-only: remove every eligible member's roles above the configured Member role."""
      await require_guild_owner(ctx)
      member_role = ctx.guild.get_role(VAC_MEMBER_ROLE_ID)
      if member_role is None:
        raise commands.BadArgument(
          f"I couldn't find the configured Member role (`{VAC_MEMBER_ROLE_ID}`)."
        )

      if member_role >= ctx.guild.me.top_role:
        raise commands.BadArgument(
          "My highest role must be above the `Member` role and every role I need to remove."
        )

      await ctx.reply(
        "⏳ Starting server-wide role cleanup. I'll preserve `@everyone` and `Member`, "
        "skip bots and the server owner, and save restorable role snapshots."
      )

      processed = 0
      skipped = 0
      failed = 0

      async for member in ctx.guild.fetch_members(limit=None):
        if member.bot or member.id == ctx.guild.owner_id or member_role not in member.roles:
          skipped += 1
          continue

        already_saved = database.db.execute(
          "SELECT 1 FROM mass_vacation_snapshots WHERE guild_id=? AND user_id=?",
          (ctx.guild.id, member.id)
        ).fetchone()
        personal_vacation = database.db.execute(
          "SELECT 1 FROM vacation_snapshots WHERE guild_id=? AND user_id=?",
          (ctx.guild.id, member.id)
        ).fetchone()
        if already_saved or personal_vacation:
          skipped += 1
          continue

        removable = [
          role for role in member.roles
          if role != ctx.guild.default_role
          and role != member_role
          and role.position > member_role.position
          and not role.managed
          and role < ctx.guild.me.top_role
        ]
        role_ids = [role.id for role in removable]

        # Save first, so a disconnect or API error never loses the restore list.
        database.db.execute(
          "INSERT INTO mass_vacation_snapshots (guild_id,user_id,role_ids) VALUES (?,?,?)",
          (ctx.guild.id, member.id, json.dumps(role_ids))
        )
        database.db.commit()

        if not removable:
          processed += 1
          continue

        try:
          await member.remove_roles(*removable, reason=f"Server-wide vacation by owner {ctx.author}")
          processed += 1
        except discord.HTTPException:
          failed += 1

      await ctx.send(
        f"✅ Server-wide vacation finished.\n"
        f"Members processed: **{processed}**\n"
        f"Skipped (bots, owner, no Member role, or already in vacation): **{skipped}**\n"
        f"Failed API updates: **{failed}**\n"
        "Use `$munvac` to restore saved roles."
      )

    @commands.command(name="munvac")
    async def munvac(self, ctx):
      """Owner-only: restore role snapshots from the server-wide vacation."""
      await require_guild_owner(ctx)
      rows = database.db.execute(
        "SELECT user_id, role_ids FROM mass_vacation_snapshots WHERE guild_id=?",
        (ctx.guild.id,)
      ).fetchall()
      if not rows:
        return await ctx.reply("There are no saved server-wide vacation roles to restore.")

      await ctx.reply(f"⏳ Restoring saved roles for **{len(rows)}** member(s).")
      restored_members = 0
      restored_roles = 0
      skipped = 0
      failed = 0

      for user_id, role_json in rows:
        member = ctx.guild.get_member(user_id)
        if member is None:
          try:
            member = await ctx.guild.fetch_member(user_id)
          except discord.NotFound:
            skipped += 1
            continue
          except discord.HTTPException:
            failed += 1
            continue

        roles_to_restore = []
        for role_id in json.loads(role_json):
          role = ctx.guild.get_role(role_id)
          if role is None or role.managed or role >= ctx.guild.me.top_role:
            skipped += 1
            continue
          if role not in member.roles:
            roles_to_restore.append(role)

        if roles_to_restore:
          try:
            await member.add_roles(
              *roles_to_restore,
              reason=f"Server-wide vacation undo by owner {ctx.author}"
            )
            restored_roles += len(roles_to_restore)
            restored_members += 1
          except discord.HTTPException:
            failed += 1
            continue

        database.db.execute(
          "DELETE FROM mass_vacation_snapshots WHERE guild_id=? AND user_id=?",
          (ctx.guild.id, user_id)
        )
        database.db.commit()

      await ctx.send(
        f"✅ Server-wide restoration finished.\n"
        f"Members with roles restored: **{restored_members}**\n"
        f"Roles restored: **{restored_roles}**\n"
        f"Skipped items: **{skipped}**\n"
        f"Failed updates: **{failed}**"
      )

    @commands.hybrid_command(description='Set or view the higher-rank moderation warning.')
    async def stupid(self, ctx, *, message: Optional[str] = None):
      """Server owner sets or views the message used when someone tries to ban/mute a higher rank."""
      if ctx.guild is None:
        raise commands.NoPrivateMessage()
      if ctx.author.id != ctx.guild.owner_id:
        raise commands.CheckFailure("Only the server owner can configure this message.")

      if message is None:
        row = database.db.execute(
          "SELECT message FROM stupid_messages WHERE guild_id=?",
          (ctx.guild.id,)
        ).fetchone()
        current = row[0] if row else (
          "You cannot ban or mute someone with an equal or higher role."
        )
        return await ctx.reply(f"**Current `$stupid` response:**\n{current}")

      if len(message) > 1800:
        raise commands.BadArgument("Keep the custom response under 1800 characters.")
      database.db.execute(
        "INSERT INTO stupid_messages (guild_id, message) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET message=excluded.message",
        (ctx.guild.id, message)
      )
      database.db.commit()
      await ctx.reply("✅ Custom higher-rank warning message saved.")

    @commands.hybrid_command(description='Set or view the higher-rank role-change warning.')
    async def rolemsg(self, ctx, *, message: Optional[str] = None):
      """Server owner sets or views the custom response for higher-rank role actions."""
      if ctx.guild is None:
        raise commands.NoPrivateMessage()
      if ctx.author.id != ctx.guild.owner_id:
        raise commands.CheckFailure("Only the server owner can configure this message.")

      if message is None:
        row = database.db.execute(
          "SELECT message FROM role_messages WHERE guild_id=?",
          (ctx.guild.id,)
        ).fetchone()
        current = row[0] if row else (
          "You cannot change the roles of someone with an equal or higher role."
        )
        return await ctx.reply(f"**Current `$rolemsg` response:**\n{current}")

      if len(message) > 1800:
        raise commands.BadArgument("Keep the custom response under 1800 characters.")
      database.db.execute(
        "INSERT INTO role_messages (guild_id, message) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET message=excluded.message",
        (ctx.guild.id, message)
      )
      database.db.commit()
      await ctx.reply("✅ Custom role warning message saved.")

    @commands.hybrid_command(name="say", description="Make the bot send a message.")
    @commands.guild_only()
    async def say(self, ctx, *, message: str):
      await ensure_mod(ctx, "manage_messages")
      clean_text = (message or "")[:1900]
      if not clean_text.strip():
        raise commands.BadArgument("Please provide a message to send.")
      await _send_say_style_message(ctx, content=clean_text)

    @commands.command(
      name="spam",
      help="Bot: repeat a message in this channel.",
    )
    async def spam(self, ctx, count: int, *, message: str):
      # Auto-delete the invoking command message immediately
      if ctx.message:
        try:
          await ctx.message.delete()
        except Exception:
          pass

      author_id = getattr(ctx.author, "id", None)
      if not (is_owner_or_staff(author_id) or is_main_owner(ctx.author)):
        return await ctx.send("⛔ Only the Main Owner or Bot staff can use this command.", delete_after=6)

      is_owner = author_id == OWNER_ID or is_main_owner(ctx.author)
      max_limit = SPAM_OWNER_LIMIT if is_owner else SPAM_STAFF_LIMIT

      if not 1 <= count <= max_limit:
        if is_owner:
          return await ctx.send("Choose a count from **1 to 10,000**.", delete_after=6)
        return await ctx.send("Choose a count from **1 to 20** (Bot limit: 20; Primary Owner limit: 10,000).", delete_after=6)

      message = message.strip()
      if not message:
        return await ctx.send(f"Usage: `{ctx.prefix}spam 5 @user Hello there!`", delete_after=6)

      if ctx.channel.id in _spam_stop and not _spam_stop[ctx.channel.id].is_set():
        return await ctx.send("A spam run is already active here. Use `spamstop` first.", delete_after=6)

      stop = asyncio.Event()
      _spam_stop[ctx.channel.id] = stop
      allowed = discord.AllowedMentions(everyone=True, roles=True, users=True, replied_user=False)
      try:
        for _ in range(count):
          if stop.is_set():
            break
          try:
            await ctx.channel.send(message[:2000], allowed_mentions=allowed, delete_after=5)
          except discord.Forbidden:
            await ctx.send("⚠️ I can't send messages here (missing permissions). Stopped.", delete_after=8)
            break
          except discord.HTTPException:
            await asyncio.sleep(2)  # rate-limited / transient error: pause, then continue
            continue
          await asyncio.sleep(SPAM_INTERVAL)
      finally:
        _spam_stop.pop(ctx.channel.id, None)

    @commands.command(name="spamstop", help="Bot: stop the active spam run in this channel.")
    async def spamstop(self, ctx):
      if ctx.message:
        try:
          await ctx.message.delete()
        except Exception:
          pass
      if not (is_owner_or_staff(ctx.author.id) or is_main_owner(ctx.author)):
        return await ctx.send("⛔ Only the Main Owner or Bot staff can use this command.", delete_after=6)
      event = _spam_stop.get(ctx.channel.id)
      if event:
        event.set()
        await ctx.send("🛑 Spam stopped.", delete_after=5)
      else:
        await ctx.send("No active spam run in this channel.", delete_after=5)

    @commands.command(name="an", help="Announce: ping @everyone and send your message.")
    @commands.guild_only()
    async def an(self, ctx, *, message: str):
      await ensure_mod(ctx, "mention_everyone")
      if ctx.message:
        try:
          await ctx.message.delete()
        except Exception:
          pass
      await ctx.send(
        f"@everyone\n{message.strip()}"[:2000],
        allowed_mentions=discord.AllowedMentions(everyone=True, roles=True, users=True),
      )

    @commands.hybrid_command(name="roles", description="List all server roles.")
    @commands.guild_only()
    async def roles(self, ctx):
      lines = [f"{role.mention} — `{role.id}`" for role in reversed(ctx.guild.roles) if not role.is_default()]
      if not lines:
        return await ctx.send("No roles found.", allowed_mentions=discord.AllowedMentions.none())
      chunk = []
      chunk_len = 0
      for line in lines:
        add_len = len(line) + (1 if chunk else 0)
        if chunk and chunk_len + add_len > 1900:
          await ctx.send("\n".join(chunk), allowed_mentions=discord.AllowedMentions.none())
          chunk = [line]
          chunk_len = len(line)
        else:
          chunk.append(line)
          chunk_len += add_len
      if chunk:
        await ctx.send("\n".join(chunk), allowed_mentions=discord.AllowedMentions.none())

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(name="banner", description="Show a member's server banner or profile banner.")
    @commands.guild_only()
    async def banner(self, ctx, member: Optional[discord.Member] = None):
      member = member or ctx.author
      user = await bot.fetch_user(member.id)
      asset = getattr(user,"banner",None)
      if not asset:
        return await ctx.reply("This member doesn't have a profile banner available.")
      embed = discord.Embed(title=f"{member}'s banner",colour=_theme_colour("accent_primary"))
      embed.set_image(url=asset.url)
      await ctx.reply(embed=embed)

    @discord.app_commands.describe(emoji='The custom emoji to add, or leave empty when replying to a message.')
    @commands.hybrid_command(name="steal", description="Add a custom emoji from a message or direct emoji mention to this server.")
    @commands.guild_only()
    async def steal(self, ctx, emoji: Optional[str] = None):
      await ensure_mod(ctx, "manage_emojis_and_stickers")

      # Check the bot's own permission separately from the invoking member's permission.
      bot_member = ctx.guild.me or ctx.guild.get_member(bot.user.id)
      if bot_member is None or not bot_member.guild_permissions.manage_emojis_and_stickers:
        return await ctx.reply("❌ I need the **Manage Expressions** permission in this server to add emojis or stickers.")

      message = None
      cmd_msg = getattr(ctx, "message", None)
      if cmd_msg is not None and cmd_msg.reference:
        message = cmd_msg.reference.resolved
        if message is None and cmd_msg.reference.message_id:
          try:
            message = await ctx.channel.fetch_message(cmd_msg.reference.message_id)
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return await ctx.reply("❌ I couldn't read the message you replied to. Check my **Read Message History** permission.")

      if emoji is None and message is None:
        return await ctx.reply("Use `$steal <custom emoji>` or reply to a message containing a custom emoji/sticker and use `$steal`.")

      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()

      def explain_discord_error(exc):
        code = getattr(exc, "code", None)
        status = getattr(exc, "status", None)
        if code == 50013 or status == 403:
          return "I don't have permission to manage expressions. Give me **Manage Expressions**."
        if code == 30008:
          return "This server has reached its custom emoji limit. Remove an unused emoji or increase the server's available slots."
        if code == 30007:
          return "This server has reached its sticker limit."
        if code == 50035:
          return "Discord rejected the uploaded file or emoji data. The source may be unsupported or invalid."
        return f"Discord rejected the request (HTTP {status or 'unknown'}, error {code or 'unknown'})."

      async def add_custom_emoji(name, emoji_id, animated):
        asset_url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{'gif' if animated else 'png'}"
        try:
          timeout = aiohttp.ClientTimeout(total=15)
          async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "NebulaManager/1.0"}) as session:
            async with session.get(asset_url) as response:
              if response.status >= 400:
                raise aiohttp.ClientError(f"HTTP {response.status}")
              data = await response.read()

          created = await ctx.guild.create_custom_emoji(
            name=name,
            image=data,
            reason=f"Emoji added by {ctx.author}"
          )
          await ctx.send(f"✅ Added {created}.")
          return True
        except (aiohttp.ClientError, asyncio.TimeoutError):
          await ctx.send(f"❌ Couldn't download `{name}` from Discord's emoji CDN.")
        except discord.HTTPException as exc:
          await ctx.send(f"❌ Couldn't add `{name}`. {explain_discord_error(exc)}")
        except Exception as exc:
          await ctx.send(f"❌ Couldn't add `{name}` ({type(exc).__name__}).")
        return False

      if emoji:
        match = re.fullmatch(r"<(a?):([A-Za-z0-9_]{2,32}):([0-9]{15,22})>", emoji.strip())
        if not match:
          return await ctx.reply("Use a **custom Discord emoji** such as `<:name:id>` or reply to a message containing one. Standard Unicode emoji cannot be imported as server custom emojis.")
        animated, name, emoji_id = match.groups()
        return await add_custom_emoji(name, emoji_id, bool(animated))

      added = 0
      failed = 0
      custom_matches = list(re.finditer(r"<(a?):([A-Za-z0-9_]{2,32}):([0-9]{15,22})>", message.content or ""))
      for match in custom_matches:
        animated, name, emoji_id = match.groups()
        if await add_custom_emoji(name, emoji_id, bool(animated)):
          added += 1
        else:
          failed += 1

      for sticker in message.stickers:
        try:
          fmt = getattr(sticker, "format", None)
          if fmt == discord.StickerFormatType.lottie:
            failed += 1
            await ctx.send(f"❌ Couldn't add sticker **{sticker.name}**. Built-in Lottie stickers cannot be uploaded as custom server stickers.")
            continue

          fetched_sticker = None
          try:
            fetched_sticker = await sticker.fetch()
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            fetched_sticker = None

          sticker_description = (getattr(fetched_sticker, "description", None) or "Copied sticker")[:100]
          sticker_emoji = getattr(fetched_sticker, "emoji", None) or "🙂"
          ext = getattr(fmt, "file_extension", None) or "png"
          sticker_file = await sticker.to_file(filename=f"sticker.{ext}")

          created = await ctx.guild.create_sticker(
            name=sticker.name[:30],
            description=sticker_description,
            emoji=sticker_emoji,
            file=sticker_file,
            reason=f"Sticker copied by {ctx.author}"
          )
          await ctx.send(f"✅ Added sticker **{created.name}**.")
          added += 1
        except discord.HTTPException as exc:
          failed += 1
          await ctx.send(f"❌ Couldn't add sticker **{sticker.name}**. {explain_discord_error(exc)}")
        except Exception as exc:
          failed += 1
          await ctx.send(f"❌ Couldn't add sticker **{sticker.name}** ({type(exc).__name__}).")

      if not custom_matches and not message.stickers:
        await ctx.reply("The replied message doesn't contain a custom Discord emoji or sticker.")
      elif added or failed:
        await ctx.send(f"**Steal summary:** {added} added • {failed} failed.")

    @commands.hybrid_command(name="afk", description="Set your AFK status.")
    @commands.guild_only()
    async def afk(self, ctx, *, reason: str = "AFK"):
      database.db.execute("INSERT INTO afk_status (guild_id,user_id,reason,since) VALUES (?,?,?,?) "
            "ON CONFLICT(guild_id,user_id) DO UPDATE SET reason=excluded.reason,since=excluded.since",
            (ctx.guild.id, ctx.author.id, reason[:250], time.time()))
      database.db.commit()
      await ctx.reply(f"💤 AFK enabled: **{reason[:250]}**.")

    @commands.hybrid_command(name="sticky", description="Set a sticky message in this channel.")
    @commands.guild_only()
    async def sticky(self, ctx, *, message: str):
      await ensure_mod(ctx, "manage_messages")
      message = message.strip()
      if not message:
        raise commands.BadArgument("Please provide a message to stick.")
      if len(message) > 1900:
        raise commands.BadArgument("Sticky messages must be 1900 characters or fewer.")
      previous = database.db.execute(
        "SELECT message_id FROM sticky_messages WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      if previous and previous[0]:
        try:
          old_message = await ctx.channel.fetch_message(previous[0])
          await old_message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          pass
      sticky_message = await ctx.channel.send(
        message, allowed_mentions=discord.AllowedMentions.none()
      )
      database.db.execute(
        "INSERT INTO sticky_messages (guild_id,channel_id,content,message_id) VALUES (?,?,?,?) "
        "ON CONFLICT(guild_id,channel_id) DO UPDATE SET content=excluded.content,message_id=excluded.message_id",
        (ctx.guild.id, ctx.channel.id, message, sticky_message.id)
      )
      database.db.commit()
      await ctx.reply("📌 Sticky message set for this channel.", mention_author=False)

    @commands.hybrid_command(name="unsticky", description="Remove the sticky message from this channel.")
    @commands.guild_only()
    async def unsticky(self, ctx):
      await ensure_mod(ctx, "manage_messages")
      row = database.db.execute(
        "SELECT message_id FROM sticky_messages WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      ).fetchone()
      if not row:
        return await ctx.reply("ℹ️ There is no sticky message set in this channel.", mention_author=False)
      if row[0]:
        try:
          sticky_message = await ctx.channel.fetch_message(row[0])
          await sticky_message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          pass
      database.db.execute(
        "DELETE FROM sticky_messages WHERE guild_id=? AND channel_id=?",
        (ctx.guild.id, ctx.channel.id)
      )
      database.db.commit()
      await ctx.reply("✅ Sticky message removed from this channel.", mention_author=False)

    @discord.app_commands.describe(channel='The text channel to configure.')
    @commands.hybrid_command(name="suggestchannel", description="Set the server suggestion channel.")
    @commands.guild_only()
    async def suggest_channel(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT OR REPLACE INTO suggestion_settings (guild_id,channel_id) VALUES (?,?)",
            (ctx.guild.id, channel.id))
      database.db.commit()
      await ctx.reply(f"✅ Suggestion channel set to {channel.mention}.")

    @commands.hybrid_command(name="suggest", description="Post a suggestion in the channel where you use the command.")
    @commands.guild_only()
    async def suggest(self, ctx, *, suggestion: str):
      try:
        text, image_url = _extract_suggestion_text_and_image(ctx, suggestion)
      except commands.BadArgument as exc:
        return await ctx.reply(f"❌ {exc}", mention_author=False)
      await _post_suggestion_embed(ctx, title="💡 New Suggestion", description=text, image_url=image_url)

    @commands.command(name="promolimit", help="Configure a promotion limit: $promolimit @promoter_role @maximum_role.")
    @commands.guild_only()
    async def promo_rules_command(self, ctx, first: discord.Role, second: discord.Role):
      await ensure_mod(ctx,"manage_roles")
      if isinstance(second, discord.Role):
        database.db.execute("INSERT INTO shop_promo_rules(guild_id,promoter_role_id,max_role_id) VALUES (?,?,?) ON CONFLICT(guild_id,promoter_role_id) DO UPDATE SET max_role_id=excluded.max_role_id",
                   (ctx.guild.id,first.id,second.id))
        database.db.commit()
        return await ctx.reply(f"✅ Members with {first.mention} may promote eligible members up to {second.mention}.")
      await ctx.reply("Usage: `$promolimit @promoter_role @maximum_role` to configure the promotion limit.")

    @commands.command(name="promolist", help="List configured promotion rules.")
    @commands.guild_only()
    async def promo_list_command(self, ctx):
      rows=database.db.execute("SELECT promoter_role_id,max_role_id FROM shop_promo_rules WHERE guild_id=?",(ctx.guild.id,)).fetchall()
      if not rows:
        return await ctx.reply("No promotion rules configured.")
      lines=[]
      for a,b in rows:
        ra=ctx.guild.get_role(a); rb=ctx.guild.get_role(b)
        lines.append(f"{ra.mention if ra else a} → maximum {rb.mention if rb else b}")
      await ctx.reply("📈 **Promotion rules**\n"+"\n".join(lines))

    @commands.hybrid_command(description='Send a purple embed containing your message.')
    async def embed(self, ctx, *, message: str):
      """Send a purple embed containing only the supplied message."""
      await ensure_mod(ctx, "manage_messages")
      if len(message) > 4000:
        raise commands.BadArgument("Embed message must be 4000 characters or less.")
      card = discord.Embed(description=message, color=_theme_colour("accent_primary"))
      card.set_footer(text="Nebula Manager")
      await _send_say_style_message(ctx, embed=card)

    @discord.app_commands.describe(user_id='The Discord user ID.', duration='How long it lasts, such as 10m, 2h, or 1d.')
    @commands.hybrid_command(description='Temporarily ban a user for the selected duration.')
    async def tempban(self, ctx, user_id: int, duration: str, *, reason="No reason provided"):
      await ensure_mod(ctx, "ban_members")
      delta = parse_duration(duration)
      if delta > timedelta(days=365):
        raise commands.BadArgument("Temporary ban cannot exceed 365 days.")
      await ctx.guild.ban(discord.Object(id=user_id), reason=f"Temporary ban by {ctx.author}: {reason}")
      database.db.execute("INSERT OR REPLACE INTO tempbans VALUES (?,?,?)",
            (ctx.guild.id, user_id, time.time()+delta.total_seconds()))
      database.db.commit()
      await ctx.reply(f"⛔ Banned user `{user_id}` for `{duration}`. Automatic unban is scheduled.")

    @discord.app_commands.describe(member='The server member this command applies to.', role='The role to add, remove, or configure.', duration='How long it lasts, such as 10m, 2h, or 1d.')
    @commands.hybrid_command(description='Give a member a role temporarily.')
    async def temprole(self, ctx, member: discord.Member, role: discord.Role, duration: str):
      """Give a member a role temporarily, then remove it automatically."""
      await ensure_mod(ctx, "manage_roles")
      seconds = parse_interval(duration)
      if role.is_default() or role.managed:
        raise commands.BadArgument("That role cannot be assigned manually.")
      if role >= ctx.guild.me.top_role:
        raise commands.BadArgument("The bot's highest role must be above that role.")
      if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
        raise commands.BadArgument("Your highest role must be above that role.")
      await member.add_roles(role, reason=f"Temporary role by {ctx.author} for {duration}")
      database.db.execute(
        "INSERT INTO temporary_roles (guild_id,user_id,role_id,remove_at) VALUES (?,?,?,?) "
        "ON CONFLICT(guild_id,user_id,role_id) DO UPDATE SET remove_at=excluded.remove_at",
        (ctx.guild.id, member.id, role.id, time.time() + seconds)
      )
      database.db.commit()
      expires = int(time.time() + seconds)
      await ctx.reply(
        f"✅ Gave {role.mention} to {member.mention} for `{duration}`. "
        f"It expires <t:{expires}:R> (<t:{expires}:f>)."
      )

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(description="List a member's active temporary roles.")
    async def temproles(self, ctx, member: discord.Member):
      """Show a member's active temporary roles."""
      await ensure_mod(ctx, "manage_roles")
      rows = database.db.execute(
        "SELECT role_id,remove_at FROM temporary_roles WHERE guild_id=? AND user_id=? ORDER BY remove_at",
        (ctx.guild.id, member.id)
      ).fetchall()
      if not rows:
        return await ctx.reply(f"{member.mention} has no active temporary roles.")
      lines = []
      for role_id, remove_at in rows:
        role = ctx.guild.get_role(role_id)
        lines.append(f"• {role.mention if role else f'Unknown role `{role_id}`'} — <t:{int(remove_at)}:R>")
      await ctx.reply(f"**Temporary roles for {member}:**\n" + "\n".join(lines))

    @commands.hybrid_command(description='List current server bans.')
    async def bans(self, ctx):
      await ensure_mod(ctx, "ban_members")
      async def _load_bans():
        entries = [entry async for entry in ctx.guild.bans(limit=100)]
        result = []
        for entry in entries:
          reason = (getattr(entry, "reason", None) or "").strip()
          line = f"• **{entry.user}** (`{entry.user.id}`)"
          if reason:
            line += f" — *{reason[:80]}*"
          result.append(line)
        return result
      view = ModListPagerView(ctx.author.id, "🔨 Server Bans", "No banned users found.", _load_bans)
      view.items = await _load_bans()
      view._sync_buttons()
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @commands.hybrid_command(description='List members with active timeouts.')
    async def muted(self, ctx):
      await ensure_mod(ctx, "moderate_members")
      async def _load_muted():
        timed = [m for m in ctx.guild.members if m.is_timed_out()]
        result = []
        for m in timed:
          until = getattr(m, "timed_out_until", None)
          line = f"• {m.mention} (`{m.id}`)"
          if until is not None:
            line += f" — expires <t:{int(until.timestamp())}:R>"
          result.append(line)
        return result
      view = ModListPagerView(ctx.author.id, "🔇 Timed-Out Members", "No members are currently timed out.", _load_muted)
      view.items = await _load_muted()
      view._sync_buttons()
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @discord.app_commands.describe(
      member='The server member this command applies to.',
      role='Optional: the role to remove. Leave empty to remove their highest manageable role.'
    )
    @commands.hybrid_command(
      description='Remove a member’s highest manageable role, or remove a specific role.'
    )
    async def demo(self, ctx, member: discord.Member, role: discord.Role = None):
      """Remove a member's highest manageable role, or a specified role."""
      await ensure_mod(ctx, "manage_roles")
      await hierarchy_check(ctx, member)

      bot_member = ctx.guild.me
      if bot_member is None:
        raise commands.BadArgument("I could not verify my role hierarchy in this server.")

      if role is None:
        manageable_roles = [
          r for r in member.roles
          if not r.is_default() and not r.managed and r < bot_member.top_role
        ]
        if not manageable_roles:
          raise commands.BadArgument(
            "This member has no role that I can remove. Check that my highest role is above their roles."
          )
        role = max(manageable_roles, key=lambda r: r.position)
      else:
        if role not in member.roles:
          raise commands.BadArgument(f"{member.mention} does not have {role.mention}.")
        if role.is_default() or role.managed or role >= bot_member.top_role:
          raise commands.BadArgument("That role cannot be managed by me.")

      await member.remove_roles(role, reason=f"Demo role removal by {ctx.author}")
      await ctx.reply(f"➖ Removed {role.mention} from {member.mention}.")
      await send_action_log(
        ctx.guild, "role_channel_id", "➖ Member Demoted", ctx.author, member,
        f"**Role removed:** {role.mention}", _theme_colour("warning")
      )

    @discord.app_commands.describe(member='The server member this command applies to.', role='The role to add, remove, or configure.')
    @commands.hybrid_command(description='Promote a member using the configured role rules.')
    async def promo(self, ctx, member: discord.Member, role: discord.Role):
      await ensure_mod(ctx, "manage_roles")
      await hierarchy_check(ctx, member)
      if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
        raise commands.BadArgument("That role cannot be assigned by me.")
      await member.add_roles(role, reason=f"Promotional role granted by {ctx.author}")
      await ctx.reply(f"🎉 Gave promotional role {role.mention} to {member.mention}.")
      await send_action_log(ctx.guild,"role_channel_id","🎉 Member Promoted",ctx.author,member,f"**Role added:** {role.mention}",_theme_colour("success"))

    @commands.command(help="List the bot commands a role is allowed to use.")
    async def permsfor(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      available = []
      for cmd in sorted(bot.commands, key=lambda c: c.name):
        if not cmd.hidden and not cmd.parent and await can_role_use_command(ctx.guild, role, cmd):
          available.append(f"{PREFIX}{cmd.name}")
      await send_role_command_list(ctx, role, available)

    @commands.command()
    async def ultraimmune(self, ctx, action: str, role: discord.Role = None):
      await ensure_mod(ctx, "manage_guild")
      action = action.lower()
      if action == "list":
        rows = database.db.execute("SELECT role_id FROM ultraimmune_roles WHERE guild_id=?", (ctx.guild.id,)).fetchall()
        mentions = [ctx.guild.get_role(row[0]).mention for row in rows if ctx.guild.get_role(row[0])]
        return await ctx.reply("**Ultraimmune roles:** " + (", ".join(mentions) or "None"))
      if role is None or action not in {"add", "remove"}:
        raise commands.BadArgument("Use `$ultraimmune add @role`, `$ultraimmune remove @role`, or `$ultraimmune list`.")
      if role.is_default() or role.managed:
        raise commands.BadArgument("That role cannot be configured.")
      if action == "add":
        database.db.execute("INSERT OR IGNORE INTO ultraimmune_roles VALUES (?,?)", (ctx.guild.id, role.id))
      else:
        database.db.execute("DELETE FROM ultraimmune_roles WHERE guild_id=? AND role_id=?", (ctx.guild.id, role.id))
      database.db.commit()
      await ctx.reply(f"✅ {role.mention} {'can now bypass' if action == 'add' else 'can no longer bypass'} message filters.")

    @commands.hybrid_group(invoke_without_command=True)
    async def filter(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      await ctx.reply("Use `$filter add <word>`, `$filter remove <word>`, or `$filter list`. For phrase filters, use `$filter add message <text>` and `$filter remove message <text>`.")

    @filter.command(name="add")
    async def filter_add(self, ctx, *, entry: str):
      await ensure_mod(ctx, "manage_guild")
      parts = entry.strip().split(maxsplit=1)
      if parts and parts[0].lower() in {"word", "message"} and len(parts) == 2:
        kind, phrase = parts[0].lower(), parts[1]
      else:
        kind, phrase = "word", entry
      phrase = phrase.strip().lower()
      if not phrase or len(phrase) > 250:
        raise commands.BadArgument("Filter entry must be 1–250 characters.")
      database.db.execute("INSERT OR IGNORE INTO blocked_terms VALUES (?,?,?)", (ctx.guild.id, kind, phrase))
      database.db.commit()
      await ctx.reply(f"🚫 Added {kind} filter: `{phrase}`")

    @filter.command(name="remove")
    async def filter_remove(self, ctx, *, entry: str):
      await ensure_mod(ctx, "manage_guild")
      parts = entry.strip().split(maxsplit=1)
      if parts and parts[0].lower() in {"word", "message"} and len(parts) == 2:
        kind, phrase = parts[0].lower(), parts[1]
      else:
        kind, phrase = "word", entry
      cur = database.db.execute("DELETE FROM blocked_terms WHERE guild_id=? AND kind=? AND phrase=?",
            (ctx.guild.id, kind, phrase.strip().lower()))
      database.db.commit()
      await ctx.reply(f"✅ Removed {kind} filter entry if it existed.")

    @filter.command(name="list")
    async def filter_list(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      rows = database.db.execute("SELECT kind,phrase FROM blocked_terms WHERE guild_id=? ORDER BY kind,phrase",
               (ctx.guild.id,)).fetchall()
      lines = [f"• {kind}: `{phrase[:120]}`" for kind, phrase in rows]
      output = "**Active filters:**\n" + ("\n".join(lines) or "None")
      if len(output) > 1900:
        output = output[:1900].rsplit("\n", 1)[0] + f"\n… (showing subset of {len(rows)} filter(s))"
      await ctx.reply(output, allowed_mentions=discord.AllowedMentions.none())

    @discord.app_commands.describe(channel='The text channel to configure.', interval='How often to run the reset, such as 12h or 1d.')
    @commands.hybrid_command(description='Schedule recurring resets for a text channel.')
    async def autoreset(self, ctx, channel: discord.TextChannel, interval: str):
      await ensure_mod(ctx, "manage_channels")
      seconds = parse_interval(interval)
      if channel.guild.id != ctx.guild.id:
        raise commands.BadArgument("Choose a channel from this server.")
      database.db.execute("INSERT OR REPLACE INTO autoresets VALUES (?,?,?,?)",
            (ctx.guild.id, channel.id, seconds, time.time()+seconds))
      database.db.commit()
      await ctx.reply(f"⏱️ Automatic reset enabled for {channel.mention} every `{interval}`. Use `$autoresetoff {channel.id}` to stop it.")

    @discord.app_commands.describe(channel_id='The ID of the channel to configure.')
    @commands.hybrid_command(description='Disable scheduled resets for a channel.')
    async def autoresetoff(self, ctx, channel_id: int):
      await ensure_mod(ctx, "manage_channels")
      database.db.execute("DELETE FROM autoresets WHERE guild_id=? AND channel_id=?", (ctx.guild.id, channel_id))
      database.db.commit()
      await ctx.reply("✅ Automatic reset disabled for that channel.")

    @discord.app_commands.describe(channel='The text channel to recreate.')
    @commands.hybrid_command(name="nuke", description='Recreate a text channel and post a refresh notice.')
    async def nuke(self, ctx, channel: discord.TextChannel = None):
      await ensure_mod(ctx, "manage_channels")
      channel = channel or ctx.channel
      if not isinstance(channel, discord.TextChannel):
        raise commands.BadArgument("Only text channels can be recreated.")

      old_id = channel.id
      if channel.id == ctx.channel.id:
        await ctx.reply("💥 **Recreating channel...**")
        await asyncio.sleep(1)

      new_channel = await reset_text_channel(channel, ctx.author, send_notice=False)
      embed = discord.Embed(
        title="☢️ Channel Nuked",
        description=f"This channel was nuked by {ctx.author.mention}. **Fresh start!**",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow()
      )
      embed.add_field(
        name="📌 Details",
        value=f"**Channel:** {new_channel.mention}\n**Permissions and settings:** Preserved",
        inline=False
      )
      embed.set_footer(text=f"Nebula Manager • Previous ID: {old_id}")
      await new_channel.send(embed=embed)

    @commands.command(
      name="dlt",
      help="Permanently delete a channel after a 5-second cancellable countdown. Usage: `$dlt [#channel]` (defaults to current channel).",
    )
    @commands.guild_only()
    async def dlt(self, ctx, channel: Optional[discord.abc.GuildChannel] = None):
      await ensure_mod(ctx, "manage_channels")
      target = channel or ctx.channel
      if target is None or not hasattr(target, "delete"):
        raise commands.BadArgument("Please specify a valid server channel to delete.")
      me = getattr(ctx.guild, "me", None)
      if me is not None and hasattr(target, "permissions_for"):
        if not target.permissions_for(me).manage_channels:
          return await ctx.reply(
            f"❌ I'm missing the **Manage Channels** permission for **#{target.name}**.",
            mention_author=False,
          )

      if target.id in pending_channel_deletions and not pending_channel_deletions[target.id].done():
        return await ctx.reply(
          f"⏳ Deletion for **#{target.name}** is already counting down. Click **Cancel Deletion** to stop it.",
          mention_author=False,
        )

      target_id = target.id
      target_name = target.name
      deleting_current = target_id == ctx.channel.id
      countdown_embed = discord.Embed(
        title="🗑️ Channel Deletion Scheduled",
        description=(
          f"**#{target_name}** (`{target_id}`) will be **permanently deleted** in **5 seconds**.\n"
          "Click **Cancel Deletion** below to stop it."
        ),
        colour=_theme_colour("danger"),
        timestamp=discord.utils.utcnow(),
      )
      countdown_embed.set_footer(text=f"Requested by {ctx.author} • Cannot be undone")
      status_msg = await ctx.reply(
        embed=countdown_embed,
        view=ChannelDeleteCountdownView(target_id, ctx.author.id),
        mention_author=False,
      )

      async def _runner():
        try:
          await asyncio.sleep(5)
          await target.delete(reason=f"Deleted via $dlt by {ctx.author} ({ctx.author.id})")
          try:
            await send_action_log(
              ctx.guild,
              "moderation_channel_id",
              "🗑️ Channel Deleted",
              ctx.author,
              target,
              f"Permanently deleted **#{target_name}** (`{target_id}`) via `$dlt`.",
              _theme_colour("danger"),
            )
          except Exception as log_exc:
            print(f"[DLT LOG ERROR] channel={target_id}: {type(log_exc).__name__}: {log_exc}")
          if not deleting_current:
            try:
              await status_msg.edit(
                embed=discord.Embed(
                  title="🗑️ Channel Deleted",
                  description=f"**#{target_name}** (`{target_id}`) has been permanently deleted by {ctx.author.mention}.",
                  colour=_theme_colour("success"),
                  timestamp=discord.utils.utcnow(),
                ),
                view=None,
              )
            except discord.HTTPException:
              pass
        except asyncio.CancelledError:
          try:
            await status_msg.edit(
              embed=discord.Embed(
                title="✅ Channel Deletion Cancelled",
                description=f"**#{target_name}** (`{target_id}`) was **not** deleted.",
                colour=_theme_colour("success"),
                timestamp=discord.utils.utcnow(),
              ),
              view=None,
            )
          except discord.HTTPException:
            pass
          raise
        except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
          try:
            await status_msg.edit(
              embed=discord.Embed(
                title="❌ Channel Deletion Failed",
                description=f"Couldn't delete **#{target_name}**: `{type(exc).__name__}`.",
                colour=_theme_colour("danger"),
                timestamp=discord.utils.utcnow(),
              ),
              view=None,
            )
          except discord.HTTPException:
            pass
        finally:
          pending_channel_deletions.pop(target_id, None)

      pending_channel_deletions[target_id] = asyncio.create_task(_runner())

    @commands.hybrid_command(
      name="commandlock",
      aliases=["cmdlock", "cmndlock"],
      description="Lock a command for regular members in this server."
    )
    @commands.guild_only()
    async def commandlock(self, ctx, *, command_name: str):
      """Temporarily prevent regular members from using a command in this server."""
      if not is_manager(ctx.author):
        return await ctx.reply(
          "⛔ Only the Main Owner or a Discord administrator can lock commands.",
          mention_author=False
        )

      normalized = command_name.strip().casefold().lstrip("$=! ")
      target = bot.get_command(normalized)
      if target is None:
        raise commands.BadArgument(
          f"I couldn't find `{normalized}`. Use the command's registered name without the prefix."
        )
      if target.qualified_name.casefold() in {
        "commandlock", "commandunlock", "forceon", "forcestop", "botstart"
      }:
        raise commands.BadArgument("That control command cannot be locked.")

      database.db.execute(
        "INSERT OR REPLACE INTO locked_commands (guild_id, command_name, locked_by, locked_at) "
        "VALUES (?,?,?,?)",
        (ctx.guild.id, target.qualified_name.casefold(), ctx.author.id, time.time())
      )
      database.db.commit()
      await ctx.reply(
        f"🔒 Locked `{PREFIX}{target.qualified_name}` for regular members in this server. "
        "The Main Owner and Discord administrators can still use it."
      )

    @commands.hybrid_command(
      name="commandunlock",
      aliases=["cmdunlock", "cmndunlock"],
      description="Unlock a command in this server."
    )
    @commands.guild_only()
    async def commandunlock(self, ctx, *, command_name: str):
      """Restore a command that was previously locked in this server."""
      if not is_manager(ctx.author):
        return await ctx.reply(
          "⛔ Only the Main Owner or a Discord administrator can unlock commands.",
          mention_author=False
        )

      normalized = command_name.strip().casefold().lstrip("$=! ")
      target = bot.get_command(normalized)
      if target is None:
        raise commands.BadArgument(
          f"I couldn't find `{normalized}`. Use the command's registered name without the prefix."
        )

      cur = database.db.execute(
        "DELETE FROM locked_commands WHERE guild_id=? AND command_name=?",
        (ctx.guild.id, target.qualified_name.casefold())
      )
      database.db.commit()
      if cur.rowcount:
        await ctx.reply(f"🔓 Unlocked `{PREFIX}{target.qualified_name}`. Members can use it again.")
      else:
        await ctx.reply(f"`{PREFIX}{target.qualified_name}` wasn't locked in this server.")

    @commands.hybrid_group(
      name="commandalias",
      invoke_without_command=True,
      description="Create and manage server-specific shortcuts for existing prefix commands."
    )
    @commands.guild_only()
    async def commandalias(self, ctx):
      if not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the Main Owner or a Discord administrator can manage command aliases.", mention_author=False)
      await ctx.reply(
        "**Command Alias Manager**\n"
        "`$commandalias add <alias> <command>` — Create a shortcut\n"
        "`$commandalias list` — View this server's shortcuts\n"
        "`$commandalias remove <alias>` — Remove one shortcut\n"
        "`$commandalias clear` — Remove all shortcuts\n\n"
        "Aliases work with prefix commands and retain the original command's permission checks."
      )

    @commandalias.command(name="add", description="Create a shortcut for an existing prefix command.")
    async def commandalias_add(self, ctx, alias: str, *, target_command: str):
      if not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the Main Owner or a Discord administrator can manage command aliases.", mention_author=False)
      alias = alias.strip().casefold().lstrip("$=! ")
      target_command = target_command.strip().casefold().lstrip("$=! ")
      if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", alias):
        raise commands.BadArgument("Alias must start with a letter and contain only letters, numbers, `_` or `-` (maximum 32 characters).")
      if alias in {"help", "commands", "commandalias", "cmndstats", "cmdstats", "commandstats"}:
        raise commands.BadArgument("That alias name is reserved.")
      existing_names = set()
      for registered in bot.walk_commands():
        existing_names.add(registered.name.casefold())
        existing_names.update(str(item).casefold() for item in registered.aliases)
      if alias in existing_names:
        raise commands.BadArgument("That name is already used by a registered command or alias.")
      existing_alias = database.db.execute(
        "SELECT target_command FROM custom_command_aliases WHERE guild_id=? AND alias=?",
        (ctx.guild.id, alias)
      ).fetchone()
      if existing_alias:
        raise commands.BadArgument(f"`{PREFIX}{alias}` already exists and points to `{PREFIX}{existing_alias[0]}`. Remove it first if you want to recreate it.")
      target = bot.get_command(target_command)
      if target is None:
        raise commands.BadArgument(f"I couldn't find `{target_command}`. Use the command's registered name, without the prefix.")
      if target.hidden:
        raise commands.BadArgument("Hidden commands cannot be used as alias targets.")
      database.db.execute(
        "INSERT INTO custom_command_aliases (guild_id,alias,target_command,created_by,created_at) VALUES (?,?,?,?,?)",
        (ctx.guild.id, alias, target.qualified_name.casefold(), ctx.author.id, time.time())
      )
      database.db.commit()
      await ctx.reply(
        f"✅ Created shortcut `{PREFIX}{alias}` → `{PREFIX}{target.qualified_name}`.\n"
        "It will use the original command's permissions and arguments."
      )

    @commandalias.command(name="list", description="List this server's custom command shortcuts.")
    async def commandalias_list(self, ctx):
      if not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the Main Owner or a Discord administrator can manage command aliases.", mention_author=False)
      rows = database.db.execute(
        "SELECT alias,target_command,created_by FROM custom_command_aliases WHERE guild_id=? ORDER BY alias COLLATE NOCASE",
        (ctx.guild.id,)
      ).fetchall()
      embed = discord.Embed(title="🔗 Custom Command Aliases", colour=_theme_colour("accent_primary"))
      if not rows:
        embed.description = "No custom aliases have been created in this server yet."
      else:
        embed.description = "\n".join(
          f"`{PREFIX}{alias}` → `{PREFIX}{target}` · created by <@{creator_id}>"
          for alias, target, creator_id in rows
        )[:4000]
      embed.set_footer(text=f"{len(rows)} alias(es) • Prefix shortcuts")
      await ctx.reply(embed=embed, mention_author=False)

    @commandalias.command(name="remove", description="Remove one custom command shortcut.")
    async def commandalias_remove(self, ctx, alias: str):
      if not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the Main Owner or a Discord administrator can manage command aliases.", mention_author=False)
      alias = alias.strip().casefold().lstrip("$=! ")
      cur = database.db.execute("DELETE FROM custom_command_aliases WHERE guild_id=? AND alias=?", (ctx.guild.id, alias))
      database.db.commit()
      if cur.rowcount:
        await ctx.reply(f"✅ Removed shortcut `{PREFIX}{alias}`.")
      else:
        await ctx.reply(f"No custom shortcut named `{PREFIX}{alias}` was found.")

    @commandalias.command(name="clear", description="Remove all custom command shortcuts from this server.")
    async def commandalias_clear(self, ctx):
      if not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the Main Owner or a Discord administrator can manage command aliases.", mention_author=False)
      cur = database.db.execute("DELETE FROM custom_command_aliases WHERE guild_id=?", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"✅ Removed **{cur.rowcount}** custom command alias(es) from this server.")

    @commands.Cog.listener("on_message_delete")
    async def remember_deleted_message(self, message):
      if not message.guild or message.author.bot:
        return

      attachments = [attachment.url for attachment in message.attachments]
      content = message.content or ""
      if not content and not attachments and not message.embeds:
        return

      entry = {
        "author": message.author,
        "content": content,
        "created_at": message.created_at,
        "deleted_at": discord.utils.utcnow(),
        "attachments": attachments,
        "channel_id": message.channel.id,
        "message_id": message.id,
        "guild_id": message.guild.id,
      }
      _snipe_cache.setdefault(message.channel.id, []).insert(0, entry)
      del _snipe_cache[message.channel.id][50:]

    @commands.hybrid_command(description='Show a deleted message by its position; 1 is the newest.')
    async def snipe(self, ctx, index: int = 1):
      """Show the newest deleted message, or an older one by position."""
      if index < 1:
        return await ctx.reply("Snipe position must be `1` or higher.")
      await send_snipe(ctx, index)

    @commands.command(name="snipeuser", aliases=["su"], help="Browse deleted messages sent by a specific user. Usage: `$snipeuser @user [index]`.")
    async def snipeuser(self, ctx, user: discord.User, index: int = 1):
      if index < 1:
        return await ctx.reply("Snipe position must be `1` or higher.")
      history = [item for item in _snipe_cache.get(ctx.channel.id, []) if getattr(item.get("author"), "id", None) == user.id]
      if not history:
        return await ctx.reply(
          embed=discord.Embed(
            title="📭 No Deleted Messages Found",
            description=f"No saved deleted messages from {user.mention} in {ctx.channel.mention}.",
            color=_theme_colour("warning"),
          ),
          allowed_mentions=discord.AllowedMentions.none(),
        )
      index = max(1, min(index, len(history)))
      label = f"@{user.name}"
      embed = _build_snipe_embed(ctx.channel, history, index)
      embed.title = f"Deleted message {index} • {label}"
      view = SnipePagerView(ctx.author.id, ctx.channel, index, len(history), filter_user_id=user.id, filter_label=label)
      sent = await ctx.reply(embed=embed, view=view, mention_author=True, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=True))
      view.message = sent

    @commands.command(name="snipeall", help="Browse a paginated list of deleted messages in this channel. Usage: `$snipeall [@user]`.")
    async def snipeall(self, ctx, user: Optional[discord.User] = None):
      history = _snipe_cache.get(ctx.channel.id, [])
      filter_label = None
      filter_user_id = None
      if user is not None:
        filter_user_id = user.id
        filter_label = f"@{user.name}"
        history = [item for item in history if getattr(item.get("author"), "id", None) == user.id]
      if not history:
        return await ctx.reply(
          embed=discord.Embed(
            title="📭 No Deleted Messages Found",
            description=(f"No saved deleted messages from {user.mention} in {ctx.channel.mention}." if user else f"No saved deleted messages in {ctx.channel.mention}."),
            color=_theme_colour("warning"),
          ),
          allowed_mentions=discord.AllowedMentions.none(),
        )
      embed = _build_snipeall_embed(ctx.channel, history, 1, 10, filter_label)
      view = SnipeAllPagerView(ctx.author.id, ctx.channel, 1, len(history), filter_user_id=filter_user_id, filter_label=filter_label)
      sent = await ctx.reply(embed=embed, view=view, mention_author=True, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=True))
      view.message = sent

    @commands.Cog.listener("on_message")
    async def numbered_snipe_listener(self, message):
      # Also supports compact forms such as $snipe2, $snipe10, etc.
      # The spaced form ($snipe 2) is handled by the hybrid command above.
      if message.author.bot or message.guild is None:
        return
      prefix = await bot.get_prefix(message)
      if isinstance(prefix, str):
        prefixes = [prefix]
      else:
        prefixes = list(prefix)

      for active_prefix in prefixes:
        match = re.fullmatch(re.escape(active_prefix) + r"snipe([0-9]+)", message.content.strip(), re.I)
        if match:
          try:
            index = int(match.group(1))
          except ValueError:
            return
          if index < 2:
            return
          ctx = await bot.get_context(message)
          await send_snipe(ctx, index)
          return

    @commands.hybrid_command(name="cs", description='Clear saved deleted-message history for this server.')
    async def cs(self, ctx):
      """Clear all saved deleted-message history in this server."""
      if ctx.guild is None:
        raise commands.NoPrivateMessage()
      if not (ctx.author.guild_permissions.manage_messages or ctx.author.id == ctx.guild.owner_id):
        raise commands.MissingPermissions(["manage_messages"])

      channel_ids = [
        channel_id for channel_id in list(_snipe_cache)
        if (channel := ctx.guild.get_channel(channel_id)) is not None
      ]
      cleared_by_channel = {
        channel_id: len(_snipe_cache.get(channel_id, []))
        for channel_id in channel_ids
      }
      cleared = sum(cleared_by_channel.values())
      affected_channels = sum(1 for count in cleared_by_channel.values() if count)
      for channel_id in channel_ids:
        _snipe_cache.pop(channel_id, None)

      clear_embed = discord.Embed(
        title="🧹 Snipe History Cleared Successfully!",
        description=(
          "All saved deleted-message records have been removed.\n\n"
          "**Cleanup Summary**\n"
          f"🗑️ **Deleted messages removed:** `{cleared}`\n\n"
          f"📁 **Channels with saved history:** `{affected_channels}`\n\n"
          "💾 **Remaining saved messages:** `0`\n"
          "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
          "**What happened?**\n"
          "All saved deleted-message records have been cleared. "
          "New deleted messages can be recorded from now on.\n\n"
          "**Note**\n"
          "Snipe history is temporary and is also cleared when the bot restarts."
        ),
        color=_theme_colour("success"),
      )
      clear_embed.set_footer(text="Nebula Manager • Snipe Management")
      await ctx.reply(embed=clear_embed)

    @commands.Cog.listener("on_message_edit")
    async def remember_edited_message(self, before, after):
      if not before.guild or before.author.bot or before.content == after.content:
        return
      database.db.execute(
        "INSERT INTO edited_message_cache(channel_id,message_id,author_id,before_content,edited_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(channel_id,message_id) DO UPDATE SET before_content=excluded.before_content,edited_at=excluded.edited_at",
        (before.channel.id,before.id,before.author.id,before.content[:3500],time.time())
      )
      database.db.commit()

    @commands.hybrid_command(name="editsnipe", description="Show the previous content of the latest edited message.")
    @commands.guild_only()
    async def editsnipe(self, ctx):
      rows = database.db.execute(
        "SELECT message_id,author_id,before_content,edited_at FROM edited_message_cache "
        "WHERE channel_id=? ORDER BY edited_at DESC LIMIT 25",
        (ctx.channel.id,)
      ).fetchall()
      if not rows:
        return await ctx.reply("No edited messages are saved in this channel.")
      embed = _build_editsnipe_embed(ctx.guild.id, ctx.channel.id, rows, 1)
      view = EditSnipePagerView(ctx.author.id, ctx.guild.id, ctx.channel, 1, len(rows))
      sent_msg = await ctx.reply(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent_msg

    @discord.app_commands.describe(duration='How long it lasts, such as 10m, 2h, or 1d.')
    @commands.hybrid_command(description='Create a personal reminder.')
    async def remind(self, ctx, duration: str, *, message: str):
      seconds = parse_interval(duration)
      due = time.time() + seconds
      cur = database.db.execute("INSERT INTO reminders (user_id,channel_id,remind_at,message) VALUES (?,?,?,?)",
               (ctx.author.id, ctx.channel.id, due, message[:1000]))
      database.db.commit()
      sent = await ctx.reply(f"⏰ Reminder **#{cur.lastrowid}** set for <t:{int(due)}:R> (will notify you here and via DM).")
      if sent is not None and getattr(sent, "id", None):
        database.db.execute("UPDATE reminders SET confirm_message_id=? WHERE id=?", (sent.id, cur.lastrowid))
        database.db.commit()

    @commands.hybrid_command(name="reminders", description='List your active reminders.')
    async def reminders_list(self, ctx):
      rows = database.db.execute("SELECT id,remind_at,message FROM reminders WHERE user_id=? ORDER BY remind_at LIMIT 25",
               (ctx.author.id,)).fetchall()
      view = RemindersView(ctx.author.id, rows)
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @discord.app_commands.describe(reminder_id='The ID of the reminder to cancel.')
    @commands.hybrid_command(name="cancelreminder", description='Cancel one of your reminders.')
    async def cancel_reminder(self, ctx, reminder_id: int):
      cur = database.db.execute("DELETE FROM reminders WHERE id=? AND user_id=?", (reminder_id, ctx.author.id))
      database.db.commit()
      await ctx.reply("✅ Reminder cancelled." if cur.rowcount else "I couldn't find that reminder belonging to you.")

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(description='Show recent message history for a member.')
    async def history(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "view_audit_log")
      entries = [entry async for entry in ctx.guild.audit_logs(limit=10, user=member)]
      if not entries:
        return await ctx.reply(f"No recent audit-log actions found for {member.mention}.")
      lines = [f"• `{entry.action.name}` — {str(entry.reason or 'No reason')[:140]}" for entry in entries]
      output = f"**Recent moderation/audit history for {discord.utils.escape_markdown(str(member))}:**\n" + "\n".join(lines)
      if len(output) > 1900:
        output = output[:1900].rsplit("\n", 1)[0] + "\n…"
      await ctx.reply(output, allowed_mentions=discord.AllowedMentions.none())

    @commands.group(name="welcome", invoke_without_command=True, help="Configure the Nebula Shop welcome system.")
    @commands.guild_only()
    async def welcome(self, ctx, channel: Optional[discord.TextChannel] = None, *, message: Optional[str] = None):
      """Backward-compatible shortcut: $welcome #channel [message]."""
      await ensure_mod(ctx, "manage_guild")
      if channel is None:
        return await ctx.reply(
          "**Welcome Channel Control**\n"
          "`$welcome on` — Enable welcome messages.\n"
          "`$welcome off` — Disable welcome messages.\n"
          "`$welcome set #channel` — Set the welcome channel.\n"
          "`$welcome role @role` — Set the automatic join role.\n"
          "`$welcome message <text>` — Change the welcome text.\n"
          "`$welcome banner <1-6>` — Choose welcome branding (Style 1 is the purple cosmic design).\n"
          "`$welcome preview` — Preview the current welcome.\n"
          "`$welcome settings` — Show current settings."
        )
      if message is not None and len(message) > 1000:
        return await ctx.reply("❌ Welcome text must be 1,000 characters or fewer.")
      database.db.execute("INSERT INTO guild_settings(guild_id,welcome_channel_id,welcome_message) VALUES (?,?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET welcome_channel_id=excluded.welcome_channel_id, "
                 "welcome_message=COALESCE(excluded.welcome_message,guild_settings.welcome_message)",
                 (ctx.guild.id, channel.id, message))
      database.db.execute("INSERT INTO welcome_preferences(guild_id,enabled,banner_style) VALUES (?,1,1) "
                 "ON CONFLICT(guild_id) DO UPDATE SET enabled=1", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"✅ Welcome messages enabled in {channel.mention}. The cosmic welcome card is enabled.")

    @welcome.command(name="on", help="Enable automatic welcome messages in the configured welcome channel.")
    @commands.guild_only()
    async def welcome_on(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT welcome_channel_id FROM guild_settings WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      if not row or not row[0]:
        return await ctx.reply("❌ Set a welcome channel first with `$welcome set #channel`.")
      database.db.execute("INSERT INTO welcome_preferences(guild_id,enabled,banner_style) VALUES (?,1,1) "
                 "ON CONFLICT(guild_id) DO UPDATE SET enabled=1", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"✅ Welcome messages are enabled in <#{row[0]}>.")

    @welcome.command(name="off", help="Disable automatic welcome messages without clearing saved settings.")
    @commands.guild_only()
    async def welcome_off(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO welcome_preferences(guild_id,enabled,banner_style) VALUES (?,0,1) "
                 "ON CONFLICT(guild_id) DO UPDATE SET enabled=0", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply("✅ Welcome messages disabled. Your channel and other settings have been saved.")

    @welcome.command(name="set", help="Set the channel where new-member welcome messages are sent.")
    @commands.guild_only()
    async def welcome_set(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO guild_settings(guild_id,welcome_channel_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET welcome_channel_id=excluded.welcome_channel_id",
                 (ctx.guild.id, channel.id))
      database.db.execute("INSERT INTO welcome_preferences(guild_id,enabled,banner_style) VALUES (?,1,1) "
                 "ON CONFLICT(guild_id) DO UPDATE SET enabled=1", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"✅ Welcome channel set to {channel.mention}. Welcome messages are enabled.")

    @welcome.command(name="role", help="Set the role automatically assigned to new members.")
    @commands.guild_only()
    async def welcome_role(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      me = ctx.guild.me
      if role.is_default() or role.managed or me is None or role >= me.top_role:
        return await ctx.reply("❌ I can't assign that role. Check the bot's role hierarchy and permissions.")
      database.db.execute("INSERT INTO ticket_config(guild_id,autorole_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET autorole_id=excluded.autorole_id",
                 (ctx.guild.id, role.id))
      database.db.commit()
      await ctx.reply(f"✅ New members will automatically receive {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @welcome.command(name="message", help="Change the personalized text shown in the welcome message. Supports {member} and {server}.")
    @commands.guild_only()
    async def welcome_message(self, ctx, *, message: str):
      await ensure_mod(ctx, "manage_guild")
      if len(message) > 1000:
        return await ctx.reply("❌ Welcome text must be 1,000 characters or fewer.")
      database.db.execute("INSERT INTO guild_settings(guild_id,welcome_message) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET welcome_message=excluded.welcome_message",
                 (ctx.guild.id, message))
      database.db.commit()
      await ctx.reply("✅ Welcome text updated. Placeholders: `{member}` and `{server}`.")

    @welcome.command(name="banner", help="Choose the welcome-card branding style from 1 to 6.")
    @commands.guild_only()
    async def welcome_banner(self, ctx, style: int):
      await ensure_mod(ctx, "manage_guild")
      if style < 1 or style > 6:
        return await ctx.reply("❌ Choose a branding style from 1 to 6.")
      database.db.execute("INSERT INTO welcome_preferences(guild_id,enabled,banner_style) VALUES (?,1,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET banner_style=excluded.banner_style",
                 (ctx.guild.id, style))
      database.db.commit()
      labels = {1:"Cosmic Marketplace",2:"Royal Nebula",3:"Neon Energy",4:"Saturn Orbit",5:"Minimal Aura",6:"Lunar Eclipse"}
      await ctx.reply(f"✅ Welcome branding set to **{labels[style]} (Style {style})**.")

    @welcome.command(name="preview", help="Preview the current welcome embed and personalized welcome image without changing settings.")
    @commands.guild_only()
    async def welcome_preview(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT welcome_message FROM guild_settings WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      configured_text = row[0] if row and row[0] else "👋 Welcome {member} to {server}! 🚀"
      text_value = configured_text.replace("{member}", ctx.author.mention).replace("{server}", ctx.guild.name)
      member_number = ctx.guild.member_count or len(ctx.guild.members)
      joined = ctx.author.joined_at or datetime.now(timezone.utc)
      embed = discord.Embed(
        title="🌌 NEBULA SHOP — DIGITAL MARKETPLACE",
        description=("👋 **Welcome to NEBULA SHOP!**\n"
          "You've entered a trusted marketplace built for smooth, secure & professional transactions.\n\n"
          "✨ **SERVICES**\n🎮 Blox Fruits & Gamepasses\n💎 Discord Nitro & Server Boosts\n"
          "📺 Digital Subscriptions\n🎁 Roblox & Digital Items\n\n"
          "🎟️ **SUPPORT**\nNeed help? Create a ticket. Our team is ready to assist with purchases, sales, middleman services & general support.\n\n"
          "🛡️ SAFE • TRUSTED • FAST • PREMIUM"),
        color=_theme_colour("accent_vibrant"))
      embed.add_field(name="📅 Joined", value=discord.utils.format_dt(joined, style="F"), inline=True)
      embed.add_field(name="👥 Total Members", value=f"**{member_number}**", inline=True)
      embed.add_field(name="🏷️ Member Number", value=f"**#{member_number}**", inline=True)
      embed.set_footer(text="NEBULA SHOP • Welcome Preview")
      try:
        avatar_bytes = await ctx.author.display_avatar.replace(size=256, static_format="png").read()
        pref = database.db.execute("SELECT banner_style FROM welcome_preferences WHERE guild_id=?", (ctx.guild.id,)).fetchone()
        style = pref[0] if pref else 1
        card_buffer = await asyncio.to_thread(_make_nebula_welcome_card, ctx.author, avatar_bytes, style)
        embed.set_image(url="attachment://nebula_welcome_preview.png")
        await ctx.reply(content=text_value, embed=embed,
          file=discord.File(card_buffer, filename="nebula_welcome_preview.png"), mention_author=False)
      except Exception as exc:
        print(f"Welcome preview failed for guild {ctx.guild.id}: {type(exc).__name__}: {exc}")
        await ctx.reply(content=text_value, embed=embed, mention_author=False)

    @welcome.command(name="settings", help="Show the current welcome status, channel, automatic role, branding and message.")
    @commands.guild_only()
    async def welcome_settings(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      row = database.db.execute("SELECT welcome_channel_id,welcome_message FROM guild_settings WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      channel_id, message = row if row else (None, None)
      pref = database.db.execute("SELECT enabled,banner_style FROM welcome_preferences WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      enabled, style = pref if pref else (1 if channel_id else 0, 1)
      role_row = database.db.execute("SELECT autorole_id FROM ticket_config WHERE guild_id=?", (ctx.guild.id,)).fetchone()
      role_id = role_row[0] if role_row and role_row[0] else DEFAULT_WELCOME_ROLE_ID
      role = ctx.guild.get_role(role_id) if role_id else None
      labels = {1:"Cosmic Marketplace",2:"Royal Nebula",3:"Neon Energy",4:"Saturn Orbit",5:"Minimal Aura",6:"Lunar Eclipse"}
      embed = discord.Embed(title="⚙️ Welcome Channel Control", color=_theme_colour("accent_vibrant"))
      embed.add_field(name="Status", value="Enabled" if enabled and channel_id else "Disabled", inline=True)
      embed.add_field(name="Welcome channel", value=f"<#{channel_id}>" if channel_id else "Not set", inline=True)
      embed.add_field(name="Automatic role", value=role.mention if role else f"Not found (`{role_id}`)", inline=True)
      embed.add_field(name="Branding", value=f"{labels.get(style, 'Cosmic Marketplace')} (Style {style})", inline=True)
      embed.add_field(name="Welcome message", value=(message or "Welcome {member} to {server}! 🚀")[:1000], inline=False)
      embed.set_footer(text="Nebula Manager • Welcome Controls")
      await ctx.reply(embed=embed)

    @commands.command(name="welcomeoff", help="Disable automatic welcome messages (legacy alias).")
    @commands.guild_only()
    async def welcomeoff(self, ctx):
      await self.welcome_off(ctx)

    @commands.command(name="welcometext", help="Change the text shown above the welcome card (legacy alias).")
    @commands.guild_only()
    async def welcometext(self, ctx, *, message: str):
      await self.welcome_message(ctx, message=message)

    @commands.command(name="welcomeconfig", help="Show the current welcome configuration (legacy alias).")
    @commands.guild_only()
    async def welcomeconfig(self, ctx):
      await self.welcome_settings(ctx)

    @commands.group(name="autoresponder", aliases=["ar"], invoke_without_command=True, help="Manage automatic text replies.")
    @commands.guild_only()
    async def autoresponder(self, ctx):
      await ctx.reply(
        "**Autoresponder commands**\n"
        "`$autoresponder add <trigger> | <reply>`\n"
        "`$autoresponder addexact <trigger> | <reply>`\n"
        "`$autoresponder remove <trigger>`\n"
        "`$autoresponder list`\n"
        "`$autoresponder clear`"
      )

    @autoresponder.command(name="add")
    @commands.guild_only()
    async def autoresponder_add(self, ctx, *, content: str):
      await ensure_mod(ctx, "manage_guild")
      if "|" not in content:
        return await ctx.reply("Usage: `$autoresponder add hello | Hello there!`")
      trigger, reply = (part.strip() for part in content.split("|", 1))
      if not trigger or not reply:
        return await ctx.reply("Both trigger and reply are required.")
      if len(trigger) > 150 or len(reply) > 1800:
        return await ctx.reply("Trigger must be 150 characters or less and reply 1800 characters or less.")
      database.db.execute("INSERT INTO autoresponders(guild_id,trigger,reply,match_mode) VALUES (?,?,?,'contains') "
                 "ON CONFLICT(guild_id,trigger) DO UPDATE SET reply=excluded.reply,match_mode='contains'",
                 (ctx.guild.id, trigger.casefold(), reply))
      database.db.commit()
      await ctx.reply(f"✅ Autoresponder saved. Trigger: `{trigger}` (contains match).")

    @autoresponder.command(name="addexact")
    @commands.guild_only()
    async def autoresponder_add_exact(self, ctx, *, content: str):
      await ensure_mod(ctx, "manage_guild")
      if "|" not in content:
        return await ctx.reply("Usage: `$autoresponder addexact hello | Hello there!`")
      trigger, reply = (part.strip() for part in content.split("|", 1))
      if not trigger or not reply:
        return await ctx.reply("Both trigger and reply are required.")
      if len(trigger) > 150 or len(reply) > 1800:
        return await ctx.reply("Trigger must be 150 characters or less and reply 1800 characters or less.")
      database.db.execute("INSERT INTO autoresponders(guild_id,trigger,reply,match_mode) VALUES (?,?,?,'exact') "
                 "ON CONFLICT(guild_id,trigger) DO UPDATE SET reply=excluded.reply,match_mode='exact'",
                 (ctx.guild.id, trigger.casefold(), reply))
      database.db.commit()
      await ctx.reply(f"✅ Exact autoresponder saved for `{trigger}`.")

    @autoresponder.command(name="remove", aliases=["delete"])
    @commands.guild_only()
    async def autoresponder_remove(self, ctx, *, trigger: str):
      await ensure_mod(ctx, "manage_guild")
      cur = database.db.execute("DELETE FROM autoresponders WHERE guild_id=? AND trigger=?", (ctx.guild.id, trigger.strip().casefold()))
      database.db.commit()
      await ctx.reply("✅ Autoresponder removed." if cur.rowcount else "No autoresponder found for that trigger.")

    @autoresponder.command(name="list")
    @commands.guild_only()
    async def autoresponder_list(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      rows = database.db.execute("SELECT trigger,reply,match_mode FROM autoresponders WHERE guild_id=? ORDER BY trigger", (ctx.guild.id,)).fetchall()
      if not rows:
        return await ctx.reply("No autoresponders are configured.")
      lines = [f"• `{trigger[:80]}` ({mode}) → {reply[:100]}" for trigger, reply, mode in rows[:25]]
      output = "**Configured autoresponders**\n" + "\n".join(lines)
      if len(output) > 1900:
        output = output[:1900].rsplit("\n", 1)[0] + "\n…"
      await ctx.reply(output, allowed_mentions=discord.AllowedMentions.none())

    @autoresponder.command(name="clear")
    @commands.guild_only()
    async def autoresponder_clear(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      cur = database.db.execute("DELETE FROM autoresponders WHERE guild_id=?", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"🧹 Removed `{cur.rowcount}` autoresponder(s).")

    @commands.group(name="autoreact", invoke_without_command=True, help="Automatically react when a configured user is mentioned or a word appears; ignore replies directly to that user.")
    @commands.guild_only()
    async def autoreact(self, ctx):
      await ctx.reply(
        "**Auto Reactor commands**\n"
        "`$autoreact add <trigger> <emoji(s)>`\n"
        "`$autoreact remove <trigger>`\n"
        "`$autoreact list`\n"
        "`$autoreact clear`\n\n"
        "A user trigger reacts when someone mentions that user, but skips messages that are replies to that user. Word/phrase triggers react when the text appears in a message.\n"
        "Examples: `$autoreact add @Member ❤️ 🔥` or `$autoreact add hello 👋`"
      )

    @autoreact.command(name="add")
    @commands.guild_only()
    async def autoreact_add(self, ctx, *, content: str):
      await ensure_mod(ctx, "manage_guild")
      parts = content.strip().split()
      emoji_start = len(parts)
      while emoji_start > 0 and _autoreact_emoji_token(parts[emoji_start - 1]):
        emoji_start -= 1
      if emoji_start == 0 or emoji_start == len(parts):
        return await ctx.reply("Usage: `$autoreact add <trigger> <emoji(s)>`\nExample: `$autoreact add hello 👋` or `$autoreact add @Member ❤️ 🔥`")

      trigger = " ".join(parts[:emoji_start]).strip()
      emojis = parts[emoji_start:]
      mention_match = re.fullmatch(r"<@!?(\d{15,22})>", trigger)
      id_match = re.fullmatch(r"\d{15,22}", trigger)
      if mention_match or id_match:
        match_mode = "user"
        trigger = mention_match.group(1) if mention_match else id_match.group(0)
        if not ctx.guild.get_member(int(trigger)):
          return await ctx.reply("❌ I couldn't find that member in this server.")
      else:
        match_mode = "word"
        trigger = trigger.casefold()
      if len(trigger) > 150:
        return await ctx.reply("Trigger must be 150 characters or less.")

      emoji_data = json.dumps(emojis, ensure_ascii=False)
      try:
        database.db.execute(
          "INSERT INTO autoreactors(guild_id,trigger,match_mode,emoji) VALUES (?,?,?,?) "
          "ON CONFLICT(guild_id,trigger,match_mode) DO UPDATE SET emoji=excluded.emoji",
          (ctx.guild.id, trigger, match_mode, emoji_data)
        )
        database.db.commit()
      except sqlite3.Error:
        return await ctx.reply("❌ I couldn't save that auto-reaction. Please try again.")
      label = f"<@{trigger}>" if match_mode == "user" else f"`{trigger}`"
      await ctx.reply(
        f"✅ Auto-reaction saved for {label}: {' '.join(emojis)}\nThis reacts when someone mentions that user in a message." if match_mode == "user"
        else f"✅ Auto-reaction saved for {label}: {' '.join(emojis)}\nThis reacts when the trigger appears in a message.",
        allowed_mentions=discord.AllowedMentions.none()
      )

    @autoreact.command(name="remove", aliases=["delete"])
    @commands.guild_only()
    async def autoreact_remove(self, ctx, *, trigger: str):
      await ensure_mod(ctx, "manage_guild")
      trigger = trigger.strip()
      mention_match = re.fullmatch(r"<@!?(\d{15,22})>", trigger)
      id_match = re.fullmatch(r"\d{15,22}", trigger)
      match_mode = "user" if mention_match or id_match else "word"
      if mention_match:
        trigger = mention_match.group(1)
      elif id_match:
        trigger = id_match.group(0)
      else:
        trigger = trigger.casefold()
      cur = database.db.execute("DELETE FROM autoreactors WHERE guild_id=? AND trigger=? AND match_mode=?",
                       (ctx.guild.id, trigger, match_mode))
      database.db.commit()
      await ctx.reply("✅ Auto-reaction removed." if cur.rowcount else "No matching auto-reaction was found.")

    @autoreact.command(name="list")
    @commands.guild_only()
    async def autoreact_list(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      rows = database.db.execute("SELECT trigger,match_mode,emoji FROM autoreactors WHERE guild_id=? ORDER BY match_mode,trigger",
                        (ctx.guild.id,)).fetchall()
      if not rows:
        return await ctx.reply("No auto-reactions are configured.")
      lines = []
      for trigger, match_mode, emoji_data in rows[:40]:
        label = f"<@{trigger}>" if match_mode == "user" else f"`{trigger}`"
        try:
          emojis = json.loads(emoji_data)
          if not isinstance(emojis, list):
            emojis = [str(emoji_data)]
        except (json.JSONDecodeError, TypeError):
          emojis = [str(emoji_data)]
        lines.append(f"• {label} → {' '.join(emojis)}")
      output = "**Configured auto-reactions**\n" + "\n".join(lines)
      if len(output) > 1900:
        output = output[:1900].rsplit("\n", 1)[0] + "\n…"
      await ctx.reply(output, allowed_mentions=discord.AllowedMentions.none())

    @autoreact.command(name="clear")
    @commands.guild_only()
    async def autoreact_clear(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      cur = database.db.execute("DELETE FROM autoreactors WHERE guild_id=?", (ctx.guild.id,))
      database.db.commit()
      await ctx.reply(f"🧹 Removed `{cur.rowcount}` auto-reaction(s).")

    @commands.command(name="autorole", help="Set or disable the automatic role for new members.")
    @commands.guild_only()
    async def autorole(self, ctx, role: Optional[discord.Role] = None):
      await ensure_mod(ctx,"manage_guild")
      if role is None:
        database.db.execute("INSERT INTO ticket_config(guild_id,autorole_id) VALUES (?,NULL) "
                   "ON CONFLICT(guild_id) DO UPDATE SET autorole_id=NULL",(ctx.guild.id,))
        database.db.commit()
        return await ctx.reply("✅ Autorole disabled.")
      if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
        return await ctx.reply("I cannot assign that role. Check the bot's role hierarchy.")
      database.db.execute("INSERT INTO ticket_config(guild_id,autorole_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET autorole_id=excluded.autorole_id",
                 (ctx.guild.id,role.id))
      database.db.commit()
      await ctx.reply(f"✅ New members will receive {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener("on_member_join")
    async def apply_autorole(self, member):
      if member.bot:
        return
      row = database.db.execute("SELECT autorole_id FROM ticket_config WHERE guild_id=?",(member.guild.id,)).fetchone()
      # No per-server autorole setting means use the requested default role.
      # An existing row with NULL means an administrator explicitly disabled it.
      role_id = row[0] if row else DEFAULT_WELCOME_ROLE_ID
      role = member.guild.get_role(role_id) if role_id else None
      me = member.guild.me
      if role and me and role < me.top_role:
        try:
          await member.add_roles(role,reason="Configured Nebula Manager automatic join role")
        except discord.HTTPException:
          pass

    @commands.Cog.listener("on_member_join")
    async def send_welcome_message(self, member):
      if member.bot:
        return
      row = database.db.execute("SELECT welcome_channel_id,welcome_message FROM guild_settings WHERE guild_id=?",
                       (member.guild.id,)).fetchone()
      if not row or not row[0]:
        return
      preference = database.db.execute("SELECT enabled FROM welcome_preferences WHERE guild_id=?", (member.guild.id,)).fetchone()
      if preference and not preference[0]:
        return
      channel = member.guild.get_channel(row[0])
      if channel is None:
        return

      configured_text = (row[1] or "Welcome {member} to {server}! 🚀")
      text_value = configured_text.replace("{member}", member.mention).replace("{server}", member.guild.name)
      total_members = member.guild.member_count or len(member.guild.members)
      joined = member.joined_at or datetime.now(timezone.utc)
      joined_display = joined.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y • %I:%M %p")

      embed = discord.Embed(
        title="🌌 NEBULA SHOP — DIGITAL MARKETPLACE",
        description=(
          "👋 **Welcome to NEBULA SHOP!**\n"
          "You've entered a trusted marketplace built for smooth, secure & professional transactions.\n\n"
          "✨ **SERVICES**\n"
          "🎮 Blox Fruits & Gamepasses\n"
          "💎 Discord Nitro & Server Boosts\n"
          "📺 Digital Subscriptions\n"
          "🎁 Roblox & Digital Items\n\n"
          "🎟️ **SUPPORT**\n"
          "Need help? Create a ticket. Our team is ready to assist with purchases, sales, middleman services & general support.\n\n"
          "🛡️ SAFE • TRUSTED • FAST • PREMIUM"
        ),
        color=_theme_colour("accent_vibrant")
      )
      embed.add_field(name="📅 Joined", value=joined_display, inline=True)
      embed.add_field(name="👥 Total Members", value=f"**{total_members}**", inline=True)
      embed.add_field(name="🏷️ Member Number", value=f"**#{total_members}**", inline=True)
      embed.set_footer(text="NEBULA SHOP • Welcome")

      try:
        avatar_bytes = await member.display_avatar.replace(size=256, static_format="png").read()
        pref = database.db.execute("SELECT banner_style FROM welcome_preferences WHERE guild_id=?", (member.guild.id,)).fetchone()
        style = pref[0] if pref else 1
        card_buffer = await asyncio.to_thread(_make_nebula_welcome_card, member, avatar_bytes, style)
        card_file = discord.File(card_buffer, filename="nebula_welcome.png")
        embed.set_image(url="attachment://nebula_welcome.png")
        await channel.send(
          content=text_value,
          embed=embed,
          file=card_file,
          allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
      except Exception as exc:
        print(f"Branded welcome card failed for guild {member.guild.id}: {type(exc).__name__}: {exc}")
        try:
          await channel.send(
            content=text_value,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
          )
        except discord.HTTPException:
          pass

    @discord.app_commands.describe(channel='The text channel to configure.', message_id='The ID of the message to attach a reaction role to.', emoji='The custom emoji to add, or leave empty when replying to a message.', role='The role to add, remove, or configure.')
    @commands.hybrid_command(name="rr", description='Create a reaction-role mapping for a message.')
    async def reaction_role_setup(self, ctx, channel: discord.TextChannel, message_id: int, emoji: str, role: discord.Role):
      await ensure_mod(ctx, "manage_roles")
      if role.is_default() or role.managed or role >= ctx.guild.me.top_role:
        raise commands.BadArgument("That role cannot be assigned by me.")
      try:
        message = await channel.fetch_message(message_id)
        await message.add_reaction(emoji)
      except (discord.NotFound, discord.HTTPException, discord.InvalidArgument):
        raise commands.BadArgument("I couldn't find that message or add that reaction.")
      database.db.execute("INSERT OR REPLACE INTO reaction_roles VALUES (?,?,?,?,?)",
            (ctx.guild.id, channel.id, message_id, emoji, role.id))
      database.db.commit()
      await ctx.reply(f"✅ Reaction role configured: {emoji} → {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.command(
      name="rc",
      help="Check who reacted to a message. Use $rc, $rc @member, $rc <message link/ID>, or $rc @member <message link/ID>."
    )
    @commands.guild_only()
    async def reaction_check(self, ctx, *, arguments: str = ""):
      """Report members who reacted to a message, or check one member's reaction status."""
      raw_args = (arguments or "").strip()
      member = None
      message_ref = None

      # A leading member mention or numeric member ID switches to single-member mode.
      first, _, remainder = raw_args.partition(" ")
      mention_match = re.fullmatch(r"<@!?(\d+)>", first)
      id_match = re.fullmatch(r"\d{15,22}", first) if not mention_match else None
      if mention_match or (id_match and (remainder.strip() or ctx.guild.get_member(int(first)) is not None)):
        member_id = int(mention_match.group(1) if mention_match else first)
        member = ctx.guild.get_member(member_id)
        if member is None:
          try:
            member = await ctx.guild.fetch_member(member_id)
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return await ctx.reply("I couldn't find that member in this server.", mention_author=False)
        message_ref = remainder.strip() or None
      elif raw_args:
        message_ref = raw_args

      if not message_ref:
        message_ref = str(RC_DEFAULT_MESSAGE_ID)

      message = await find_reaction_check_message(ctx, message_ref)
      if message is None:
        return await ctx.reply(
          "I couldn't find that message. Make sure I can view its channel and read message history.",
          mention_author=False,
        )

      # Fetch the current server member list from Discord. Do not fall back to
      # cache because it may contain stale members who have already left.
      try:
        guild_members = [m async for m in ctx.guild.fetch_members(limit=None)]
      except (discord.Forbidden, discord.HTTPException):
        return await ctx.reply(
          "I couldn't verify the current server members. Enable the Server Members Intent "
          "for the bot and make sure it can fetch the member list, then try `$rc` again.",
          mention_author=False,
        )
      member_by_id = {m.id: m for m in guild_members}

      reacted_ids = set()
      for reaction in message.reactions:
        try:
          async for reactor in reaction.users(limit=None):
            if reactor.id in member_by_id:
              reacted_ids.add(reactor.id)
        except (discord.Forbidden, discord.HTTPException):
          continue

      if member is not None:
        did_react = member.id in reacted_ids
        status = "✅ **Reacted**" if did_react else "❌ **Did not react**"
        embed = discord.Embed(
          title="🔎 Member Reaction Check",
          description=f"**Member:** {member.mention}\n**Status:** {status}\n"
                      f"**Message:** [Jump to message]({message.jump_url})",
          colour=_theme_colour("success") if did_react else _theme_colour("danger"),
        )
        embed.set_footer(text="Nebula Manager • Reaction Check")
        return await ctx.reply(embed=embed, mention_author=False)

      reacted_members = sorted(
        (member_by_id[user_id] for user_id in reacted_ids if user_id in member_by_id),
        key=lambda m: m.display_name.casefold(),
      )
      not_reacted_members = sorted(
        (m for m in guild_members if m.id not in reacted_ids),
        key=lambda m: m.display_name.casefold(),
      )
      view = ReactionCheckView(
        ctx.author.id,
        reacted_members,
        not_reacted_members,
        f"[Open message]({message.jump_url})",
      )
      await ctx.reply(
        content=view.make_content(),
        embed=view.make_embed(),
        view=view,
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
      )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
      if payload.guild_id is None or (bot.user and payload.user_id == bot.user.id):
        return

      guild = bot.get_guild(payload.guild_id)
      if (
        payload.message_id == RC_DEFAULT_MESSAGE_ID
        and payload.emoji.name == "❌"
        and guild is not None
      ):
        member = guild.get_member(payload.user_id)
        if member and not member.bot:
          await _notify_rc_staff_and_channel(guild, member, "added")

      emoji = str(payload.emoji)
      row = database.db.execute(
        "SELECT role_id FROM reaction_roles WHERE guild_id=? AND message_id=? AND emoji=?",
        (payload.guild_id, payload.message_id, emoji)
      ).fetchone()
      member = guild.get_member(payload.user_id) if guild else None
      role = guild.get_role(row[0]) if guild and row else None
      if member and role and role < guild.me.top_role:
        try:
          await member.add_roles(role, reason="Reaction role")
        except discord.HTTPException:
          pass

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
      if payload.guild_id is None or (bot.user and payload.user_id == bot.user.id):
        return

      guild = bot.get_guild(payload.guild_id)
      if (
        payload.message_id == RC_DEFAULT_MESSAGE_ID
        and payload.emoji.name == "❌"
        and guild is not None
      ):
        member = guild.get_member(payload.user_id)
        if member and not member.bot:
          await _notify_rc_staff_and_channel(guild, member, "removed")

      emoji = str(payload.emoji)
      row = database.db.execute(
        "SELECT role_id FROM reaction_roles WHERE guild_id=? AND message_id=? AND emoji=?",
        (payload.guild_id, payload.message_id, emoji)
      ).fetchone()
      member = guild.get_member(payload.user_id) if guild else None
      role = guild.get_role(row[0]) if guild and row else None
      if member and role:
        try:
          await member.remove_roles(role, reason="Reaction role removed")
        except discord.HTTPException:
          pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ModerationCog(bot))
