"""Shop orders, transfers, customer follow-ups, restocks, blacklists, and payments."""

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
from bot import (
    PREFIX, _is_ticket_staff_member, bot, ensure_mod, is_manager,
)
from cogs.tickets import TicketControlView, resolve_ticket_category

ORDER_SUBMISSION_CHANNEL_ID = 1560176921885806602

ORDER_STAFF_ROLE_ID = 1523349331271356454

ORDER_PANEL_TIMEOUT = 600

async def _resolve_feedback_alert_channel(guild: discord.Guild):
  """Find the best configured staff log channel for low-rating feedback alerts."""
  candidate_ids: list[int] = []
  for kind in ("staff", "tickets", "errors"):
    row = database.db.execute(
      "SELECT channel_id FROM bot_log_channels WHERE guild_id=? AND kind=?",
      (guild.id, kind),
    ).fetchone()
    if row and row[0]:
      candidate_ids.append(int(row[0]))
  for sql in (
    "SELECT log_channel_id FROM ticket_config WHERE guild_id=?",
    "SELECT modlog_channel_id FROM guild_settings WHERE guild_id=?",
    "SELECT moderation_channel_id FROM action_log_channels WHERE guild_id=?",
  ):
    row = database.db.execute(sql, (guild.id,)).fetchone()
    if row and row[0]:
      candidate_ids.append(int(row[0]))

  for cid in dict.fromkeys(candidate_ids):
    ch = guild.get_channel(cid)
    if ch is None:
      try:
        ch = await guild.fetch_channel(cid)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        ch = None
    if isinstance(ch, (discord.TextChannel, discord.Thread)):
      return ch
  return None


async def send_low_feedback_alert(
  guild: discord.Guild,
  *,
  kind: str,
  ref_id: int,
  customer_id: int,
  staff_id: Optional[int],
  score: int,
  comment: str,
) -> bool:
  """Alert staff when a customer submits low-rated (<=2/5) order or ticket feedback."""
  if guild is None or int(score) > 2:
    return False
  channel = await _resolve_feedback_alert_channel(guild)
  if channel is None:
    print(f"[FEEDBACK ALERT] No staff/log channel configured for guild {guild.id} ({kind} #{ref_id}, {score}/5).")
    return False

  clean_comment = (comment or "").strip()[:800]
  ai_summary = clean_comment[:160] if clean_comment else "Customer left a low rating with no written comment."
  if clean_comment:
    try:
      from cogs.ai_assistant import _generate_ai_writer_text
      generated = await _generate_ai_writer_text(
        guild,
        f"Kind: {kind} #{ref_id} | Rating: {score}/5 | Comment: {clean_comment}",
        "Write ONE short, neutral sentence (under 140 chars) summarizing what went wrong in this unhappy shop feedback for staff. Never invent facts.",
        max_tokens=80,
      )
      if generated and generated.strip():
        ai_summary = generated.strip()[:220]
    except Exception as exc:
      print(f"[FEEDBACK ALERT AI FALLBACK] {type(exc).__name__}: {exc}")

  label = "Order" if kind == "order" else "Ticket"
  ref_text = f"`#ORD-{int(ref_id):04d}`" if kind == "order" else f"<#{int(ref_id)}> (`{ref_id}`)"
  embed = discord.Embed(
    title=f"⚠️ Unhappy {label} Feedback Alert ({int(score)}/5)",
    description=f"**AI Summary:** {ai_summary}",
    colour=_theme_colour("danger"),
    timestamp=discord.utils.utcnow(),
  )
  embed.add_field(name=label, value=ref_text, inline=True)
  embed.add_field(name="Customer", value=f"<@{customer_id}> (`{customer_id}`)", inline=True)
  embed.add_field(name="Assigned Staff", value=f"<@{staff_id}>" if staff_id else "Unassigned", inline=True)
  embed.add_field(name="Customer Comment", value=clean_comment or "*No comment provided*", inline=False)
  embed.set_footer(text="Nebula Manager • Low-Rating Feedback Monitor")
  try:
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    return True
  except discord.HTTPException as exc:
    print(f"[FEEDBACK ALERT] Delivery failed for guild {guild.id}: {type(exc).__name__}: {exc}")
    return False


async def notify_order_customer(guild, customer_id, order_id, title, description, colour=None):
  """Send a consistent DM when an order's staff ownership/status changes."""
  customer = guild.get_member(customer_id) if guild else None
  if customer is None and guild:
    try:
      customer = await guild.fetch_member(customer_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      customer = None
  if customer is None:
    return False
  embed = discord.Embed(
    title=title,
    description=description,
    colour=colour or _theme_colour("accent_primary"),
    timestamp=discord.utils.utcnow()
  )
  embed.set_footer(text=f"Nebula Shop • Order #{order_id} • Customer update")
  try:
    await customer.send(embed=embed)
    return True
  except (discord.Forbidden, discord.HTTPException):
    return False

def make_shop_order_embed(customer_id, item, budget, order_id, claimed_by=None, status="Pending"):
  """Build the consistent six-field order card without changing order data."""
  colours = {
    "Pending": _theme_colour("accent_primary"),
    "Claimed": _theme_colour("warning"),
    "Completed": _theme_colour("success"),
    "Cancelled": _theme_colour("danger"),
  }
  claimed_mention_or_unclaimed = f"<@{claimed_by}>" if claimed_by else "Unclaimed"
  status_labels = {
    "Pending": "🟣 Pending",
    "Claimed": "🟠 Claimed",
    "Completed": "🟢 Completed",
    "Cancelled": "🔴 Cancelled",
  }
  embed = discord.Embed(
    title="🛒 Order Request",
    description="A new order has been received.",
    colour=colours.get(status, _theme_colour("accent_primary")),
    timestamp=discord.utils.utcnow(),
  )
  embed.add_field(name="👤 Customer", value=f"<@{customer_id}>", inline=True)
  embed.add_field(name="📦 Item", value=(str(item or "Not provided")[:250]), inline=True)
  embed.add_field(name="💰 Budget", value=(str(budget or "Not provided")[:250]), inline=True)
  embed.add_field(name="🆔 Order ID", value=f"`#ORD-{int(order_id):04d}`", inline=True)
  embed.add_field(name="🙋 Claimed By", value=claimed_mention_or_unclaimed, inline=True)
  embed.add_field(name="⚠️ Status", value=status_labels.get(status, str(status)), inline=True)
  embed.set_footer(text=f"Nebula Shop • Order #{order_id}")
  return embed

NEBULA_ORDER_ACCENT_INT = int(NEBULA_THEME["accent_primary"].lstrip("#"), 16)

_ORDER_STATUS_ACCENTS = {
  "Pending": NEBULA_ORDER_ACCENT_INT,
  "Claimed": int(NEBULA_THEME["warning"].lstrip("#"), 16),
  "Delivered": int(NEBULA_THEME["success"].lstrip("#"), 16),
  "Completed": int(NEBULA_THEME["success"].lstrip("#"), 16),
  "Cancelled": int(NEBULA_THEME["danger"].lstrip("#"), 16),
}

_ORDER_STATUS_LABELS = {
  "Pending": "🟣 Pending",
  "Claimed": "🟠 Claimed",
  "Delivered": "🚚 Delivered",
  "Completed": "🟢 Completed",
  "Cancelled": "🔴 Cancelled",
}


class OrderStaffActionView(discord.ui.LayoutView):
  """Components V2 Order Request card with ownership-aware persistent staff controls."""

  def __init__(
    self,
    claimed_by=None,
    status="Pending",
    *,
    customer_id=None,
    item=None,
    budget=None,
    order_id=None,
    ping_role_id=None,
    include_actions: bool = True,
  ):
    super().__init__(timeout=None)
    self.claimed_by = claimed_by
    self.status = status
    self.order_id = order_id

    if ping_role_id:
      self.add_item(discord.ui.TextDisplay(f"<@&{int(ping_role_id)}>"))

    has_card_data = any(val is not None for val in (customer_id, item, budget, order_id))
    accent_int = _ORDER_STATUS_ACCENTS.get(status, NEBULA_ORDER_ACCENT_INT)
    children: list[discord.ui.Item] = []

    if has_card_data:
      order_id_text = f"`#ORD-{int(order_id):04d}`" if order_id is not None else "`#ORD-Pending`"
      claimed_text = f"<@{claimed_by}>" if claimed_by else "Unclaimed"
      customer_text = f"<@{customer_id}>" if customer_id is not None else "Unknown"
      item_text = str(item or "Not provided")[:350]
      budget_text = str(budget or "Not provided")[:250]
      status_text = _ORDER_STATUS_LABELS.get(status, str(status))
      footer_label = f"Nebula Shop • Order #{int(order_id)}" if order_id is not None else "Nebula Shop • Order Request"
      body = (
        f"👤 **Customer:** {customer_text}\n"
        f"📦 **Item:** {item_text}\n"
        f"💰 **Budget:** {budget_text}\n"
        f"🆔 **Order ID:** {order_id_text}\n"
        f"🙋 **Claimed By:** {claimed_text}\n"
        f"⚠️ **Status:** {status_text}"
      )
      children.append(discord.ui.TextDisplay("## 🛒 Order Request\nA new order has been received."))
      children.append(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
      children.append(discord.ui.TextDisplay(body[:3200]))
      children.append(discord.ui.TextDisplay(f"-# {footer_label}"))

    show_buttons = bool(include_actions and status not in {"Completed", "Cancelled"})
    if show_buttons:
      if children:
        children.append(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
      cancel = discord.ui.Button(
        label="Cancel",
        style=discord.ButtonStyle.danger,
        emoji="✖️",
        custom_id="nebula_order_staff_cancel",
      )
      cancel.callback = self.cancel
      if claimed_by:
        complete = discord.ui.Button(
          label="Complete",
          style=discord.ButtonStyle.success,
          emoji="✅",
          custom_id="nebula_order_staff_complete",
        )
        complete.callback = self.complete
        delivered = discord.ui.Button(
          label="Mark Delivered",
          style=discord.ButtonStyle.success,
          emoji="🚚",
          custom_id="nebula_order_staff_delivered",
        )
        delivered.callback = self.mark_delivered
        pending = discord.ui.Button(
          label="Pending",
          style=discord.ButtonStyle.secondary,
          emoji="⏳",
          custom_id="nebula_order_staff_pending",
        )
        pending.callback = self.mark_pending
        unclaim = discord.ui.Button(
          label="Unclaim",
          style=discord.ButtonStyle.secondary,
          emoji="↩️",
          custom_id="nebula_order_staff_unclaim",
        )
        unclaim.callback = self.unclaim
        transfer = discord.ui.Button(
          label="Transfer",
          style=discord.ButtonStyle.primary,
          emoji="🔄",
          custom_id="nebula_order_staff_transfer",
        )
        transfer.callback = self.transfer
        children.append(discord.ui.ActionRow(complete, delivered, pending, unclaim, transfer))
        children.append(discord.ui.ActionRow(cancel))
      else:
        claim = discord.ui.Button(
          label="Claim",
          style=discord.ButtonStyle.primary,
          emoji="🙋",
          custom_id="nebula_order_staff_claim",
        )
        claim.callback = self.claim
        children.append(discord.ui.ActionRow(claim, cancel))

    self.add_item(discord.ui.Container(*children, accent_colour=accent_int))

  async def _order(self, interaction):
    if interaction.guild is None or interaction.message is None:
      await interaction.response.send_message("This order action must be used in the shop server.", ephemeral=True)
      return None
    if not (is_manager(interaction.user) or interaction.user.guild_permissions.manage_channels or
            any(role.id == ORDER_STAFF_ROLE_ID for role in getattr(interaction.user, "roles", ()))):
      await interaction.response.send_message("⛔ You need the order staff role or Manage Channels permission to manage orders.", ephemeral=True)
      return None
    row = database.db.execute(
      "SELECT id,customer_id,item,budget,claimed_by,status,pending_transfer_to FROM shop_orders WHERE guild_id=? AND channel_id=? AND message_id=?",
      (interaction.guild.id, interaction.channel_id, interaction.message.id)
    ).fetchone()
    if not row:
      await interaction.response.send_message("I couldn't find this order in the database.", ephemeral=True)
      return None
    return row

  async def _refresh(self, interaction, claimed_by, status):
    row = database.db.execute(
      "SELECT id,customer_id,item,budget FROM shop_orders WHERE message_id=?",
      (interaction.message.id,)
    ).fetchone()
    if not row:
      return
    order_id, customer_id, item, budget = row
    view = OrderStaffActionView(
      claimed_by=claimed_by,
      status=status,
      customer_id=customer_id,
      item=item,
      budget=budget,
      order_id=order_id,
      include_actions=status not in {"Completed", "Cancelled"},
    )
    await interaction.message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())

  async def claim(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    if claimed_by and claimed_by != interaction.user.id:
      return await interaction.response.send_message(f"⚠️ This order is already claimed by <@{claimed_by}>.", ephemeral=True)
    if claimed_by == interaction.user.id:
      return await interaction.response.send_message("You already own this order.", ephemeral=True)
    changed = database.db.execute(
      "UPDATE shop_orders SET claimed_by=?,status='Claimed' WHERE id=? AND guild_id=? AND claimed_by IS NULL AND status NOT IN ('Completed','Cancelled')",
      (interaction.user.id, order_id, interaction.guild.id)
    ).rowcount
    if not changed:
      return await interaction.response.send_message("Another staff member just claimed this order. Refresh and try again.", ephemeral=True)
    database.db.commit()
    await interaction.response.defer(ephemeral=True)
    claimed_view = OrderStaffActionView(
      claimed_by=interaction.user.id,
      status="Claimed",
      customer_id=customer_id,
      item=item,
      budget=budget,
      order_id=order_id,
    )
    await interaction.message.edit(view=claimed_view, allowed_mentions=discord.AllowedMentions.none())
    customer = interaction.guild.get_member(customer_id)
    if customer is None:
      try: customer = await interaction.guild.fetch_member(customer_id)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException): customer = None
    if customer:
      try:
        e = discord.Embed(title=f"🙋 Your order #{order_id} has been claimed!",
          description="A staff member has taken responsibility for your order and will assist you.",
          colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow())
        e.add_field(name="Requested item / service", value=item[:900], inline=False)
        e.add_field(name="Budget", value=budget[:100], inline=True)
        e.add_field(name="Your staff member", value=interaction.user.mention, inline=True)
        e.set_footer(text="Nebula Shop • Order update")
        await customer.send(embed=e)
      except discord.Forbidden:
        pass
    await interaction.followup.send(f"✅ You claimed order **#{order_id}**.", ephemeral=True)

  async def unclaim(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by != interaction.user.id:
      return await interaction.response.send_message("Only the staff member who claimed this order can unclaim it.", ephemeral=True)
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET claimed_by=NULL,pending_transfer_to=NULL,status='Pending' WHERE id=? AND guild_id=? AND claimed_by=?",
               (order_id, interaction.guild.id, interaction.user.id))
    database.db.commit()
    await interaction.response.defer(ephemeral=True)
    await interaction.message.edit(
      view=OrderStaffActionView(
        None,
        "Pending",
        customer_id=customer_id,
        item=item,
        budget=budget,
        order_id=order_id,
      ),
      allowed_mentions=discord.AllowedMentions.none(),
    )
    await notify_order_customer(
      interaction.guild, customer_id, order_id,
      f"↩️ Staff update for order #{order_id}",
      f"{interaction.user.mention} has released your order. It is now back in the staff queue and another available staff member can claim it. Your order details and place in the queue have been retained."
    )
    await interaction.followup.send(f"↩️ You unclaimed order **#{order_id}**. It is available to other staff.", ephemeral=True)

  async def transfer(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by != interaction.user.id:
      return await interaction.response.send_message("Only the current owner can transfer this order.", ephemeral=True)
    if pending_to:
      return await interaction.response.send_message(f"A transfer request is already waiting for <@{pending_to}>.", ephemeral=True)
    await interaction.response.send_message("Select the staff member you want to transfer this order to:",
      view=OrderTransferSelectView(order_id, interaction.user.id), ephemeral=True)

  async def complete(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by != interaction.user.id:
      return await interaction.response.send_message("Only the staff member who claimed this order can complete it.", ephemeral=True)
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    # Reuse the existing customer follow-up DM flow, recording the actual completing staff member.
    database.db.execute("UPDATE shop_orders SET status='Claimed' WHERE id=? AND guild_id=?", (order_id, interaction.guild.id))
    database.db.commit()
    class _InteractionContext:
      guild = interaction.guild
      author = interaction.user
      async def reply(self, content):
        return await interaction.followup.send(content, ephemeral=True)
    await notify_order_completed(_InteractionContext(), order_id)
    database.db.execute("UPDATE shop_orders SET status='Completed',completed_by=?,pending_transfer_to=NULL WHERE id=? AND guild_id=?",
               (interaction.user.id, order_id, interaction.guild.id))
    database.db.commit()
    try:
      completed_view = OrderStaffActionView(
        interaction.user.id,
        "Completed",
        customer_id=customer_id,
        item=item,
        budget=budget,
        order_id=order_id,
        include_actions=False,
      )
      await interaction.message.edit(view=completed_view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
      pass

  async def mark_delivered(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by and claimed_by != interaction.user.id and not (is_manager(interaction.user) or interaction.user.guild_permissions.manage_guild):
      return await interaction.response.send_message("Only the staff member who owns this order can mark it delivered.", ephemeral=True)
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET status='Delivered' WHERE id=? AND guild_id=?", (order_id, interaction.guild.id))
    database.db.commit()
    await interaction.response.defer(ephemeral=True)
    await interaction.message.edit(
      view=OrderStaffActionView(
        claimed_by=claimed_by,
        status="Delivered",
        customer_id=customer_id,
        item=item,
        budget=budget,
        order_id=order_id,
      ),
      allowed_mentions=discord.AllowedMentions.none(),
    )
    await notify_order_customer(
      interaction.guild, customer_id, order_id,
      f"🚚 Order #{order_id} marked Delivered!",
      f"{interaction.user.mention} marked your order as **Delivered**. Please confirm everything looks good—staff will finalize/complete it shortly."
    )
    await interaction.followup.send(f"🚚 Order **#{order_id}** marked as **Delivered** (buyer notified).", ephemeral=True)

  async def mark_pending(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by and claimed_by != interaction.user.id and not (is_manager(interaction.user) or interaction.user.guild_permissions.manage_guild):
      return await interaction.response.send_message("Only the staff member who owns this order can mark it pending.", ephemeral=True)
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET status='Pending' WHERE id=? AND guild_id=?", (order_id, interaction.guild.id))
    database.db.commit()
    await interaction.response.defer(ephemeral=True)
    await interaction.message.edit(
      view=OrderStaffActionView(
        claimed_by=claimed_by,
        status="Pending",
        customer_id=customer_id,
        item=item,
        budget=budget,
        order_id=order_id,
      ),
      allowed_mentions=discord.AllowedMentions.none(),
    )
    await notify_order_customer(
      interaction.guild, customer_id, order_id,
      f"⏳ Order #{order_id} is Pending",
      f"{interaction.user.mention} updated your order status to **Pending**. Staff will update you as soon as progress continues."
    )
    await interaction.followup.send(f"⏳ Order **#{order_id}** set to **Pending** (buyer notified).", ephemeral=True)

  async def cancel(self, interaction):
    row = await self._order(interaction)
    if not row: return
    order_id, customer_id, item, budget, claimed_by, status, pending_to = row
    if claimed_by and claimed_by != interaction.user.id:
      return await interaction.response.send_message("Only the staff member who owns this order can cancel it.", ephemeral=True)
    if status in {"Completed", "Cancelled"}:
      return await interaction.response.send_message("This order is already closed.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET status='Cancelled',pending_transfer_to=NULL WHERE id=? AND guild_id=?", (order_id, interaction.guild.id))
    database.db.commit()
    await interaction.response.defer(ephemeral=True)
    cancelled_view = OrderStaffActionView(
      claimed_by,
      "Cancelled",
      customer_id=customer_id,
      item=item,
      budget=budget,
      order_id=order_id,
      include_actions=False,
    )
    try:
      await interaction.message.edit(view=cancelled_view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
      pass
    customer = interaction.guild.get_member(customer_id)
    if customer:
      try: await customer.send(f"Your shop order **#{order_id}** has been cancelled. Please contact the shop if you need help.")
      except (discord.Forbidden, discord.HTTPException): pass
    await interaction.followup.send(f"❌ Order **#{order_id}** cancelled.", ephemeral=True)

class OrderTransferSelectView(discord.ui.View):
  def __init__(self, order_id: int, owner_id: int):
    super().__init__(timeout=120)
    self.order_id = order_id
    self.owner_id = owner_id
    select = discord.ui.UserSelect(placeholder="Choose the receiving staff member", min_values=1, max_values=1)
    select.callback = self.selected
    self.add_item(select)

  async def selected(self, interaction: discord.Interaction):
    if interaction.user.id != self.owner_id:
      return await interaction.response.send_message("Only the current order owner can request a transfer.", ephemeral=True)
    target = interaction.data.get("values", [])
    if not target:
      return await interaction.response.send_message("Select a staff member.", ephemeral=True)
    target_id = int(target[0])
    member = interaction.guild.get_member(target_id)
    if not member or target_id == self.owner_id:
      return await interaction.response.send_message("Choose a different staff member from this server.", ephemeral=True)
    if not (is_manager(member) or member.guild_permissions.manage_channels or
            any(role.id == ORDER_STAFF_ROLE_ID for role in member.roles)):
      return await interaction.response.send_message("That member does not have order-management permission.", ephemeral=True)
    changed = database.db.execute("UPDATE shop_orders SET pending_transfer_to=? WHERE id=? AND guild_id=? AND claimed_by=? AND pending_transfer_to IS NULL AND status NOT IN ('Completed','Cancelled')",
                         (target_id, self.order_id, interaction.guild.id, self.owner_id)).rowcount
    if not changed:
      database.db.commit()
      return await interaction.response.send_message("The order changed or already has a pending transfer. The current owner still keeps it.", ephemeral=True)
    database.db.commit()
    await interaction.response.send_message(f"Transfer request sent to {member.mention}. The current owner keeps the order until they accept.", ephemeral=True)
    await notify_order_customer(
      interaction.guild, int(database.db.execute("SELECT customer_id FROM shop_orders WHERE id=?", (self.order_id,)).fetchone()[0]), self.order_id,
      f"🔄 Transfer requested for order #{self.order_id}",
      f"{interaction.user.mention} has requested to transfer your order to {member.mention}. The transfer is not complete yet. {interaction.user.mention} remains responsible for your order unless the other staff member accepts."
    )
    try:
      await member.send(embed=discord.Embed(title=f"🔄 Order transfer request #{self.order_id}",
        description=f"{interaction.user.mention} wants to transfer order **#{self.order_id}** to you.\n\nAccepting will make you the new owner. Until you accept, the current staff member keeps the order.",
        colour=_theme_colour("accent_primary")), view=OrderTransferDecisionView(self.order_id, self.owner_id, target_id))
    except (discord.Forbidden, discord.HTTPException):
      database.db.execute("UPDATE shop_orders SET pending_transfer_to=NULL WHERE id=? AND pending_transfer_to=?", (self.order_id, target_id))
      database.db.commit()
      await interaction.followup.send("I couldn't DM that staff member, so the transfer request was cancelled. The current owner still has the order.", ephemeral=True)

class OrderTransferDecisionView(discord.ui.View):
  def __init__(self, order_id: int, old_owner_id: int, target_id: int):
    super().__init__(timeout=None)
    self.order_id, self.old_owner_id, self.target_id = order_id, old_owner_id, target_id
    accept = discord.ui.Button(label="Accept Transfer", style=discord.ButtonStyle.success, custom_id=f"nebula_order_transfer_accept:{order_id}:{target_id}")
    decline = discord.ui.Button(label="Decline", style=discord.ButtonStyle.danger, custom_id=f"nebula_order_transfer_decline:{order_id}:{target_id}")
    accept.callback = self.accept
    decline.callback = self.decline
    self.add_item(accept); self.add_item(decline)

  async def accept(self, interaction):
    if interaction.user.id != self.target_id:
      return await interaction.response.send_message("This transfer request is for another staff member.", ephemeral=True)
    changed = database.db.execute("UPDATE shop_orders SET claimed_by=?,pending_transfer_to=NULL,status='Claimed' WHERE id=? AND claimed_by=? AND pending_transfer_to=? AND status NOT IN ('Completed','Cancelled')",
      (self.target_id, self.order_id, self.old_owner_id, self.target_id)).rowcount
    if not changed:
      database.db.commit()
      return await interaction.response.send_message("This transfer is no longer valid. The original owner still has the order, or it has been closed.", ephemeral=True)
    database.db.commit()
    await interaction.response.edit_message(content=f"✅ Order **#{self.order_id}** is now assigned to you.", embed=None, view=None)
    row = database.db.execute("SELECT guild_id,customer_id,channel_id,message_id FROM shop_orders WHERE id=?", (self.order_id,)).fetchone()
    if row:
      guild_id, customer_id, channel_id, message_id = row
      guild = bot.get_guild(guild_id)
      channel = guild.get_channel(channel_id) if guild else bot.get_channel(channel_id)
      if channel and message_id:
        try:
          msg = await channel.fetch_message(message_id)
          details = database.db.execute("SELECT item,budget FROM shop_orders WHERE id=?", (self.order_id,)).fetchone()
          if details:
            item, budget = details
            transferred_view = OrderStaffActionView(
              self.target_id,
              "Claimed",
              customer_id=customer_id,
              item=item,
              budget=budget,
              order_id=self.order_id,
            )
            await msg.edit(view=transferred_view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException: pass
      customer = guild.get_member(customer_id) if guild else None
      if customer:
        try: await customer.send(f"🔄 Your order **#{self.order_id}** has been transferred to {interaction.user.mention}.")
        except discord.Forbidden: pass

  async def decline(self, interaction):
    if interaction.user.id != self.target_id:
      return await interaction.response.send_message("This transfer request is for another staff member.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET pending_transfer_to=NULL WHERE id=? AND claimed_by=? AND pending_transfer_to=?",
               (self.order_id, self.old_owner_id, self.target_id))
    database.db.commit()
    await interaction.response.edit_message(content=f"Transfer declined. The original staff member still owns order **#{self.order_id}**.", embed=None, view=None)
    row = database.db.execute("SELECT guild_id,customer_id FROM shop_orders WHERE id=?", (self.order_id,)).fetchone()
    if row:
      guild = bot.get_guild(row[0])
      old_owner = guild.get_member(self.old_owner_id) if guild else None
      await notify_order_customer(
        guild, row[1], self.order_id,
        f"↩️ Transfer not completed for order #{self.order_id}",
        f"The transfer request was declined. {old_owner.mention if old_owner else 'The original staff member'} is still responsible for your order, and no action is needed from you."
      )

class OrderDetailsModal(discord.ui.Modal, title="Place Your Order"):
  item = discord.ui.TextInput(
    label="What would you like to order?",
    placeholder="Describe the product or service you want",
    style=discord.TextStyle.paragraph,
    min_length=3,
    max_length=1000
  )
  budget = discord.ui.TextInput(
    label="What is your budget?",
    placeholder="Example: $10 or ₹500",
    min_length=1,
    max_length=100
  )

  def __init__(self, owner_id: int, opened_at: float, guild_id: int):
    super().__init__(timeout=300)
    self.owner_id = owner_id
    self.opened_at = opened_at
    self.guild_id = guild_id

  async def on_submit(self, interaction: discord.Interaction):
    if interaction.user.id != self.owner_id:
      return await interaction.response.send_message(
        "This order form belongs to someone else.", ephemeral=True
      )
    if time.time() - self.opened_at > ORDER_PANEL_TIMEOUT:
      prefix_row = database.db.execute("SELECT prefix FROM guild_settings WHERE guild_id=?", (self.guild_id,)).fetchone()
      active_prefix = prefix_row[0] if prefix_row and prefix_row[0] else PREFIX
      return await interaction.response.send_message(
        f"⏰ This order panel has expired. Run `{active_prefix}order` again to create a new one.",
        ephemeral=True
      )

    # The order panel may be opened in DMs, so use the originating server ID
    # saved on the panel instead of interaction.guild (which is None in DMs).
    if not self.guild_id:
      return await interaction.response.send_message(
        "I couldn't identify the shop server for this order. Please run the order command again from the server.",
        ephemeral=True
      )

    blacklist_row = database.db.execute(
      "SELECT reason FROM shop_blacklist WHERE guild_id=? AND user_id=?",
      (self.guild_id, interaction.user.id)
    ).fetchone()
    if blacklist_row:
      return await interaction.response.send_message(
        f"Your account can't submit shop orders at the moment. Reason: {blacklist_row[0]}",
        ephemeral=True
      )

    channel = bot.get_channel(ORDER_SUBMISSION_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
      try:
        channel = await bot.fetch_channel(ORDER_SUBMISSION_CHANNEL_ID)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        channel = None
    if not isinstance(channel, discord.TextChannel):
      return await interaction.response.send_message(
        "I couldn't access the order submission channel. Please contact staff.",
        ephemeral=True
      )

    initial_view = OrderStaffActionView(
      None,
      "Pending",
      customer_id=interaction.user.id,
      item=self.item.value,
      budget=self.budget.value,
      order_id=None,
      ping_role_id=ORDER_STAFF_ROLE_ID,
    )
    await interaction.response.defer(ephemeral=True)
    try:
      order_message = await channel.send(
        view=initial_view,
        allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False)
      )
      cur = database.db.execute(
        "INSERT INTO shop_orders (guild_id,customer_id,channel_id,message_id,item,budget,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
        (self.guild_id, interaction.user.id,
         channel.id, order_message.id, self.item.value, self.budget.value, "Pending", time.time())
      )
      database.db.commit()
      order_id = cur.lastrowid
    except (discord.HTTPException, sqlite3.Error):
      return await interaction.followup.send(
        "I couldn't submit your order right now. Please try again or contact staff.",
        ephemeral=True
      )
    try:
      final_view = OrderStaffActionView(
        None,
        "Pending",
        customer_id=interaction.user.id,
        item=self.item.value,
        budget=self.budget.value,
        order_id=order_id,
      )
      await order_message.edit(view=final_view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
      pass
    await interaction.followup.send(
      f"✅ Your order **#{order_id}** has been submitted to the shop team!",
      ephemeral=True
    )

class OrderPanelView(discord.ui.View):
  def __init__(self, owner_id: int, guild_id: int):
    super().__init__(timeout=ORDER_PANEL_TIMEOUT)
    self.owner_id = owner_id
    self.guild_id = guild_id
    self.opened_at = time.time()
    self.panel_message = None

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.owner_id:
      prefix_row = database.db.execute("SELECT prefix FROM guild_settings WHERE guild_id=?", (self.guild_id,)).fetchone()
      active_prefix = prefix_row[0] if prefix_row and prefix_row[0] else PREFIX
      await interaction.response.send_message(
        f"⛔ This order panel isn't yours. Use `{active_prefix}order` to open your own panel.",
        ephemeral=True
      )
      return False
    return True

  @discord.ui.button(label="Place Order", style=discord.ButtonStyle.primary, emoji="🛒")
  async def place_order(self, interaction: discord.Interaction, button: discord.ui.Button):
    if time.time() - self.opened_at > ORDER_PANEL_TIMEOUT:
      prefix_row = database.db.execute("SELECT prefix FROM guild_settings WHERE guild_id=?", (self.guild_id,)).fetchone()
      active_prefix = prefix_row[0] if prefix_row and prefix_row[0] else PREFIX
      return await interaction.response.send_message(
        f"⏰ This order panel has expired. Run `{active_prefix}order` again.",
        ephemeral=True
      )
    await interaction.response.send_modal(OrderDetailsModal(self.owner_id, self.opened_at, self.guild_id))

  async def on_timeout(self):
    if self.panel_message:
      try:
        await self.panel_message.delete()
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass

async def _post_restock_announcement(
  ctx,
  product: str,
  duration: str,
  price: str,
  image_url: str = "",
  *,
  extra_note: str = "",
) -> None:
  if any(len(value) > 250 for value in (product, duration, price)):
    await ctx.reply("Each restock field must be 250 characters or fewer.")
    return
  if image_url and (len(image_url) > 500 or not image_url.startswith(("https://", "http://"))):
    await ctx.reply("The optional image must be a valid HTTP or HTTPS URL.")
    return
  target_row = database.db.execute(
    "SELECT channel_id FROM restock_settings WHERE guild_id=?", (ctx.guild.id,)
  ).fetchone()
  target = ctx.guild.get_channel(target_row[0]) if target_row else ctx.channel
  if not isinstance(target, discord.TextChannel):
    await ctx.reply("The configured restock channel is unavailable. Set it again with `$restockchannel #channel`.")
    return
  desc = f"**{product}** is back in stock!"
  if extra_note:
    desc = f"{desc}\n\n{extra_note[:600]}"
  embed = discord.Embed(
    title="📦 RESTOCK AVAILABLE",
    description=desc,
    colour=_theme_colour("success"),
    timestamp=discord.utils.utcnow()
  )
  embed.add_field(name="Duration / Plan", value=duration, inline=True)
  embed.add_field(name="Price", value=price, inline=True)
  embed.add_field(name="Availability", value="🟢 Available", inline=True)
  if image_url:
    embed.set_image(url=image_url)
  embed.set_footer(text=f"Nebula Shop • Restocked by {ctx.author.display_name}")
  role_row = database.db.execute(
    "SELECT role_id FROM restock_role_settings WHERE guild_id=?", (ctx.guild.id,)
  ).fetchone()
  ping_role = ctx.guild.get_role(role_row[0]) if role_row else None
  announcement_text = ping_role.mention if ping_role else None
  allowed = (
    discord.AllowedMentions(roles=[ping_role], users=False, everyone=False, replied_user=False)
    if ping_role else discord.AllowedMentions.none()
  )
  try:
    posted = await target.send(content=announcement_text, embed=embed, allowed_mentions=allowed)
  except discord.Forbidden:
    await ctx.reply("❌ I can't send messages or embeds in the configured restock channel.")
    return
  database.db.execute(
    "INSERT INTO restock_history (guild_id,channel_id,message_id,product,duration,price,restocked_by,created_at) "
    "VALUES (?,?,?,?,?,?,?,?)",
    (ctx.guild.id, target.id, posted.id, product, duration, price, ctx.author.id, time.time())
  )
  database.db.commit()
  await ctx.reply(f"✅ Restock announcement posted in {target.mention}.", mention_author=False)

class NebulaPublicOrderPanel(discord.ui.View):
  def __init__(self):
    super().__init__(timeout=None)

  @discord.ui.button(label="Place Order", style=discord.ButtonStyle.success, emoji="🛒", custom_id="nebula_public_order_place")
  async def place(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.guild is None:
      return await interaction.response.send_message("Please use this order panel inside the shop server.", ephemeral=True)
    await interaction.response.send_modal(OrderDetailsModal(interaction.user.id, time.time(), interaction.guild.id))

  @discord.ui.button(label="My Orders", style=discord.ButtonStyle.secondary, emoji="📋", custom_id="nebula_public_order_history")
  async def history(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.guild is None:
      return await interaction.response.send_message("Please use this order panel inside the shop server.", ephemeral=True)
    rows = database.db.execute(
      "SELECT id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? AND customer_id=? ORDER BY id DESC LIMIT 10",
      (interaction.guild.id, interaction.user.id)
    ).fetchall()
    if not rows:
      return await interaction.response.send_message("You have no recorded orders yet.", ephemeral=True)
    lines = [f"**#{oid} · {status}** — {item[:100]} · {budget} · <t:{int(created)}:R>"
             for oid,item,budget,status,created in rows]
    await interaction.response.send_message(embed=discord.Embed(
      title="📋 Your Nebula Shop Orders", description="\n".join(lines)[:4000],
      colour=_theme_colour("accent_primary")), ephemeral=True)

  @discord.ui.button(label="Get Support", style=discord.ButtonStyle.secondary, emoji="🎧", custom_id="nebula_public_order_support")
  async def support(self, interaction: discord.Interaction, button: discord.ui.Button):
    await interaction.response.send_message(
      "Please use the **Support Ticket** option in the Nebula Shop Support Center.",
      ephemeral=True
    )

class OrderListPagerView(discord.ui.View):
  """Paginated & filterable view for $orderlist."""

  STATUS_OPTIONS = ["All", "Pending", "Claimed", "Delivered", "Completed", "Cancelled"]

  def __init__(self, ctx, rows: list, *, status_filter: str = "All", per_page: int = 8, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.ctx = ctx
    self.author_id = ctx.author.id
    self.guild = ctx.guild
    self.rows = rows
    self.status_filter = status_filter
    self.per_page = per_page
    self.page = 1
    self.message = None
    self._sync_controls()

  def _filtered_rows(self) -> list:
    if self.status_filter == "All":
      return self.rows
    target = self.status_filter.casefold()
    return [r for r in self.rows if str(r[4] or "").casefold() == target]

  def _build_embed(self) -> discord.Embed:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(self.page, total_pages))
    start = (self.page - 1) * self.per_page
    chunk = filtered[start:start + self.per_page]
    if not chunk:
      desc = f"No shop orders found with status **{self.status_filter}**."
    else:
      lines = []
      for oid, customer_id, item, budget, status, created in chunk:
        member = self.guild.get_member(customer_id)
        customer = member.mention if member else f"`{customer_id}`"
        lines.append(f"**#{oid}** • **{status}** • {customer}\n{str(item)[:90]} — {budget} • <t:{int(created)}:R>")
      desc = "\n\n".join(lines)[:4000]
    embed = discord.Embed(
      title=f"🛒 Recent Shop Orders ({self.status_filter})",
      description=desc,
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Page {self.page}/{total_pages} • {len(filtered)} matching order(s)")
    return embed

  def _sync_controls(self) -> None:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.prev_btn.disabled = self.page <= 1
    self.next_btn.disabled = self.page >= total_pages
    for opt in self.status_select.options:
      opt.default = (opt.value == self.status_filter)

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran `$orderlist` can use these controls.", ephemeral=True)
      return False
    return True

  @discord.ui.select(
    placeholder="Filter by order status…",
    options=[discord.SelectOption(label=s, value=s) for s in ["All", "Pending", "Claimed", "Delivered", "Completed", "Cancelled"]],
  )
  async def status_select(self, interaction: discord.Interaction, select: discord.ui.Select):
    if not await self._ensure_author(interaction):
      return
    self.status_filter = select.values[0]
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

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.rows = database.db.execute(
      "SELECT id,customer_id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? ORDER BY id DESC LIMIT 100",
      (self.guild.id,),
    ).fetchall()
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

class MyOrdersPagerView(discord.ui.View):
  """Paginated & status-filterable view for $myorders."""

  STATUS_OPTIONS = ["All", "Pending", "Claimed", "Delivered", "Completed", "Cancelled"]

  def __init__(self, ctx, rows: list, *, status_filter: str = "All", per_page: int = 8, timeout: float = 180):
    super().__init__(timeout=timeout)
    self.author_id = ctx.author.id
    self.guild_id = ctx.guild.id
    self.rows = rows
    self.status_filter = status_filter
    self.per_page = per_page
    self.page = 1
    self.message = None
    self._sync_controls()

  def _filtered_rows(self) -> list:
    if self.status_filter == "All":
      return self.rows
    target = self.status_filter.casefold()
    return [r for r in self.rows if str(r[3] or "").casefold() == target]

  def _build_embed(self) -> discord.Embed:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.page = max(1, min(self.page, total_pages))
    start = (self.page - 1) * self.per_page
    chunk = filtered[start:start + self.per_page]
    if not chunk:
      desc = f"You have no orders with status **{self.status_filter}**."
    else:
      lines = [
        f"**#{oid}** • **{status}**\n{str(item)[:100]} — {budget} • <t:{int(created)}:R>"
        for oid, item, budget, status, created in chunk
      ]
      desc = "\n\n".join(lines)[:4000]
    embed = discord.Embed(
      title=f"🛍️ Your Shop Orders ({self.status_filter})",
      description=desc,
      colour=_theme_colour("accent_primary"),
    )
    embed.set_footer(text=f"Page {self.page}/{total_pages} • {len(filtered)} order(s)")
    return embed

  def _sync_controls(self) -> None:
    filtered = self._filtered_rows()
    total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
    self.prev_btn.disabled = self.page <= 1
    self.next_btn.disabled = self.page >= total_pages
    for opt in self.status_select.options:
      opt.default = (opt.value == self.status_filter)

  async def _ensure_author(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.author_id:
      await interaction.response.send_message("⛔ Only the person who ran `$myorders` can use these controls.", ephemeral=True)
      return False
    return True

  @discord.ui.select(
    placeholder="Filter by order status…",
    options=[discord.SelectOption(label=s, value=s) for s in ["All", "Pending", "Claimed", "Delivered", "Completed", "Cancelled"]],
  )
  async def status_select(self, interaction: discord.Interaction, select: discord.ui.Select):
    if not await self._ensure_author(interaction):
      return
    self.status_filter = select.values[0]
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

  @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.primary)
  async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
    if not await self._ensure_author(interaction):
      return
    self.rows = database.db.execute(
      "SELECT id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? AND customer_id=? ORDER BY id DESC LIMIT 100",
      (self.guild_id, self.author_id),
    ).fetchall()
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

async def update_order_status(ctx, order_id: int, new_status: str, action_label: str):
  row=database.db.execute("SELECT channel_id,message_id FROM shop_orders WHERE id=? AND guild_id=?",(order_id,ctx.guild.id)).fetchone()
  if not row:
    return await ctx.reply(f"Order **#{order_id}** was not found.")
  database.db.execute("UPDATE shop_orders SET status=? WHERE id=? AND guild_id=?",(new_status,order_id,ctx.guild.id))
  database.db.commit()
  channel_id,message_id=row
  channel=bot.get_channel(channel_id)
  if channel and message_id:
    try:
      message=await channel.fetch_message(message_id)
      embed=message.embeds[0] if message.embeds else discord.Embed(title=f"🛒 Shop Order #{order_id}",colour=_theme_colour("accent_primary"))
      embed.set_footer(text=f"Nebula Shop • Order #{order_id} • {new_status}")
      await message.edit(embed=embed)
    except (discord.NotFound,discord.Forbidden,discord.HTTPException):
      pass
  await ctx.reply(f"✅ Order **#{order_id}** {action_label}. Status: **{new_status}**.")

class OrderFollowupPingStaffView(discord.ui.View):
  """Customer can ping the staff member who completed this order from the DM."""
  def __init__(self, order_id: int):
    super().__init__(timeout=None)
    self.order_id = order_id
    button = discord.ui.Button(label="Ping Staff", style=discord.ButtonStyle.primary,
                               emoji="🔔", custom_id=f"nebula_order_ping_staff:{order_id}")
    button.callback = self.ping_staff
    self.add_item(button)

  async def ping_staff(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT guild_id,customer_id,completed_by,channel_id FROM shop_orders WHERE id=?", (self.order_id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This order could not be found.", ephemeral=True)
    guild_id, customer_id, staff_id, channel_id = row
    if interaction.user.id != customer_id:
      return await interaction.response.send_message("Only the customer who placed this order can ping its staff member.", ephemeral=True)
    if not staff_id:
      return await interaction.response.send_message("The completing staff member could not be identified.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    guild = bot.get_guild(guild_id)
    channel = guild.get_channel(channel_id) if guild else bot.get_channel(channel_id)
    if not channel:
      return await interaction.followup.send("I couldn't find the order channel. Please contact shop staff.", ephemeral=True)
    try:
      await channel.send(
        f"🔔 {interaction.user.mention} is requesting an update on completed order **#{self.order_id}**. <@{staff_id}>",
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
      )
      await interaction.followup.send("✅ The staff member who completed your order has been pinged.", ephemeral=True)
    except discord.HTTPException:
      await interaction.followup.send("I couldn't send the ping right now. Please try again later.", ephemeral=True)

class OrderFollowupView(discord.ui.View):
  """Persistent Yes/No buttons sent to a customer when their order is completed."""
  def __init__(self, order_id: int):
    super().__init__(timeout=None)
    self.order_id = order_id
    yes = discord.ui.Button(
      label="Yes, create a ticket", style=discord.ButtonStyle.success,
      emoji="🎫", custom_id=f"nebula_order_ticket_yes:{order_id}"
    )
    no = discord.ui.Button(
      label="No / Cancel", style=discord.ButtonStyle.secondary,
      custom_id=f"nebula_order_ticket_no:{order_id}"
    )
    yes.callback = self.accept
    no.callback = self.decline
    receipt = discord.ui.Button(
      label="Receipt", style=discord.ButtonStyle.primary,
      emoji="🧾", custom_id=f"nebula_order_receipt:{order_id}"
    )
    vouch = discord.ui.Button(
      label="Leave Vouch", style=discord.ButtonStyle.secondary,
      emoji="⭐", custom_id=f"nebula_order_vouch:{order_id}"
    )
    receipt.callback = self.show_receipt
    vouch.callback = self.leave_vouch
    self.add_item(yes)
    self.add_item(no)
    self.add_item(receipt)
    self.add_item(vouch)

  async def show_receipt(self, interaction: discord.Interaction):
    row = database.db.execute(
      "SELECT id,item,budget,status,created_at,customer_id FROM shop_orders WHERE id=?",
      (self.order_id,)
    ).fetchone()
    if not row:
      return await interaction.response.send_message("This order could not be found.", ephemeral=True)
    oid, item, budget, status, created_at, customer_id = row
    if interaction.user.id != customer_id:
      return await interaction.response.send_message("This receipt belongs to another customer.", ephemeral=True)
    embed = discord.Embed(
      title=f"🧾 Nebula Shop • Order Receipt #{oid}",
      colour=_theme_colour("success"),
    )
    embed.add_field(name="Item", value=str(item)[:500], inline=False)
    embed.add_field(name="Budget / Price", value=str(budget)[:120], inline=True)
    embed.add_field(name="Status", value=str(status), inline=True)
    if created_at:
      embed.add_field(name="Placed", value=f"<t:{int(created_at)}:F>", inline=False)
    embed.set_footer(text="Nebula Shop • Verified Order Receipt")
    await interaction.response.send_message(embed=embed, ephemeral=True)

  async def leave_vouch(self, interaction: discord.Interaction):
    await interaction.response.send_message(
      f"⭐ Thank you for shopping with **Nebula Shop**! To leave a vouch/rating for Order **#{self.order_id}**, use:\n"
      f"`$orderfeedback {self.order_id} <1-5> <your review>`",
      ephemeral=True,
    )

  async def accept(self, interaction: discord.Interaction):
    row = database.db.execute(
      "SELECT guild_id,customer_id,completed_by,followup_state,item FROM shop_orders WHERE id=?",
      (self.order_id,)
    ).fetchone()
    if not row:
      return await interaction.response.send_message("This order could not be found.", ephemeral=True)
    guild_id, customer_id, completed_by, state, item = row
    if interaction.user.id != customer_id:
      return await interaction.response.send_message("This order confirmation belongs to another customer.", ephemeral=True)
    if state == "created":
      return await interaction.response.send_message("A follow-up ticket has already been created for this order.", ephemeral=True)
    if state == "declined":
      return await interaction.response.send_message("You already declined this ticket offer. Please contact the shop if you change your mind.", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    guild = bot.get_guild(guild_id)
    if guild is None:
      try:
        guild = await bot.fetch_guild(guild_id)
      except discord.HTTPException:
        guild = None
    if guild is None:
      return await interaction.followup.send("I couldn't find the shop server. Please contact the shop staff.", ephemeral=True)
    member = guild.get_member(customer_id)
    if member is None:
      try:
        member = await guild.fetch_member(customer_id)
      except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        member = None
    if member is None:
      return await interaction.followup.send("I couldn't find your server membership. Please rejoin the server and contact staff.", ephemeral=True)

    completing_staff = None
    if completed_by:
      completing_staff = guild.get_member(completed_by)
      if completing_staff is None:
        try:
          completing_staff = await guild.fetch_member(completed_by)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          completing_staff = None

    # Reuse an existing open ticket only if the customer already has one;
    # still clean up stale records and grant the completing staff member access.
    existing_rows = database.db.execute(
      "SELECT channel_id FROM tickets WHERE guild_id=? AND owner_id=?",
      (guild_id, customer_id)
    ).fetchall()
    for (existing_id,) in existing_rows:
      existing_channel = guild.get_channel(existing_id)
      if existing_channel:
        if completing_staff is not None:
          try:
            await existing_channel.set_permissions(
              completing_staff,
              view_channel=True, send_messages=True, read_message_history=True
            )
          except discord.HTTPException:
            pass
        database.db.execute("UPDATE shop_orders SET followup_state='created' WHERE id=?", (self.order_id,))
        if completed_by:
          database.db.execute("INSERT OR REPLACE INTO order_ticket_staff (channel_id,staff_id,order_id) VALUES (?,?,?)",
                     (existing_channel.id, completed_by, self.order_id))
        database.db.commit()
        await interaction.followup.send(
          f"You already have an open ticket: {existing_channel.mention}. The order staff have been notified there.",
          ephemeral=True
        )
        try:
          await interaction.message.edit(content=f"✅ Your existing ticket is ready: {existing_channel.mention}. The completing staff member has been notified.", view=OrderFollowupPingStaffView(self.order_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
          pass
        try:
          await existing_channel.send(
            f"🎫 Follow-up for completed order **#{self.order_id}**. "
            f"{member.mention} {completing_staff.mention if completing_staff else f'<@{completed_by}>' if completed_by else ''}".strip(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
          )
        except discord.HTTPException:
          pass
        return
      for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
        database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (existing_id,))
    database.db.commit()

    category_id, ping_role_id, view_role_id, claim_role_id, welcome, _ = database.ticket_settings(guild_id)
    category_id = database.ticket_category_id(guild_id, "order")
    try:
      category = await resolve_ticket_category(guild, category_id)
    except discord.Forbidden:
      return await interaction.followup.send(
        "I can't access the configured **Order** ticket category. Give Nebula Manager View Channel and Manage Channels permissions there.",
        ephemeral=True
      )
    except (discord.NotFound, ValueError):
      return await interaction.followup.send(
        "The configured **Order** ticket category is invalid. Ask staff to fix it with `$ticketcategory order <category ID>`.",
        ephemeral=True
      )
    except discord.HTTPException:
      return await interaction.followup.send(
        "Discord couldn't verify the Order ticket category. Please try again.",
        ephemeral=True
      )
    overwrites = {
      guild.default_role: discord.PermissionOverwrite(view_channel=False),
      member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    if completing_staff is not None:
      overwrites[completing_staff] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True
      )
    bot_member = guild.me or guild.get_member(bot.user.id)
    if bot_member:
      overwrites[bot_member] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, manage_channels=True, read_message_history=True
      )
    order_ping_role_ids = database.ticket_ping_role_ids(guild_id, "order")
    order_ping_roles = [
      role for role_id in order_ping_role_ids
      if (role := guild.get_role(int(role_id))) is not None
    ]
    for role_id in (view_role_id, claim_role_id):
      role = guild.get_role(role_id) if role_id else None
      if role:
        overwrites[role] = discord.PermissionOverwrite(
          view_channel=True, send_messages=True, read_message_history=True
        )
    for role in order_ping_roles:
      overwrites[role] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True
      )
    safe_name = re.sub(r"[^a-z0-9-]", "-", member.name.lower())[:18] or "customer"
    try:
      ticket_channel = await guild.create_text_channel(
        name=f"order-{safe_name}", category=category, overwrites=overwrites,
        reason=f"Customer accepted follow-up for completed order #{self.order_id}"
      )
      database.db.execute(
        "INSERT OR REPLACE INTO tickets (channel_id,guild_id,owner_id,kind,claimed_by) VALUES (?,?,?,?,NULL)",
        (ticket_channel.id, guild_id, customer_id, "order")
      )
      database.db.execute(
        "INSERT OR REPLACE INTO ticket_activity VALUES (?,?,?,0)",
        (ticket_channel.id, guild_id, time.time())
      )
      database.db.execute("UPDATE shop_orders SET followup_state='created' WHERE id=?", (self.order_id,))
      if completed_by:
        database.db.execute("INSERT OR REPLACE INTO order_ticket_staff (channel_id,staff_id,order_id) VALUES (?,?,?)",
                   (ticket_channel.id, completed_by, self.order_id))
      database.db.commit()
    except (discord.Forbidden, discord.HTTPException):
      return await interaction.followup.send("I couldn't create the ticket. Please contact shop staff.", ephemeral=True)

    completing_staff = guild.get_member(completed_by) if completed_by else None
    staff_ping = completing_staff.mention if completing_staff else f"<@{completed_by}>" if completed_by else "Not assigned"
    role_ping = " ".join(role.mention for role in order_ping_roles)
    order_details = database.db.execute(
      "SELECT budget,created_at FROM shop_orders WHERE id=? AND guild_id=?",
      (self.order_id, guild_id)
    ).fetchone()
    order_budget = order_details[0] if order_details else "Not provided"
    try:
      ticket_colour_int = int(database.ticket_settings(guild_id)[5], 16)
    except (TypeError, ValueError):
      ticket_colour_int = NEBULA_ORDER_ACCENT_INT
    followup_created = int(time.time())
    order_fields = [
      ("👤 Customer", member.mention),
      ("📋 Request", (item or "Not provided")[:250]),
      ("🕒 Created", f"<t:{followup_created}:R>"),
    ]
    if order_budget:
      order_fields.append(("💰 Budget", str(order_budget)[:1024]))
    order_fields.append(("🛒 Order Number", f"#ORD-{self.order_id:04d}"))
    order_fields.append(("🧑‍💼 Completing Staff", staff_ping))
    if welcome:
      order_fields.append(("💬 Staff Message", welcome[:1024]))
    order_fields.append(("🛡️ Safety Reminder", "Do not share personal, password, or payment details in this ticket."))
    order_welcome_view = TicketControlView(
      order_ticket=True,
      title="🎫 Order Ticket",
      description="A new order ticket has been created.  •  🟢 **Open · Unclaimed**",
      fields=order_fields,
      footer=f"Nebula Shop • Order #{self.order_id} • Order Follow-up",
      ping_text=f"{member.mention} {staff_ping} {role_ping}".strip(),
      accent_colour=ticket_colour_int,
    )
    try:
      await ticket_channel.send(
        view=order_welcome_view,
        allowed_mentions=discord.AllowedMentions(users=True, roles=order_ping_roles, everyone=False)
      )
    except discord.HTTPException:
      # Keep the ticket usable even if Discord rejects the rich welcome embed.
      await ticket_channel.send(
        f"Welcome {member.mention}! Your **Order Follow-up** ticket for order **#{self.order_id}** is ready.\n"
        f"**Product / Service:** {(item or 'Not provided')[:800]}\n"
        f"**Budget:** {str(order_budget)[:200]}\n**Completing Staff:** {staff_ping}\n"
        "Please keep discussion here and never share passwords or recovery codes.",
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
      )
    await interaction.followup.send(
      f"🎫 Your private ticket is ready: {ticket_channel.mention}\n"
      "The staff member who completed your order has been notified. You can use **Ping Staff** below if you need their attention again.",
      ephemeral=True
    )
    try:
      await interaction.message.edit(content="✅ Your ticket has been created. The completing staff member has been notified.", view=OrderFollowupPingStaffView(self.order_id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      pass

  async def decline(self, interaction: discord.Interaction):
    row = database.db.execute(
      "SELECT guild_id,customer_id,completed_by,channel_id,followup_state,item FROM shop_orders WHERE id=?", (self.order_id,)
    ).fetchone()
    if not row:
      return await interaction.response.send_message("This order could not be found.", ephemeral=True)
    guild_id, customer_id, completed_by, channel_id, state, item = row
    if interaction.user.id != customer_id:
      return await interaction.response.send_message("This order confirmation belongs to another customer.", ephemeral=True)
    if state == "created":
      return await interaction.response.send_message("A ticket has already been created for this order.", ephemeral=True)
    if state == "declined":
      return await interaction.response.send_message("You already declined the follow-up ticket. Your completed order remains recorded.", ephemeral=True)
    database.db.execute("UPDATE shop_orders SET followup_state='declined' WHERE id=?", (self.order_id,))
    database.db.commit()
    await interaction.response.edit_message(content="No problem! Your follow-up ticket request was cancelled. Your order remains marked as completed. Contact the shop whenever you need help.", embed=None, view=None)
    guild = bot.get_guild(guild_id)
    channel = guild.get_channel(channel_id) if guild else bot.get_channel(channel_id)
    staff_mention = f"<@{completed_by}>" if completed_by else "the completing staff member"
    if channel:
      try:
        await channel.send(
          f"ℹ️ {interaction.user.mention} declined the follow-up ticket for completed order **#{self.order_id}** ({item[:180]}). {staff_mention} has been notified. The order remains **Completed**.",
          allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
      except discord.HTTPException:
        pass

async def notify_order_completed(ctx, order_id: int):
  row = database.db.execute(
    "SELECT customer_id,item,budget,created_at FROM shop_orders WHERE id=? AND guild_id=?",
    (order_id, ctx.guild.id)
  ).fetchone()
  if not row:
    return
  customer_id, item, budget, created_at = row
  # Mark completion and record the completing staff member even if the customer
  # has left the server or has DMs disabled.
  database.db.execute(
    "UPDATE shop_orders SET status='Completed',completed_by=?,followup_state='dm_failed' WHERE id=? AND guild_id=?",
    (ctx.author.id, order_id, ctx.guild.id)
  )
  database.db.commit()
  customer = ctx.guild.get_member(customer_id)
  if customer is None:
    try:
      customer = await ctx.guild.fetch_member(customer_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      customer = None
  if customer is None:
    return await ctx.reply("✅ Order marked completed, but I couldn't find the customer to send the DM.")
  embed = discord.Embed(
    title=f"✅ Your order #{order_id} is complete!",
    description=(
      "Your order has been marked as completed by our shop team. Thank you for ordering with Nebula Shop!\n\n"
      "Would you like a private ticket with the staff member who completed your order? They can help with any final questions or follow-up."
    ),
    colour=_theme_colour("success"), timestamp=discord.utils.utcnow()
  )
  embed.add_field(name="Requested item / service", value=item[:900], inline=False)
  embed.add_field(name="Budget", value=budget[:100], inline=True)
  staff = ctx.guild.get_member(ctx.author.id)
  embed.add_field(name="Completed by", value=staff.mention if staff else f"<@{ctx.author.id}>", inline=True)
  embed.add_field(name="Next step", value="Choose **Create Ticket** to speak privately with your completing staff member, or **No / Cancel** to finish without a ticket.", inline=False)
  embed.set_footer(text="Nebula Shop • Order Follow-up")
  if getattr(customer, "bot", False):
    return await ctx.reply(
      f"✅ Order **#{order_id}** completed (DM skipped for bot customer {customer.mention})."
    )
  try:
    await customer.send(embed=embed, view=OrderFollowupView(order_id))
    database.db.execute(
      "UPDATE shop_orders SET status='Completed',completed_by=?,followup_state='offered' WHERE id=? AND guild_id=?",
      (ctx.author.id, order_id, ctx.guild.id)
    )
    database.db.commit()
    await ctx.reply(f"✅ Order **#{order_id}** completed. I DM'd {customer.mention} to ask whether they'd like a follow-up ticket.")
  except (discord.Forbidden, discord.HTTPException):
    database.db.execute(
      "UPDATE shop_orders SET status='Completed',completed_by=?,followup_state='dm_failed' WHERE id=? AND guild_id=?",
      (ctx.author.id, order_id, ctx.guild.id)
    )
    database.db.commit()
    await ctx.reply(
      f"✅ Order **#{order_id}** completed, but I couldn't DM {customer.mention}. "
      "They may have DMs disabled or blocked the bot."
    )

class ShopOrdersCog(commands.Cog):
    """Shop orders, transfers, customer follow-ups, restocks, blacklists, and payments."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="restockchannel", help="Set the channel used for restock announcements.")
    @commands.guild_only()
    async def restock_channel(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute(
        "INSERT INTO restock_settings (guild_id,channel_id) VALUES (?,?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id",
        (ctx.guild.id, channel.id)
      )
      database.db.commit()
      await ctx.reply(f"✅ Restock announcements will be posted in {channel.mention}.")

    @commands.command(name="restockrole", help="Set or disable the role pinged in restock announcements.")
    @commands.guild_only()
    async def restock_role(self, ctx, role: Optional[discord.Role] = None):
      await ensure_mod(ctx, "manage_guild")
      if role is None:
        database.db.execute("DELETE FROM restock_role_settings WHERE guild_id=?", (ctx.guild.id,))
        database.db.commit()
        return await ctx.reply("✅ Restock role ping disabled.", mention_author=False)
      if role.is_default() or role.managed:
        return await ctx.reply("❌ Choose a normal server role, not @everyone or a managed integration role.")
      database.db.execute(
        "INSERT INTO restock_role_settings (guild_id,role_id) VALUES (?,?) "
        "ON CONFLICT(guild_id) DO UPDATE SET role_id=excluded.role_id",
        (ctx.guild.id, role.id)
      )
      database.db.commit()
      await ctx.reply(f"✅ Restock announcements will ping {role.mention}.", mention_author=False)

    @commands.hybrid_command(name="restock", description="Announce that a shop product is back in stock.")
    @commands.guild_only()
    async def restock(self, ctx, *, details: str):
      await ensure_mod(ctx, "manage_messages")
      parts = [part.strip() for part in details.split("|", 3)]
      if len(parts) not in (3, 4) or not all(parts[:3]):
        return await ctx.reply(
          "Usage: `$restock Product name | Duration/Plan | Price | Image URL (optional)`\n"
          "Example: `$restock Netflix Premium | Lifetime | ₹150 | https://example.com/product.png`",
          mention_author=False
        )
      product, duration, price = parts[:3]
      image_url = parts[3] if len(parts) == 4 else ""
      await _post_restock_announcement(ctx, product, duration, price, image_url)

    @commands.hybrid_command(name="order", description="Open your private shop order panel.")
    @commands.guild_only()
    async def order(self, ctx):
      view = OrderPanelView(ctx.author.id, ctx.guild.id)
      embed = discord.Embed(
        title="🛒 Nebula Shop • Order Panel",
        description=(
          "Use the button below to place an order.\n\n"
          "The form will ask: **What would you like to order?** and **What is your budget?**\n"
          "This panel is private to you and expires after **10 minutes** if you don't submit an order."
        ),
        colour=_theme_colour("accent_primary")
      )
      embed.set_footer(text="Nebula Manager • Private Order Panel")

      if ctx.interaction:
        await ctx.send(embed=embed, view=view, ephemeral=True)
        try:
          view.panel_message = await ctx.interaction.original_response()
        except discord.HTTPException:
          pass
      else:
        if getattr(ctx.author, "bot", False):
          await ctx.reply("📩 Order panel is ready (DM delivery is only available for member accounts).")
        else:
          try:
            view.panel_message = await ctx.author.send(embed=embed, view=view)
            await ctx.reply("📩 I've sent your private order panel in DMs.")
          except (discord.Forbidden, discord.HTTPException):
            await ctx.reply("I couldn't DM you. Please enable DMs from server members and try `$order` again.")

    @commands.command(name="orderpanel", help="Post the public customer order panel in this channel.")
    @commands.guild_only()
    async def order_panel_command(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      embed = discord.Embed(
        title="🛒 NEBULA SHOP — ORDER CENTER",
        description=(
          "**Welcome to Nebula Shop!**\n\n"
          "Use the buttons below to place and manage your orders.\n\n"
          "🛍️ **Place Order** — Submit a product request and budget.\n"
          "📋 **My Orders** — View your order history.\n"
          "🎧 **Get Support** — Open the separate Support Ticket panel.\n\n"
          "**NEBULA SHOP • Safe & Trusted Trading**"
        ), colour=_theme_colour("accent_primary")
      )
      await ctx.send(embed=embed, view=NebulaPublicOrderPanel())
      try:
        await ctx.message.delete()
      except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        pass

    @commands.command(name="stopdmorder", help="Stop all order-related DMs from Nebula Manager.")
    @commands.guild_only()
    async def stop_order_dms(self, ctx):
      database.db.execute("INSERT INTO order_dm_preferences(guild_id,user_id,enabled) VALUES (?,?,0) ON CONFLICT(guild_id,user_id) DO UPDATE SET enabled=0",
                 (ctx.guild.id,ctx.author.id)); database.db.commit()
      await ctx.reply("🔕 Order-related DMs are now disabled for you. Ticket DMs are unaffected.")

    @commands.command(name="startdmorder", help="Resume order-related DMs from Nebula Manager.")
    @commands.guild_only()
    async def start_order_dms(self, ctx):
      database.db.execute("INSERT INTO order_dm_preferences(guild_id,user_id,enabled) VALUES (?,?,1) ON CONFLICT(guild_id,user_id) DO UPDATE SET enabled=1",
                 (ctx.guild.id,ctx.author.id)); database.db.commit()
      await ctx.reply("🔔 Order-related DMs are enabled again.")

    @commands.command(name="dmorderstatus", help="Check your order DM preference.")
    @commands.guild_only()
    async def order_dm_status(self, ctx):
      row=database.db.execute("SELECT enabled FROM order_dm_preferences WHERE guild_id=? AND user_id=?",(ctx.guild.id,ctx.author.id)).fetchone()
      enabled=True if row is None else bool(row[0])
      await ctx.reply("🔔 Order DMs: **Enabled**" if enabled else "🔕 Order DMs: **Disabled**")

    @commands.command(name="setorderpriority", help="Set an order priority: $setorderpriority <order_id> <Urgent|High|Normal>.")
    @commands.guild_only()
    async def set_order_priority(self, ctx, order_id: int, priority: str):
      await ensure_mod(ctx,"manage_channels")
      priority=priority.title()
      if priority not in {"Urgent","High","Normal"}:
        return await ctx.reply("Priority must be Urgent, High or Normal.")
      cur=database.db.execute("UPDATE shop_orders SET priority=? WHERE id=? AND guild_id=?",(priority,order_id,ctx.guild.id))
      database.db.commit()
      if not cur.rowcount:
        return await ctx.reply("Order not found.")
      await ctx.reply(f"⚑ Order **#{order_id}** priority set to **{priority}**.")

    @commands.command(name="orderfeedback", help="View feedback (`$orderfeedback <order_id>`) or submit a rating (`$orderfeedback <order_id> <1-5> <review>`).")
    @commands.guild_only()
    async def order_feedback_view(self, ctx, order_id: int, rating: Optional[int] = None, *, comment: str = ""):
      if rating is None:
        await ensure_mod(ctx,"manage_channels")
        row=database.db.execute("SELECT score,comment,customer_id,staff_id,created_at FROM order_feedback WHERE order_id=? AND guild_id=?",(order_id,ctx.guild.id)).fetchone()
        if not row:
          return await ctx.reply("No feedback recorded for that order.")
        score,saved_comment,customer,staff,created=row
        embed=discord.Embed(title=f"⭐ Feedback for Order #{order_id}",description=f"Rating: **{score}/5**\nComment: {saved_comment or 'No comment'}",colour=_theme_colour("accent_primary"))
        embed.add_field(name="Customer",value=f"<@{customer}>",inline=True)
        embed.add_field(name="Assigned staff",value=f"<@{staff}>" if staff else "Not recorded",inline=True)
        embed.timestamp=datetime.fromtimestamp(created,timezone.utc)
        return await ctx.reply(embed=embed)

      if rating < 1 or rating > 5:
        raise commands.BadArgument("Rating must be a number between 1 and 5.")
      order_row = database.db.execute(
        "SELECT customer_id, claimed_by, completed_by FROM shop_orders WHERE id=? AND guild_id=?",
        (order_id, ctx.guild.id),
      ).fetchone()
      if not order_row:
        return await ctx.reply(f"❌ Order **#ORD-{order_id:04d}** was not found in this server.")
      customer_id, claimed_by, completed_by = order_row
      if ctx.author.id != customer_id and not is_manager(ctx.author):
        return await ctx.reply("⛔ Only the customer who placed this order (or a manager) can submit feedback for it.")
      staff_id = completed_by or claimed_by
      clean_comment = (comment or "").strip()[:800]
      now_ts = time.time()
      database.db.execute(
        "INSERT INTO order_feedback(order_id,guild_id,customer_id,staff_id,score,comment,created_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(order_id) DO UPDATE SET score=excluded.score, comment=excluded.comment, staff_id=excluded.staff_id, created_at=excluded.created_at",
        (order_id, ctx.guild.id, customer_id, staff_id, int(rating), clean_comment, now_ts),
      )
      database.db.commit()

      alert_sent = False
      if int(rating) <= 2:
        alert_sent = await send_low_feedback_alert(
          ctx.guild,
          kind="order",
          ref_id=order_id,
          customer_id=customer_id,
          staff_id=staff_id,
          score=int(rating),
          comment=clean_comment,
        )

      embed = discord.Embed(
        title=f"⭐ Feedback Saved • #ORD-{order_id:04d}",
        description=f"Rating: **{'⭐' * int(rating)} ({int(rating)}/5)**\nComment: {clean_comment or 'No comment'}",
        colour=_theme_colour("danger" if int(rating) <= 2 else "success"),
        timestamp=datetime.fromtimestamp(now_ts, timezone.utc),
      )
      if int(rating) <= 2:
        embed.set_footer(
          text="Staff have been alerted to review this issue."
          if alert_sent
          else "Saved privately — set $setlogchannel staff #channel to enable alerts."
        )
      else:
        embed.set_footer(text="Thank you for your feedback on Nebula Shop!")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(name="orderlist", description="List recent shop orders.")
    @commands.guild_only()
    async def order_list(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      rows = database.db.execute(
        "SELECT id,customer_id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? ORDER BY id DESC LIMIT 100",
        (ctx.guild.id,),
      ).fetchall()
      if not rows:
        return await ctx.reply("There are no recorded shop orders yet.")
      view = OrderListPagerView(ctx, rows)
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @discord.app_commands.describe(order_id='The shop order number.')
    @commands.hybrid_command(name="orderstatus", description="Update a shop order status.")
    @commands.guild_only()
    async def order_status(self, ctx, order_id: int, *, status: str):
      await ensure_mod(ctx, "manage_channels")
      status=status.strip()[:40]
      row=database.db.execute("SELECT channel_id,message_id FROM shop_orders WHERE id=? AND guild_id=?",(order_id,ctx.guild.id)).fetchone()
      if not row:
        return await ctx.reply(f"Order **#{order_id}** was not found.")
      if status.strip().lower() == "completed":
        database.db.execute("UPDATE shop_orders SET status=?, completed_by=? WHERE id=?",
              (status, ctx.author.id, order_id))
      else:
        database.db.execute("UPDATE shop_orders SET status=? WHERE id=?",(status,order_id))
      database.db.commit()
      channel_id,message_id=row
      channel=bot.get_channel(channel_id)
      if channel and message_id:
        try:
          message=await channel.fetch_message(message_id)
          embed=message.embeds[0] if message.embeds else discord.Embed(title=f"🛒 Shop Order #{order_id}",colour=_theme_colour("accent_primary"))
          embed.set_footer(text=f"Nebula Shop • Order #{order_id} • {status}")
          await message.edit(embed=embed)
        except (discord.NotFound,discord.Forbidden,discord.HTTPException):
          pass
      await ctx.reply(f"✅ Order **#{order_id}** status updated to **{status}**.")

    @commands.hybrid_command(name="orderstats", description="Show shop order statistics.")
    @commands.guild_only()
    async def order_stats(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      rows = database.db.execute(
        "SELECT status,COUNT(*) FROM shop_orders WHERE guild_id=? GROUP BY status",
        (ctx.guild.id,)
      ).fetchall()
      counts = {str(status).lower(): count for status, count in rows}
      total = sum(counts.values())
      pending = sum(count for status, count in counts.items() if status in {"pending", "processing", "awaiting payment"})
      completed = counts.get("completed", 0)
      cancelled = counts.get("cancelled", 0)
      recent = database.db.execute(
        "SELECT id,item,status FROM shop_orders WHERE guild_id=? ORDER BY id DESC LIMIT 5",
        (ctx.guild.id,)
      ).fetchall()
      recent_text = "\n".join(f"**#{oid}** • {status} — {item[:65]}" for oid, item, status in recent) or "No orders yet."
      embed = discord.Embed(title="📊 Nebula Shop • Order Statistics", colour=_theme_colour("accent_primary"))
      embed.add_field(name="Total orders", value=f"**{total}**", inline=True)
      embed.add_field(name="Pending / processing", value=f"**{pending}**", inline=True)
      embed.add_field(name="Completed", value=f"**{completed}**", inline=True)
      embed.add_field(name="Cancelled", value=f"**{cancelled}**", inline=True)
      embed.add_field(name="Latest orders", value=recent_text[:1000], inline=False)
      embed.set_footer(text="Order counts only • budgets are customer estimates, not verified sales")
      await ctx.reply(embed=embed)

    @commands.hybrid_command(name="myorders", description="Show your shop order history.")
    @commands.guild_only()
    async def my_orders(self, ctx):
      rows = database.db.execute(
        "SELECT id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? AND customer_id=? ORDER BY id DESC LIMIT 100",
        (ctx.guild.id, ctx.author.id),
      ).fetchall()
      if not rows:
        return await ctx.reply("You don't have any recorded orders in this server.")
      view = MyOrdersPagerView(ctx, rows)
      sent = await ctx.reply(embed=view._build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())
      view.message = sent

    @commands.command(name="blacklist", help="Add a customer to the shop blacklist.")
    @commands.guild_only()
    async def shop_blacklist_add(self, ctx, member: discord.Member, *, reason: str):
      await ensure_mod(ctx, "manage_guild")
      if member.bot or member.id == ctx.guild.owner_id:
        return await ctx.reply("That member cannot be added to the shop blacklist.")
      database.db.execute(
        "INSERT INTO shop_blacklist (guild_id,user_id,reason,added_by,created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(guild_id,user_id) DO UPDATE SET reason=excluded.reason,added_by=excluded.added_by,created_at=excluded.created_at",
        (ctx.guild.id, member.id, reason[:500], ctx.author.id, time.time())
      )
      database.db.commit()
      await ctx.reply(f"⛔ {member.mention} added to the **shop blacklist**.\nReason: {reason[:500]}")

    @commands.command(name="unblacklist", help="Remove a customer from the shop blacklist.")
    @commands.guild_only()
    async def shop_blacklist_remove(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_guild")
      cur = database.db.execute("DELETE FROM shop_blacklist WHERE guild_id=? AND user_id=?",
               (ctx.guild.id, member.id))
      database.db.commit()
      await ctx.reply("✅ Removed from the shop blacklist." if cur.rowcount else "That member wasn't blacklisted.")

    @commands.command(name="blacklistcheck", help="Check whether a member is shop-blacklisted.")
    @commands.guild_only()
    async def shop_blacklist_check(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_channels")
      row = database.db.execute("SELECT reason,added_by,created_at FROM shop_blacklist WHERE guild_id=? AND user_id=?",
               (ctx.guild.id, member.id)).fetchone()
      if not row:
        return await ctx.reply(f"✅ {member.mention} isn't on the shop blacklist.")
      reason, added_by, created = row
      await ctx.reply(embed=discord.Embed(
        title="⛔ Shop Blacklist Record",
        description=f"**Member:** {member.mention}\n**Reason:** {reason}\n**Added by:** <@{added_by}>\n**Added:** <t:{int(created)}:F>",
        colour=_theme_colour("danger")
      ))

    @discord.app_commands.describe(order_id='The shop order number.', amount='The payment amount.', currency='The currency code, such as INR or USD.', method='The payment method label.')
    @commands.hybrid_command(name="paymentadd", description="Record a payment against an order.")
    @commands.guild_only()
    async def payment_add(self, ctx, order_id: int, amount: float, currency: str, method: str, *, reference: str = "Not provided"):
      await ensure_mod(ctx, "manage_guild")
      if not math.isfinite(amount) or amount <= 0 or amount > 100000000000:
        return await ctx.reply("Enter a valid positive payment amount.")
      if len(currency) > 8 or not currency.isalnum():
        return await ctx.reply("Currency must be a short code such as INR or USD.")
      if not 1 <= len(method) <= 40:
        return await ctx.reply("Payment method must be 1–40 characters.")
      order = database.db.execute(
        "SELECT customer_id,status FROM shop_orders WHERE guild_id=? AND id=?",
        (ctx.guild.id, order_id)
      ).fetchone()
      if not order:
        return await ctx.reply(f"Order **#{order_id}** wasn't found in this server.")
      cur = database.db.execute(
        "INSERT INTO shop_payments (guild_id,order_id,customer_id,amount,currency,method,reference,recorded_by,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (ctx.guild.id, order_id, order[0], amount, currency.upper(), method[:40], reference[:100], ctx.author.id, time.time())
      )
      database.db.commit()
      await ctx.reply(f"✅ Recorded payment **#{cur.lastrowid}** for order **#{order_id}**: **{amount:,.2f} {currency.upper()}** via **{method}**.\nThis is a staff-entered record, not automatic payment verification.")

    @commands.command(name="paymenthistory", help="Show payment records for an order.")
    @commands.guild_only()
    async def payment_history(self, ctx, order_id: int):
      await ensure_mod(ctx, "manage_channels")
      rows = database.db.execute(
        "SELECT id,amount,currency,method,reference,recorded_by,created_at FROM shop_payments "
        "WHERE guild_id=? AND order_id=? ORDER BY id DESC LIMIT 15",
        (ctx.guild.id, order_id)
      ).fetchall()
      if not rows:
        return await ctx.reply(f"No payment records found for order **#{order_id}**.")
      lines = [f"**Payment #{pid}** • **{amount:,.2f} {currency}** via {method}\n"
           f"Ref: {reference} • By <@{staff}> • <t:{int(created)}:R>"
           for pid,amount,currency,method,reference,staff,created in rows]
      await ctx.reply(embed=discord.Embed(title=f"💳 Payments • Order #{order_id}",
                        description="\n\n".join(lines)[:4000], colour=_theme_colour("success")))

    @commands.command(name="paymentremove", help="Remove an incorrect payment record.")
    @commands.guild_only()
    async def payment_remove(self, ctx, payment_id: int, *, reason: str):
      await ensure_mod(ctx, "manage_guild")
      cur = database.db.execute("DELETE FROM shop_payments WHERE guild_id=? AND id=?",
               (ctx.guild.id, payment_id))
      database.db.commit()
      if not cur.rowcount:
        return await ctx.reply("Payment record not found.")
      await ctx.reply(f"🗑️ Payment record **#{payment_id}** removed. Reason: {reason[:300]}")

    @commands.command(name="orderinfo", help="View a shop order's full details.")
    @commands.guild_only()
    async def order_info(self, ctx, order_id: int):
      await ensure_mod(ctx, "manage_channels")
      row=database.db.execute("SELECT customer_id,item,budget,status,created_at FROM shop_orders WHERE id=? AND guild_id=?",(order_id,ctx.guild.id)).fetchone()
      if not row:
        return await ctx.reply(f"Order **#{order_id}** was not found.")
      customer_id,item,budget,status,created=row
      member=ctx.guild.get_member(customer_id)
      embed=discord.Embed(title=f"🛒 Order #{order_id}",description=str(item or "Not provided")[:4000],colour=_theme_colour("accent_primary"))
      embed.add_field(name="Customer",value=member.mention if member else f"`{customer_id}`",inline=True)
      embed.add_field(name="Budget",value=str(budget or "Not provided")[:1000],inline=True)
      embed.add_field(name="Status",value=status,inline=True)
      embed.add_field(name="Submitted",value=f"<t:{int(created)}:F> (<t:{int(created)}:R>)",inline=False)
      await ctx.reply(embed=embed)

    @commands.command(name="ordercancel", help="Cancel a shop order.")
    @commands.guild_only()
    async def order_cancel(self, ctx, order_id: int, *, reason: str = "No reason provided"):
      await ensure_mod(ctx, "manage_channels")
      trimmed_reason = (reason or "No reason provided").strip()[:300]
      database.db.execute("UPDATE shop_orders SET cancel_reason=?, pending_transfer_to=NULL WHERE id=? AND guild_id=?", (trimmed_reason, order_id, ctx.guild.id))
      database.db.commit()
      await update_order_status(ctx,order_id,"Cancelled",f"cancelled. Reason: {trimmed_reason}")

    @discord.app_commands.describe(order_id='The shop order number (you may include #).')
    @commands.hybrid_command(name="orderdone", description="Mark a shop order as completed and offer a follow-up ticket.")
    @commands.guild_only()
    async def order_done(self, ctx, order_id: str):
      await ensure_mod(ctx, "manage_channels")
      try:
        order_id = int(str(order_id).strip().lstrip("#"))
        if order_id <= 0:
          raise ValueError
      except (TypeError, ValueError):
        return await ctx.reply("⚠️ Invalid order ID. Use `$orderdone 5` or `$orderdone #5`.")
      row = database.db.execute(
        "SELECT status,followup_state FROM shop_orders WHERE id=? AND guild_id=?",
        (order_id, ctx.guild.id)
      ).fetchone()
      if not row:
        return await ctx.reply(f"Order **#{order_id}** was not found.")
      if row[0] == "Completed":
        return await ctx.reply(f"Order **#{order_id}** is already marked completed.")
      await notify_order_completed(ctx, order_id)
      channel_row = database.db.execute(
        "SELECT channel_id,message_id FROM shop_orders WHERE id=? AND guild_id=?",
        (order_id, ctx.guild.id)
      ).fetchone()
      if channel_row:
        channel = bot.get_channel(channel_row[0])
        if channel and channel_row[1]:
          try:
            order_message = await channel.fetch_message(channel_row[1])
            if order_message.embeds:
              order_embed = order_message.embeds[0]
              order_embed.set_footer(text=f"Nebula Shop • Order #{order_id} • Completed")
              await order_message.edit(embed=order_embed)
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(name="customer", description="Show a customer's shop profile and order summary.")
    @commands.guild_only()
    async def customer_profile(self, ctx, member: discord.Member):
      """Show shop-order information for a member; staff only."""
      await ensure_mod(ctx, "manage_channels")

      rows = database.db.execute(
        "SELECT id,item,budget,status,created_at FROM shop_orders "
        "WHERE guild_id=? AND customer_id=? ORDER BY id DESC",
        (ctx.guild.id, member.id)
      ).fetchall()

      total = len(rows)
      status_counts = {}
      for _, _, _, status, _ in rows:
        key = str(status).strip().lower()
        status_counts[key] = status_counts.get(key, 0) + 1

      completed = status_counts.get("completed", 0)
      cancelled = status_counts.get("cancelled", 0)
      pending = sum(
        count for status, count in status_counts.items()
        if status in {"pending", "processing", "awaiting payment"}
      )

      embed = discord.Embed(
        title=f"👤 Customer Profile • {member}",
        colour=_theme_colour("accent_primary")
      )
      embed.set_thumbnail(url=member.display_avatar.url)
      embed.add_field(name="Customer", value=f"{member.mention}\n`{member.id}`", inline=False)
      embed.add_field(name="Total orders", value=f"**{total}**", inline=True)
      embed.add_field(name="Completed", value=f"**{completed}**", inline=True)
      embed.add_field(name="Pending", value=f"**{pending}**", inline=True)
      embed.add_field(name="Cancelled", value=f"**{cancelled}**", inline=True)

      recent = rows[:5]
      recent_text = "\n".join(
        f"**#{oid}** • **{status}** — {item[:70]} • {budget} • <t:{int(created)}:R>"
        for oid, item, budget, status, created in recent
      ) if recent else "No recorded orders."
      embed.add_field(name="Recent orders", value=recent_text[:1000], inline=False)
      embed.set_footer(text="Nebula Manager • Customer data from this server's order records")
      await ctx.reply(embed=embed)

    @commands.command(name="ordersearch", aliases=["orderhistory"], help="Search a customer’s order history.")
    @commands.guild_only()
    async def order_search(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_channels")
      rows=database.db.execute("SELECT id,item,budget,status,created_at FROM shop_orders WHERE guild_id=? AND customer_id=? ORDER BY id DESC LIMIT 15",(ctx.guild.id,member.id)).fetchall()
      if not rows:
        return await ctx.reply(f"No orders found for {member.mention}.")
      lines=[f"**#{oid}** • **{status}** — {item[:90]} • {budget} • <t:{int(created)}:R>" for oid,item,budget,status,created in rows]
      await ctx.reply(embed=discord.Embed(title=f"🔎 Orders for {member}",description="\n".join(lines)[:4000],colour=_theme_colour("accent_primary")))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ShopOrdersCog(bot))
