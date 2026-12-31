"""Ticket panels, channel management, transcripts, holds, alerts, and staff performance."""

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
    PREFIX, _is_ticket_staff_member, bot, ensure_main_owner, ensure_mod, is_manager,
    is_ticket_performance_staff, parse_duration, require_ticket_performance_access,
)

async def ticket_inactivity_worker():
  await bot.wait_until_ready()
  while not bot.is_closed():
    try:
      cutoff = time.time() - 24 * 60 * 60
      rows = database.db.execute(
        "SELECT channel_id,guild_id,last_activity FROM ticket_activity WHERE alerted=0 AND last_activity<=?",
        (cutoff,)
      ).fetchall()
      for channel_id, guild_id, last_activity in rows:
        guild = bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        ticket_exists = database.db.execute("SELECT 1 FROM tickets WHERE channel_id=?", (channel_id,)).fetchone()
        if not ticket_exists or (guild is not None and not isinstance(channel, discord.TextChannel)):
          for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
            database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (channel_id,))
          database.db.commit()
          continue
        if isinstance(channel, discord.TextChannel):
          ticket_row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (channel_id,)).fetchone()
          owner_id = ticket_row[0] if ticket_row else None
          staff_rows = database.db.execute("SELECT user_id FROM ticket_staff_activity WHERE channel_id=?", (channel_id,)).fetchall()
          staff_mentions = " ".join(f"<@{uid}>" for (uid,) in staff_rows)
          try:
            await channel.send(
              f"⏰ **Ticket inactivity alert**\n"
              f"<@{owner_id}> {staff_mentions}\n"
              "This ticket has been inactive for 24 hours. Do you still need help? "
              "Click **Keep Open** to continue, or **Close Ticket** to close it.",
              view=TicketInactivityView(channel_id),
              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
            )
          except discord.HTTPException:
            pass
          database.db.execute("UPDATE ticket_activity SET alerted=1 WHERE channel_id=?", (channel_id,))
          database.db.commit()
    except Exception as exc:
      print(f"[TICKET INACTIVITY WORKER ERROR] {type(exc).__name__}: {exc}")
    await asyncio.sleep(900)

async def resolve_ticket_category(guild, category_id):
  if not category_id:
    return None
  category = guild.get_channel(int(category_id))
  if category is None:
    category = await guild.fetch_channel(int(category_id))
  if not isinstance(category, discord.CategoryChannel):
    raise ValueError("The configured ID does not resolve to a category in this server.")
  return category

async def create_ticket_channel(interaction: discord.Interaction, kind: str):
  guild = interaction.guild
  if guild is None:
    return
  existing = database.db.execute(
    "SELECT channel_id FROM tickets WHERE guild_id=? AND owner_id=? ORDER BY channel_id DESC",
    (guild.id, interaction.user.id)
  ).fetchall()
  limit_row = database.db.execute("SELECT ticket_limit,limit_enabled FROM ticket_config WHERE guild_id=?", (guild.id,)).fetchone()
  limit_amount, limit_enabled = limit_row if limit_row else (1, 1)
  limit_amount = max(1, int(limit_amount or 1))
  active_channels = []
  stale_ids = []
  for (channel_id,) in existing:
    open_channel = guild.get_channel(channel_id)
    if open_channel:
      active_channels.append(open_channel)
    else:
      stale_ids.append(channel_id)
  for stale_id in stale_ids:
    for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
      database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (stale_id,))
  if stale_ids:
    database.db.commit()
  if limit_enabled and len(active_channels) >= limit_amount:
    return await interaction.response.send_message(
      f"You have reached your ticket limit (**{limit_amount}** open ticket(s)). Existing: {active_channels[0].mention}",
      ephemeral=True
    )
  category_id, ping_role_id, view_role_id, claim_role_id, welcome, colour = database.ticket_settings(guild.id)
  category_id = database.ticket_category_id(guild.id, kind)
  ticket_ping_ids = database.ticket_ping_role_ids(guild.id, kind)
  ticket_ping_roles = [guild.get_role(rid) for rid in ticket_ping_ids]
  ticket_ping_roles = [role for role in ticket_ping_roles if role is not None]
  category = guild.get_channel(category_id) if category_id else None
  overwrites = {
    guild.default_role: discord.PermissionOverwrite(view_channel=False),
    interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, read_message_history=True),
  }
  for role_obj in [guild.get_role(rid) for rid in (view_role_id, claim_role_id) if rid] + ticket_ping_roles:
    if role_obj:
      overwrites[role_obj] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
  safe_name = re.sub(r"[^a-z0-9-]", "-", interaction.user.name.lower())[:18]
  channel = await guild.create_text_channel(
    name=f"{kind}-{safe_name}", category=category, overwrites=overwrites,
    reason=f"{kind} ticket opened by {interaction.user}"
  )
  database.db.execute("INSERT OR REPLACE INTO tickets (channel_id,guild_id,owner_id,kind,claimed_by) VALUES (?,?,?,?,NULL)",
        (channel.id, guild.id, interaction.user.id, kind))
  database.db.execute("INSERT OR REPLACE INTO ticket_activity VALUES (?,?,?,0)",
        (channel.id, guild.id, time.time()))
  database.db.commit()
  try:
    embed_colour_int = int(colour, 16)
  except (TypeError, ValueError):
    embed_colour_int = NEBULA_TICKET_ACCENT_INT
  ticket_guidance = {
    "buy": "Please share the product/service you want, your budget, and any preferences. Our sales team will help you with availability and pricing.",
    "sell": "Please provide the item/service you are offering, your asking price, stock, and delivery details. Our team will review your offer.",
    "middleman": "Please keep both traders in this ticket and clearly explain the trade, items, and total value. Never proceed until the middleman confirms the process.",
    "support": "Please explain your issue clearly and include your order ID if you have one. Our support team will review it and guide you.",
  }
  ping = " ".join(role.mention for role in ticket_ping_roles)
  welcome_view = TicketControlView(
    order_ticket=False,
    title=f"📩 {kind.title()} Ticket — Welcome!",
    description=(
      f"Welcome {interaction.user.mention}! Your **{kind.title()}** ticket has been created.\n\n"
      f"{ticket_guidance.get(kind, 'A staff member will assist you shortly.')}\n\n"
      f"{welcome}\n\n"
      "**Please remember:**\n"
      "• Keep all discussion and proofs inside this ticket.\n"
      "• Do not spam ping staff.\n"
      "• Never share passwords or sensitive account information."
    ),
    footer="Nebula Shop • Safe & Trusted Trading",
    ping_text=f"{interaction.user.mention} {ping}".strip(),
    accent_colour=embed_colour_int,
  )
  await channel.send(
    view=welcome_view,
    allowed_mentions=discord.AllowedMentions(users=True, roles=ticket_ping_roles, everyone=False)
  )
  await interaction.response.send_message(f"Created your ticket: {channel.mention}", ephemeral=True)

class TicketRequestModal(discord.ui.Modal):
  def __init__(self, kind: str, other_trader_id: int | None = None, exchange_direction: str | None = None):
    titles = {
      "buy": "Buy Ticket Request",
      "sell": "Sell Ticket Request",
      "middleman": "Middleman Request",
      "support": "Support Request",
    }
    titles["exchange"] = "Exchange Request"
    fields = {
      "buy": (
        ("What do you want to buy?", "Product/service name and details", True, discord.TextStyle.paragraph, 900),
        ("Your budget", "Your maximum budget (e.g. ₹500 / $10)", True, discord.TextStyle.short, 100),
        ("Extra notes", "Preferred seller, warranty, deadline, etc.", False, discord.TextStyle.paragraph, 1000),
      ),
      "sell": (
        ("What are you selling?", "Product/service you are offering", True, discord.TextStyle.paragraph, 900),
        ("Your asking price", "Price and currency (e.g. ₹500 / $10)", True, discord.TextStyle.short, 100),
        ("Stock & delivery details", "Quantity, warranty, delivery method, proof, etc.", False, discord.TextStyle.paragraph, 1000),
      ),
      "middleman": (
        ("What are you giving?", "Describe the item, account, or payment you are giving", True, discord.TextStyle.paragraph, 900),
        ("What are you receiving?", "Describe what you expect to receive", True, discord.TextStyle.paragraph, 900),
        ("Extra notes", "Add any additional trade information", False, discord.TextStyle.paragraph, 1000),
      ),
      "support": (
        ("What do you need help with?", "Describe the issue you need staff to solve", True, discord.TextStyle.paragraph, 900),
        ("Order ID (if applicable)", "Enter your order ID or write N/A", False, discord.TextStyle.short, 100),
        ("Issue details", "What happened, and what have you tried so far?", True, discord.TextStyle.paragraph, 1000),
      ),
      "exchange": (
        ("Which asset/currency?", "e.g. USDT, BTC, INR", True, discord.TextStyle.short, 100),
        ("Amount", "Enter the amount and currency", True, discord.TextStyle.short, 100),
        ("Payment / wallet details", "Share non-sensitive payment or wallet details only", False, discord.TextStyle.paragraph, 1000),
      ),
    }
    super().__init__(title=titles.get(kind, "Ticket Request"), timeout=300)
    self.kind = kind
    self.other_trader_id = other_trader_id
    self.exchange_direction = exchange_direction
    definitions = fields.get(kind, fields["support"])
    if kind == "exchange" and exchange_direction == "Crypto → Crypto":
      definitions = (
        ("From crypto → To crypto", "e.g. BTC → USDT or ETH → SOL", True, discord.TextStyle.short, 100),
        ("Amount to exchange", "Enter the amount and source crypto (e.g. 0.05 BTC)", True, discord.TextStyle.short, 100),
        ("Network / wallet details", "Mention the required networks and non-sensitive wallet details only", False, discord.TextStyle.paragraph, 1000),
      )
    elif kind == "exchange" and exchange_direction == "Crypto → INR":
      definitions = (
        ("Which crypto are you selling?", "e.g. BTC, ETH, USDT", True, discord.TextStyle.short, 100),
        ("Amount to exchange", "Enter the crypto amount", True, discord.TextStyle.short, 100),
        ("Payout / bank details", "Share only the payout details needed by staff; never share passwords or private keys", False, discord.TextStyle.paragraph, 1000),
      )
    elif kind == "exchange" and exchange_direction == "INR → Crypto":
      definitions = (
        ("Which crypto do you want?", "e.g. BTC, ETH, USDT", True, discord.TextStyle.short, 100),
        ("INR amount", "Enter the amount in INR", True, discord.TextStyle.short, 100),
        ("Network / wallet details", "Provide the receiving network and public wallet address if needed", False, discord.TextStyle.paragraph, 1000),
      )
    self.item = discord.ui.TextInput(
      label=definitions[0][0], placeholder=definitions[0][1],
      required=definitions[0][2], style=definitions[0][3], max_length=definitions[0][4]
    )
    self.budget = discord.ui.TextInput(
      label=definitions[1][0], placeholder=definitions[1][1],
      required=definitions[1][2], style=definitions[1][3], max_length=definitions[1][4]
    )
    self.notes = discord.ui.TextInput(
      label=definitions[2][0], placeholder=definitions[2][1],
      required=definitions[2][2], style=definitions[2][3], max_length=definitions[2][4]
    )
    self.add_item(self.item)
    self.add_item(self.budget)
    self.add_item(self.notes)

  async def on_submit(self, interaction: discord.Interaction):
    try:
      await create_ticket_channel_from_form(
        interaction, self.kind, self.item.value, self.budget.value or "Not provided",
        ((f"Exchange direction: {self.exchange_direction}\n" if self.exchange_direction else "") + (self.notes.value or "None")),
        other_trader_id=self.other_trader_id
      )
    except Exception as exc:
      print(f"Ticket form submission failed ({self.kind}) for user {interaction.user.id}: {type(exc).__name__}: {exc}")
      try:
        if interaction.response.is_done():
          await interaction.followup.send(
            "❌ I couldn't create your ticket. Please try again or contact staff.",
            ephemeral=True
          )
        else:
          await interaction.response.send_message(
            "❌ I couldn't create your ticket. Please try again or contact staff.",
            ephemeral=True
          )
      except Exception as response_exc:
        print(f"Could not send ticket-form error response: {type(response_exc).__name__}: {response_exc}")

class TicketPanelView(discord.ui.View):
  def __init__(self, kinds):
    super().__init__(timeout=None)
    labels = {
      "buy": ("🛒 Buy", "Open a ticket to buy something"),
      "sell": ("📦 Sell", "Open a ticket to sell something"),
      "middleman": ("🤝 Middleman", "Open a ticket for a middleman trade"),
      "support": ("🎧 Support", "Get help with an order or issue"),
      "exchange": ("💱 Exchange", "Exchange INR and crypto, or swap one crypto for another")
    }
    options = [discord.SelectOption(label=labels[k][0], description=labels[k][1], value=k)
               for k in kinds if k in labels]
    if options:
      self.add_item(TicketTypeSelect(options))

class ExchangeDirectionView(discord.ui.View):
  """Dropdown for choosing an exchange direction before opening its request form."""
  def __init__(self):
    super().__init__(timeout=None)
    self.add_item(ExchangeDirectionSelect())

class ExchangeDirectionSelect(discord.ui.Select):
  def __init__(self):
    options = [
      discord.SelectOption(
        label="INR → Crypto",
        description="Exchange INR for cryptocurrency",
        emoji="💱",
        value="INR → Crypto"
      ),
      discord.SelectOption(
        label="Crypto → INR",
        description="Exchange cryptocurrency for INR",
        emoji="💰",
        value="Crypto → INR"
      ),
      discord.SelectOption(
        label="Crypto → Crypto",
        description="Swap one cryptocurrency for another",
        emoji="🔁",
        value="Crypto → Crypto"
      )
    ]
    super().__init__(
      placeholder="Choose your exchange",
      min_values=1,
      max_values=1,
      options=options,
      custom_id="nebula_exchange_direction_select"
    )

  async def callback(self, interaction: discord.Interaction):
    await interaction.response.send_modal(
      TicketRequestModal("exchange", exchange_direction=self.values[0])
    )

class TicketTypeSelect(discord.ui.Select):
  def __init__(self, options):
    super().__init__(placeholder="🎫 Select a ticket type", min_values=1, max_values=1,
                     options=options, custom_id="nebula_ticket_type_select")

  async def callback(self, interaction: discord.Interaction):
    kind = self.values[0]
    if kind == "middleman":
      await interaction.response.send_message(
        "Select the other trader from the member picker below.",
        view=MiddlemanTraderSelectView(), ephemeral=True
      )
      return
    if kind == "exchange":
      await interaction.response.send_message(
        "Select your exchange type.", view=ExchangeDirectionView(), ephemeral=True
      )
      return
    await interaction.response.send_modal(TicketRequestModal(kind))

class MiddlemanTraderSelectView(discord.ui.View):
  def __init__(self):
    super().__init__(timeout=180)
    self.add_item(MiddlemanTraderSelect())

class MiddlemanTraderSelect(discord.ui.UserSelect):
  def __init__(self):
    super().__init__(placeholder="Select the other trader", min_values=1, max_values=1,
                     custom_id="nebula_middleman_other_trader_select")

  async def callback(self, interaction: discord.Interaction):
    selected = self.values[0]
    if selected.id == interaction.user.id:
      return await interaction.response.send_message(
        "You cannot select yourself as the other trader. Please select the other person.", ephemeral=True
      )
    if selected.bot:
      return await interaction.response.send_message(
        "Please select a real server member, not a bot.", ephemeral=True
      )
    await interaction.response.send_modal(TicketRequestModal("middleman", selected.id))

async def create_ticket_channel_from_form(interaction, kind, item, budget, notes, other_trader_id=None):
  # Acknowledge the modal immediately; channel creation can take longer than
  # Discord's initial interaction response window.
  await interaction.response.defer(ephemeral=True, thinking=True)
  guild = interaction.guild
  if guild is None:
    return await interaction.followup.send("Tickets can only be opened in a server.", ephemeral=True)
  prefix_row = database.db.execute("SELECT prefix FROM guild_settings WHERE guild_id=?", (guild.id,)).fetchone()
  active_prefix = prefix_row[0] if prefix_row and prefix_row[0] else PREFIX

  existing = database.db.execute(
    "SELECT channel_id FROM tickets WHERE guild_id=? AND owner_id=? ORDER BY channel_id DESC",
    (guild.id, interaction.user.id)
  ).fetchall()
  limit_row = database.db.execute(
    "SELECT ticket_limit,limit_enabled FROM ticket_config WHERE guild_id=?", (guild.id,)
  ).fetchone()
  limit_amount, limit_enabled = limit_row if limit_row else (1, 1)
  limit_amount = max(1, int(limit_amount or 1))
  active = []
  stale_ids = []
  for (cid,) in existing:
    ch = guild.get_channel(cid)
    if ch:
      active.append(ch)
    else:
      stale_ids.append(cid)
  for stale_id in stale_ids:
    for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
      database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (stale_id,))
  if stale_ids:
    database.db.commit()
  if limit_enabled and len(active) >= limit_amount:
    return await interaction.followup.send(
      f"You have reached your ticket limit (**{limit_amount}** open ticket(s)). Existing: {active[0].mention}",
      ephemeral=True
    )

  category_id, ping_role_id, view_role_id, claim_role_id, welcome, colour = database.ticket_settings(guild.id)
  category_id = database.ticket_category_id(guild.id, kind)
  ticket_ping_ids = database.ticket_ping_role_ids(guild.id, kind)
  ticket_ping_roles = [guild.get_role(rid) for rid in ticket_ping_ids]
  ticket_ping_roles = [role for role in ticket_ping_roles if role is not None]
  try:
    category = await resolve_ticket_category(guild, category_id)
  except discord.Forbidden:
    return await interaction.followup.send(
      "❌ I can't access this ticket category. Give Nebula Manager **View Channel** and **Manage Channels** permissions on that category.",
      ephemeral=True
    )
  except (discord.NotFound, ValueError):
    return await interaction.followup.send(
      f"❌ The configured category for **{kind}** tickets is invalid or isn't a category. Fix it with `{active_prefix}ticketcategory {kind} <category ID>`.",
      ephemeral=True
    )
  except discord.HTTPException:
    return await interaction.followup.send(
      "❌ Discord couldn't check the configured ticket category. Please try again.",
      ephemeral=True
    )
  bot_member = guild.me or guild.get_member(bot.user.id)
  overwrites = {
    guild.default_role: discord.PermissionOverwrite(view_channel=False),
    interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
  }
  other_trader = guild.get_member(int(other_trader_id)) if other_trader_id else None
  if other_trader_id and kind == "middleman":
    other_trader_target = other_trader or discord.Object(id=int(other_trader_id))
    overwrites[other_trader_target] = discord.PermissionOverwrite(
      view_channel=True, send_messages=True, read_message_history=True
    )
  other_trader_mention = f"<@{int(other_trader_id)}>" if other_trader_id and kind == "middleman" else None
  if bot_member:
    overwrites[bot_member] = discord.PermissionOverwrite(
      view_channel=True, send_messages=True, embed_links=True, attach_files=True,
      manage_channels=True, read_message_history=True
    )
  for role in [guild.get_role(rid) for rid in (view_role_id, claim_role_id) if rid] + ticket_ping_roles:
    if role:
      overwrites[role] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True
      )

  safe_name = re.sub(r"[^a-z0-9-]", "-", interaction.user.name.lower())[:18] or "member"
  channel = await guild.create_text_channel(
    name=f"{kind}-{safe_name}", category=category, overwrites=overwrites,
    reason=f"{kind} ticket opened by {interaction.user}"
  )

  # Save the ticket record, but do not let a database hiccup prevent the
  # customer from receiving the welcome message in the channel just created.
  try:
    database.db.execute("INSERT OR REPLACE INTO tickets (channel_id,guild_id,owner_id,kind,claimed_by) VALUES (?,?,?,?,NULL)",
               (channel.id, guild.id, interaction.user.id, kind))
    database.db.execute("INSERT OR REPLACE INTO ticket_activity VALUES (?,?,?,0)",
               (channel.id, guild.id, time.time()))
    database.db.commit()
  except Exception as db_exc:
    print(f"Ticket database save failed for channel {channel.id}: {type(db_exc).__name__}: {db_exc}")

  ticket_guidance = {
    "buy": "**Purchase request**\nPlease list the product or service you are interested in, your preferred quantity, budget, and any relevant requirements. Our sales team will confirm availability, pricing, and the next steps before you proceed.",
    "sell": "**Seller enquiry**\nPlease describe the product or service you are offering, the available quantity, your asking price, and fulfilment details. Our team will review the information and contact you if further details are needed.",
    "middleman": "**Middleman request**\nPlease identify both traders and outline what each person is sending and receiving, including the agreed value. Keep both parties informed in this ticket and do not begin the transfer until the assigned middleman confirms the procedure.",
    "support": "**Support request**\nDescribe the issue and the steps leading up to it. Include your order ID or relevant reference, if available. Please provide clear evidence when requested and avoid sharing passwords or other sensitive credentials.",
    "exchange": "**Exchange request**\nPlease verify the exchange direction, amount, wallet/payment details and coin names carefully. Staff will review the request and confirm the terms in this ticket before any transaction proceeds.",
  }
  labels = {
    "buy": ("🛒 Product / Service", "💰 Budget", "📝 Extra Notes"),
    "sell": ("📦 Item / Service Offered", "🏷️ Asking Price", "📋 Stock & Delivery"),
    "middleman": ("🔄 What You Are Giving", "📦 What You Are Receiving", "📝 Extra Notes"),
    "support": ("🎧 Issue / Help Needed", "🧾 Order ID", "📝 Issue Details"),
    "exchange": ("💱 Exchange Type & Amount", "💳 Payment / Sending Coin", "📝 Wallet & Exchange Details"),
  }
  item_label, budget_label, notes_label = labels.get(kind, labels["support"])
  try:
    embed_colour_int = int(colour, 16)
  except (TypeError, ValueError):
    embed_colour_int = NEBULA_TICKET_ACCENT_INT

  created_timestamp = int(time.time())
  ticket_fields = [
    ("👤 Customer", interaction.user.mention),
    ("📋 Request", (item or "Not provided")[:250]),
    ("🕒 Created", f"<t:{created_timestamp}:R>"),
  ]
  if budget:
    ticket_fields.append((budget_label, str(budget)[:1024]))
  if notes:
    ticket_fields.append((notes_label, str(notes)[:1024]))
  if kind == "middleman" and other_trader_mention:
    ticket_fields.append(("🤝 Other Trader", other_trader_mention))
  if welcome:
    ticket_fields.append(("💬 Staff Message", welcome[:1024]))
  ticket_fields.append(("🛡️ Safety Reminder", "Do not share personal, password, or payment details in this ticket."))

  ping = " ".join(role.mention for role in ticket_ping_roles)
  trader_mention = f" {other_trader_mention}" if other_trader_mention else ""
  welcome_content = f"{interaction.user.mention}{trader_mention} {ping}".strip()
  allowed = discord.AllowedMentions(users=True, roles=ticket_ping_roles, everyone=False)
  welcome_card_view = TicketControlView(
    order_ticket=False,
    title=f"🎫 {kind.title()} Ticket",
    description=f"A new {kind} ticket has been created.  •  🟢 **Open · Unclaimed**",
    fields=ticket_fields,
    footer="Nebula Shop • Safe & Trusted Trading",
    ping_text=welcome_content,
    accent_colour=embed_colour_int,
  )
  # Send the unified Components V2 welcome + control card, keeping a readable
  # fallback if Discord ever rejects the rich layout payload.
  try:
    await channel.send(view=welcome_card_view, allowed_mentions=allowed)
  except Exception as welcome_exc:
    print(f"Ticket welcome card failed in channel {channel.id}: {type(welcome_exc).__name__}: {welcome_exc}")
    fallback = (
      f"Welcome {interaction.user.mention}! Your **{kind.title()}** ticket is open.\n\n"
      f"{ticket_guidance.get(kind, 'A staff member will assist you shortly.')}\n\n"
      f"**{item_label}:** {(item or 'Not provided')[:900]}\n"
      f"**{budget_label}:** {(budget or 'Not provided')[:200]}\n"
      f"**{notes_label}:** {(notes or 'None')[:900]}\n\n"
      "Please keep all discussion in this ticket and never share passwords or sensitive account information."
    )
    await channel.send(fallback, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
    try:
      await channel.send(view=TicketControlView())
    except Exception as view_exc:
      print(f"Ticket controls fallback failed in channel {channel.id}: {type(view_exc).__name__}: {view_exc}")

  try:
    await interaction.followup.send(f"✅ Ticket created: {channel.mention}", ephemeral=True)
  except Exception as response_exc:
    # The channel and welcome already exist; do not report creation failure.
    print(f"Ticket success response failed for channel {channel.id}: {type(response_exc).__name__}: {response_exc}")

class TicketAddMemberSelect(discord.ui.UserSelect):
  def __init__(self, channel: discord.TextChannel):
    self.ticket_channel = channel
    super().__init__(
      placeholder="Select a member to add",
      min_values=1,
      max_values=1,
      custom_id=f"nebula_ticket_add_member_select:{channel.id}"
    )

  async def callback(self, interaction: discord.Interaction):
    member = self.values[0]
    await interaction.response.defer(ephemeral=True)
    try:
      await self.ticket_channel.set_permissions(
        member,
        view_channel=True,
        send_messages=True,
        read_message_history=True
      )
    except discord.Forbidden:
      return await interaction.followup.send(
        "❌ I don't have permission to update this ticket's channel permissions.",
        ephemeral=True
      )
    except Exception as exc:
      print(f"Ticket Add Member failed in {self.ticket_channel.id}: {type(exc).__name__}: {exc}")
      return await interaction.followup.send(
        "❌ Couldn't add that member. Check bot permissions and try again.", ephemeral=True
      )

    success_embed = discord.Embed(
      title="👥 Member Added Successfully",
      description=(
        f"{member.mention} can now view and participate in "
        f"{self.ticket_channel.mention}."
      ),
      color=_theme_colour("success")
    )
    success_embed.add_field(name="Added member", value=member.mention, inline=True)
    success_embed.add_field(name="Added by", value=interaction.user.mention, inline=True)
    success_embed.set_footer(text="Nebula Shop • Ticket Access Updated")
    await interaction.followup.send(
      embed=success_embed,
      ephemeral=True,
      allowed_mentions=discord.AllowedMentions(users=True)
    )

    public_embed = discord.Embed(
      title="👥 New Member Added",
      description=(
        f"{member.mention} has been added to this ticket by "
        f"{interaction.user.mention}. They can now join the discussion."
      ),
      color=_theme_colour("accent_primary")
    )
    public_embed.set_footer(text="Nebula Shop • Ticket Update")
    try:
      await self.ticket_channel.send(
        embed=public_embed,
        allowed_mentions=discord.AllowedMentions(users=True)
      )
    except (discord.Forbidden, discord.HTTPException):
      pass

class TicketAddMemberView(discord.ui.View):
  def __init__(self, channel: discord.TextChannel):
    super().__init__(timeout=180)
    self.add_item(TicketAddMemberSelect(channel))

class TicketRenameModal(discord.ui.Modal):
  def __init__(self, channel: discord.TextChannel):
    super().__init__(title="Rename Ticket", timeout=180)
    self.ticket_channel = channel
    self.new_name = discord.ui.TextInput(
      label="New ticket name",
      placeholder="Enter a short channel name",
      min_length=2,
      max_length=90,
      required=True
    )
    self.add_item(self.new_name)

  async def on_submit(self, interaction: discord.Interaction):
    name = re.sub(r"[^a-zA-Z0-9_-]+", "-", self.new_name.value.strip()).strip("-").lower()
    if not name:
      return await interaction.response.send_message("Please enter a valid ticket name.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
      await self.ticket_channel.edit(name=name, reason=f"Ticket renamed by {interaction.user}")
      await interaction.followup.send(f"✅ Ticket renamed to **{name}**.", ephemeral=True)
    except discord.Forbidden:
      await interaction.followup.send("❌ I don't have permission to rename this channel.", ephemeral=True)
    except Exception as exc:
      print(f"Ticket rename failed in {self.ticket_channel.id}: {type(exc).__name__}: {exc}")
      await interaction.followup.send("❌ Couldn't rename this ticket. Check bot permissions and rate limits, then try again.", ephemeral=True)

def _extract_components_v2_text(message: object) -> str:
  """Recursively extract visible TextDisplay content from Discord Components V2 messages."""
  texts: list[str] = []

  def _walk(items):
    for item in items or ():
      if item is None:
        continue
      cls_name = type(item).__name__
      content = getattr(item, "content", None)
      if isinstance(content, str) and content.strip() and "TextDisplay" in cls_name:
        texts.append(content.strip())
      children = getattr(item, "children", None)
      if children:
        _walk(children)
      components = getattr(item, "components", None)
      if components:
        _walk(components)
      accessory = getattr(item, "accessory", None)
      if accessory is not None:
        _walk((accessory,))

  _walk(getattr(message, "components", ()) or ())
  return "\n".join(texts).strip()


def _resolve_mentions_for_summary(text: str, guild: Optional[discord.Guild]) -> str:
  """Replace raw <@id> mentions with readable member display names for AI ticket summaries."""
  if not text or guild is None:
    return text

  def _replace(match: re.Match) -> str:
    uid = int(match.group(1))
    member = guild.get_member(uid)
    if member is not None:
      return f"@{member.display_name}"
    return match.group(0)

  return re.sub(r"<@!?(\d+)>", _replace, text)


NEBULA_TICKET_ACCENT_INT = int(NEBULA_THEME["accent_primary"].lstrip("#"), 16)


class TicketControlView(discord.ui.LayoutView):
  """Components V2 Ticket Welcome Card and persistent staff/customer ticket controls."""

  def __init__(
    self,
    order_ticket: bool = False,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[list[tuple[str, str]]] = None,
    footer: Optional[str] = None,
    ping_text: Optional[str] = None,
    accent_colour: Optional[int] = None,
  ):
    super().__init__(timeout=None)
    self.order_ticket = bool(order_ticket)
    accent_int = NEBULA_TICKET_ACCENT_INT if accent_colour is None else int(accent_colour)

    clean_ping = str(ping_text or "").strip()
    if clean_ping:
      self.add_item(discord.ui.TextDisplay(clean_ping[:400]))

    children: list[discord.ui.Item] = []
    has_card_content = bool(title or description or fields)
    if has_card_content:
      header_parts = []
      if title:
        header_parts.append(f"## {title}")
      if description:
        header_parts.append(str(description))
      header_text = "\n".join(header_parts)
      footer_line = f"-# {str(footer)[:200]}" if footer else ""
      body_budget = max(200, 3850 - len(clean_ping) - len(header_text) - len(footer_line))
      if header_text:
        children.append(discord.ui.TextDisplay(header_text[:1800]))
      if fields:
        field_lines = [f"**{name}:** {val}" for name, val in fields if name or val]
        if field_lines:
          children.append(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
          children.append(discord.ui.TextDisplay("\n".join(field_lines)[:body_budget]))
      if footer_line:
        children.append(discord.ui.TextDisplay(footer_line))
      children.append(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))

    claim_btn = discord.ui.Button(label="Claim", style=discord.ButtonStyle.success, emoji="🙋", custom_id="nebula_ticket_claim")
    claim_btn.callback = self.claim
    ping_btn = discord.ui.Button(label="Ping Staff", style=discord.ButtonStyle.primary, emoji="🔔", custom_id="nebula_ticket_ping_staff")
    ping_btn.callback = self.ping_staff
    rename_btn = discord.ui.Button(label="Rename", style=discord.ButtonStyle.secondary, emoji="✏️", custom_id="nebula_ticket_rename")
    rename_btn.callback = self.rename

    row1_items: list[discord.ui.Item] = [claim_btn, ping_btn]
    if not self.order_ticket:
      add_member_btn = discord.ui.Button(label="Add Member", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="nebula_ticket_add_member")
      add_member_btn.callback = self.add_member
      row1_items.append(add_member_btn)
    row1_items.append(rename_btn)

    summary_btn = discord.ui.Button(label="Summary", style=discord.ButtonStyle.primary, emoji="📋", custom_id="nebula_ticket_summary")
    summary_btn.callback = self.summary
    lock_btn = discord.ui.Button(label="Lock / Unlock", style=discord.ButtonStyle.secondary, emoji="🔐", custom_id="nebula_ticket_lock_toggle")
    lock_btn.callback = self.lock_toggle
    close_btn = discord.ui.Button(label="Close", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="nebula_ticket_close")
    close_btn.callback = self.close

    children.append(discord.ui.ActionRow(*row1_items))
    children.append(discord.ui.ActionRow(summary_btn, lock_btn, close_btn))
    self.add_item(discord.ui.Container(*children, accent_colour=accent_int))

  async def claim(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT guild_id,owner_id,kind,claimed_by FROM tickets WHERE channel_id=?",
             (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    _, _, _, claimed_by = row
    _, _, _, claim_role_id, _, _ = database.ticket_settings(interaction.guild.id)
    permitted = interaction.user.guild_permissions.manage_channels or interaction.user.guild_permissions.administrator
    if claim_role_id and any(r.id == claim_role_id for r in interaction.user.roles):
      permitted = True
    if not permitted:
      return await interaction.response.send_message("You do not have the ticket claim role.", ephemeral=True)
    if claimed_by == interaction.user.id:
      return await interaction.response.send_message("🙋 You have already claimed this ticket.", ephemeral=True)
    if claimed_by and claimed_by != interaction.user.id:
      return await interaction.response.send_message(f"This ticket is already claimed by <@{claimed_by}>.", ephemeral=True)
    database.db.execute("UPDATE tickets SET claimed_by=? WHERE channel_id=?", (interaction.user.id, interaction.channel.id))
    database.record_ticket_performance(
      interaction.guild.id, interaction.channel.id, interaction.user.id,
      "claim", interaction.channel.created_at.timestamp()
    )
    database.db.commit()
    await interaction.response.send_message(f"🙋 Ticket claimed by {interaction.user.mention}.")

  async def ping_staff(self, interaction: discord.Interaction):
    try:
      # Acknowledge immediately to prevent Discord interaction timeouts.
      await interaction.response.defer(ephemeral=True, thinking=True)

      if interaction.guild is None or interaction.channel is None:
        return await interaction.followup.send(
          "This action is only available inside a server ticket.", ephemeral=True
        )

      row = database.db.execute(
        "SELECT guild_id,owner_id,kind FROM tickets WHERE channel_id=?",
        (interaction.channel.id,)
      ).fetchone()
      if not row:
        return await interaction.followup.send(
          "This ticket is not registered. Please contact a server administrator.",
          ephemeral=True
        )

      guild_id, owner_id, kind = row
      is_staff = (
        interaction.user.guild_permissions.manage_channels
        or interaction.user.guild_permissions.administrator
        or is_ticket_performance_staff(interaction.user)
      )
      if interaction.user.id != owner_id and not is_staff:
        return await interaction.followup.send(
          "Only the ticket creator or an authorized staff member can request assistance.",
          ephemeral=True
        )

      now = time.time()
      cooldown_row = database.db.execute(
        "SELECT last_ping FROM ticket_ping_cooldowns WHERE channel_id=?",
        (interaction.channel.id,)
      ).fetchone()
      last_used = cooldown_row[0] if cooldown_row else 0
      remaining = 60 - (now - last_used)
      if remaining > 0:
        return await interaction.followup.send(
          f"⏳ Staff was recently notified. You can request help again in **{int(remaining) + 1} seconds**.",
          ephemeral=True
        )

      order_staff = database.db.execute(
        "SELECT staff_id FROM order_ticket_staff WHERE channel_id=?",
        (interaction.channel.id,)
      ).fetchone()

      if order_staff and order_staff[0]:
        staff_id = int(order_staff[0])
        staff_member = interaction.guild.get_member(staff_id)
        staff_mention = staff_member.mention if staff_member else f"<@{staff_id}>"

        notice = discord.Embed(
          title="🔔 Customer Requested Assistance",
          description=(
            f"{interaction.user.mention} has requested help from the staff member "
            f"who completed this order. Please assist them in this ticket."
          ),
          color=_theme_colour("warning")
        )
        notice.add_field(name="Assigned staff", value=staff_mention, inline=True)
        notice.add_field(name="Requested by", value=interaction.user.mention, inline=True)
        notice.set_footer(text="Nebula Shop • Order Support")
        await interaction.channel.send(
          content=staff_mention,
          embed=notice,
          allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
      else:
        role_ids = database.ticket_ping_role_ids(guild_id, kind)
        roles = [
          role for rid in role_ids
          if (role := interaction.guild.get_role(int(rid))) is not None
        ]
        if not roles:
          return await interaction.followup.send(
            f"No staff ping role is configured for **{kind}** tickets. "
            "Please ask an administrator to configure the ticket ping role.",
            ephemeral=True
          )

        role_mentions = " ".join(role.mention for role in roles)
        notice = discord.Embed(
          title="🔔 Staff Assistance Requested",
          description=(
            f"{interaction.user.mention} has requested assistance. "
            "A staff member is requested to review this ticket and reply here."
          ),
          color=_theme_colour("warning")
        )
        notice.add_field(
          name="Ticket type", value=str(kind).replace("_", " ").title(), inline=True
        )
        notice.add_field(name="Requested by", value=interaction.user.mention, inline=True)
        notice.set_footer(text="Nebula Shop • Staff Notification")
        await interaction.channel.send(
          content=role_mentions,
          embed=notice,
          allowed_mentions=discord.AllowedMentions(roles=roles, users=True, everyone=False)
        )

      database.db.execute(
        "INSERT INTO ticket_ping_cooldowns(channel_id,last_ping) VALUES (?,?) "
        "ON CONFLICT(channel_id) DO UPDATE SET last_ping=excluded.last_ping",
        (interaction.channel.id, now)
      )
      database.db.commit()

      confirmation = discord.Embed(
        title="✅ Staff Notified",
        description=(
          "Your request has been sent successfully. A staff member has been notified "
          "and will assist you in this ticket."
        ),
        color=_theme_colour("success")
      )
      confirmation.set_footer(text="Nebula Shop • Ticket Support")
      await interaction.followup.send(embed=confirmation, ephemeral=True)

    except Exception as exc:
      print(
        f"[TICKET PING STAFF ERROR] channel={getattr(interaction.channel, 'id', 'unknown')} "
        f"user={interaction.user.id} error={type(exc).__name__}: {exc}"
      )
      try:
        await interaction.followup.send(
          "❌ I couldn't notify staff. Please try again or contact a server administrator.",
          ephemeral=True
        )
      except discord.HTTPException:
        pass

  async def add_member(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    if interaction.user.id != row[0] and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket owner or staff can add members.", ephemeral=True)
    prompt_embed = discord.Embed(
      title="👥 Add a Member to This Ticket",
      description=(
        "Select the Discord member you want to give access to. "
        "They will be able to view the ticket and send messages."
      ),
      color=_theme_colour("accent_primary")
    )
    prompt_embed.add_field(
      name="What happens next?",
      value="Choose one member from the selector below. The bot will confirm once access has been granted.",
      inline=False
    )
    prompt_embed.set_footer(text="Nebula Shop • Ticket Management")
    await interaction.response.send_message(
      embed=prompt_embed,
      view=TicketAddMemberView(interaction.channel),
      ephemeral=True
    )

  async def rename(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    if interaction.user.id != row[0] and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket owner or staff can rename this ticket.", ephemeral=True)
    await interaction.response.send_modal(TicketRenameModal(interaction.channel))

  async def summary(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT owner_id,kind,claimed_by FROM tickets WHERE channel_id=?", (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    owner_id, kind, claimed_by = row
    if interaction.user.id != owner_id and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket owner or staff can summarize this ticket.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
      msgs = [m async for m in interaction.channel.history(limit=40, oldest_first=True)]
      transcript_lines = []
      for m in msgs:
        raw_text = (m.content or "").strip()
        if not raw_text:
          raw_text = _extract_components_v2_text(m)
        if raw_text:
          resolved = _resolve_mentions_for_summary(raw_text, interaction.guild)
          speaker = "Bot Notice" if getattr(m.author, "bot", False) else m.author.display_name
          transcript_lines.append(f"{speaker}: {resolved[:300]}")
      if not transcript_lines:
        return await interaction.followup.send("No text messages found to summarize yet.", ephemeral=True)
      owner_member = interaction.guild.get_member(owner_id) if interaction.guild else None
      owner_label = owner_member.display_name if owner_member else f"User {owner_id}"
      claimer_member = interaction.guild.get_member(claimed_by) if (interaction.guild and claimed_by) else None
      claimer_label = claimer_member.display_name if claimer_member else (f"User {claimed_by}" if claimed_by else "Unclaimed")
      from cogs.ai_assistant import TicketAISummaryLayoutView, _generate_ai_writer_text
      summary_text = await _generate_ai_writer_text(
        interaction.guild,
        (
          f"Ticket metadata — Channel: #{getattr(interaction.channel, 'name', 'ticket')} | "
          f"Type: {kind} | Customer: {owner_label} | Claimed by: {claimer_label}\n\n"
          "Messages:\n" + "\n".join(transcript_lines[-35:])
        ),
        (
          "Summarize this Discord support/shop ticket concisely in 3-5 bullet points for staff joining late. "
          "Use the authoritative Ticket metadata above for Customer and Claimed by—never attribute a 'Bot Notice' claim message to the bot itself. "
          "Do not invent facts or prices."
        ),
        max_tokens=300,
      )
      summary_view = TicketAISummaryLayoutView(
        channel_name=getattr(interaction.channel, "name", "ticket"),
        summary_text=summary_text,
        kind=str(kind),
        channel_id=interaction.channel.id,
      )
      await interaction.followup.send(view=summary_view, ephemeral=True)
    except Exception as exc:
      from cogs.ai_assistant import _sanitize_ai_error_text
      await interaction.followup.send(f"⚠️ Couldn't summarize this ticket right now: `{_sanitize_ai_error_text(str(exc), max_len=200)}`", ephemeral=True)

  async def lock_toggle(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    if not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only authorized staff can lock or unlock this ticket.", ephemeral=True)
    owner = interaction.guild.get_member(row[0])
    if owner is None:
      return await interaction.response.send_message("Ticket owner is no longer in this server.", ephemeral=True)
    overwrite = interaction.channel.overwrites_for(owner)
    new_send = True if overwrite.send_messages is False else False
    overwrite.send_messages = new_send
    overwrite.view_channel = True
    try:
      await interaction.channel.set_permissions(owner, overwrite=overwrite)
      state_label = "unlocked" if new_send else "locked"
      await interaction.response.send_message(f"🔐 Ticket **{state_label}** for {owner.mention} by {interaction.user.mention}.")
    except discord.HTTPException:
      await interaction.response.send_message("⚠️ Couldn't update ticket permissions.", ephemeral=True)

  async def close(self, interaction: discord.Interaction):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (interaction.channel.id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This is not a registered ticket.", ephemeral=True)
    if interaction.user.id != row[0] and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket owner or staff can close it.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    started = await start_ticket_closure(interaction.channel, interaction.user)
    if started:
      await interaction.followup.send("⏳ Ticket closure started. You have **5 seconds** to cancel it.", ephemeral=True)
    else:
      await interaction.followup.send("⏳ This ticket is already in the closing countdown.", ephemeral=True)

async def build_ticket_transcript(channel, ticket_meta=None):
  messages = [message async for message in channel.history(limit=None, oldest_first=True)]
  ticket_meta = ticket_meta or {}
  counts = {}
  attachment_count = 0
  embed_count = 0
  for message in messages:
    if not message.author.bot:
      counts[message.author.id] = counts.get(message.author.id, 0) + 1
    attachment_count += len(message.attachments)
    embed_count += len(message.embeds)

  claimed_by = ticket_meta.get("claimed_by")
  creator_id = ticket_meta.get("owner_id")
  kind = str(ticket_meta.get("kind") or "Unknown").replace("_", " ").title()
  closed_by = ticket_meta.get("closed_by")
  exported_by = ticket_meta.get("exported_by")
  status_line_html = (
    f" · Exported by: {html.escape(str(exported_by))} (Ticket Open)"
    if exported_by and not closed_by
    else f" · Closed by: {html.escape(str(closed_by or 'Unknown'))}"
  )
  status_line_txt = (
    f"Exported by: {exported_by} (Ticket Open)"
    if exported_by and not closed_by
    else f"Closed by: {closed_by or 'Unknown'}"
  )
  created_at = channel.created_at
  exported_at = discord.utils.utcnow()
  duration_seconds = max(0, int((exported_at - created_at).total_seconds()))
  duration_text = (f"{duration_seconds // 86400}d {(duration_seconds % 86400) // 3600}h "
                   f"{(duration_seconds % 3600) // 60}m" if duration_seconds >= 86400 else
                   f"{duration_seconds // 3600}h {(duration_seconds % 3600) // 60}m "
                   f"{duration_seconds % 60}s" if duration_seconds >= 3600 else
                   f"{duration_seconds // 60}m {duration_seconds % 60}s")
  max_count = max(counts.values()) if counts else 1
  viz_tokens = ("var(--accent-primary)", "var(--accent-vibrant)", "var(--accent-lavender)", "var(--accent-indigo)", "var(--accent-magenta)")
  summary_rows = []
  for idx_u, (uid, count) in enumerate(sorted(counts.items(), key=lambda item: item[1], reverse=True)):
    pct = max(6, int((count / max_count) * 100))
    bar_color = viz_tokens[idx_u % len(viz_tokens)]
    summary_rows.append(
      "<li class='participant-row'>"
      f"<div class='participant-head'><strong>{html.escape(str(channel.guild.get_member(uid) or uid))}</strong>"
      f"<span class='badge'>ID {uid}</span><span class='count-pill'>{count} msg(s)</span></div>"
      f"<div class='bar-track'><div class='bar-fill' style='width:{pct}%;background:{bar_color}'></div></div>"
      "</li>"
    )
  summary_html = "".join(summary_rows) or "<li class='muted-note'>No member messages recorded</li>"
  rows = []
  for message in messages:
    timestamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    v2_text = _extract_components_v2_text(message)
    content = html.escape(message.content or "")
    if not content and message.attachments:
      content = "[Attachment]"
    if not content and message.embeds:
      content = "[Embedded content]"
    if not content and v2_text:
      content = "[Card content below]"
    attachment_html = " ".join(
      f'<a class="attachment-pill" href="{html.escape(a.url, quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(a.filename)}</a>'
      for a in message.attachments
    )
    embed_text = ""
    for item in message.embeds:
      bits = [html.escape(item.title or ""), html.escape(item.description or "")]
      embed_text += "<aside>" + "<br>".join(bit for bit in bits if bit) + "</aside>"
    if v2_text:
      embed_text += "<aside>" + html.escape(v2_text).replace("\n", "<br>") + "</aside>"
    rows.append(
      f"<article class='msg-card'><header><strong class='author-name'>{html.escape(str(message.author))}</strong> "
      f"<span class='badge'>ID: {message.author.id}</span><time>{timestamp}</time></header>"
      f"<p>{content.replace(chr(10), '<br>')}</p><div class='attachments'>{attachment_html}</div>{embed_text}</article>"
    )
  safe_name = html.escape(channel.name)
  css_vars = (
    f":root{{--bg-obsidian:{NEBULA_THEME['bg_obsidian']};--bg-midnight:{NEBULA_THEME['bg_midnight']};"
    f"--surface-card:{NEBULA_THEME['surface_card']};--surface-elevated:{NEBULA_THEME['surface_elevated']};"
    f"--border-violet:{NEBULA_THEME['border_violet']};--border-violet-hover:{NEBULA_THEME['border_violet_hover']};"
    f"--glow-violet:{NEBULA_THEME['glow_violet']};--accent-primary:{NEBULA_THEME['accent_primary']};"
    f"--accent-vibrant:{NEBULA_THEME['accent_vibrant']};--accent-lavender:{NEBULA_THEME['accent_lavender']};"
    f"--accent-indigo:{NEBULA_THEME['accent_indigo']};--accent-magenta:{NEBULA_THEME['accent_magenta']};"
    f"--text-primary:{NEBULA_THEME['text_primary']};--text-secondary:{NEBULA_THEME['text_secondary']};"
    f"--success:{NEBULA_THEME['success']};}}"
  )
  page = (
    "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
    f"<title>Nebula Transcript • #{safe_name}</title><style>{css_vars}"
    "*{box-sizing:border-box}"
    "html{scroll-behavior:smooth;background:var(--bg-obsidian);color:var(--text-primary)}"
    "body{margin:0;font:14px/1.6 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;"
    "background:radial-gradient(900px 520px at 85% -10%,rgba(168,85,247,.16),transparent 65%),"
    "radial-gradient(700px 460px at 10% 100%,rgba(99,102,241,.14),transparent 65%),"
    "linear-gradient(180deg,var(--bg-obsidian) 0%,var(--bg-midnight) 100%);min-height:100vh;color:var(--text-primary)}"
    "::-webkit-scrollbar{width:8px}::-webkit-scrollbar-track{background:var(--bg-obsidian)}"
    "::-webkit-scrollbar-thumb{background:var(--accent-primary);border-radius:99px}"
    ".topbar{position:sticky;top:0;z-index:20;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;"
    "padding:12px 24px;background:rgba(11,8,18,.82);backdrop-filter:blur(16px);border-bottom:1px solid var(--border-violet)}"
    ".brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px;letter-spacing:.02em;color:var(--text-primary)}"
    ".brand-pill{padding:3px 10px;border-radius:999px;background:rgba(139,92,246,.2);border:1px solid var(--border-violet);color:var(--accent-lavender);font-size:12px}"
    ".nav-actions{display:flex;flex-wrap:wrap;align-items:center;gap:10px}"
    ".search-input{padding:8px 14px;border-radius:10px;border:1px solid var(--border-violet);background:var(--surface-card);"
    "color:var(--text-primary);font-size:13px;min-width:210px;outline:none;transition:border-color .18s ease,box-shadow .18s ease}"
    ".search-input::placeholder{color:var(--text-secondary)}"
    ".search-input:focus{border-color:var(--accent-vibrant);box-shadow:0 0 0 3px var(--glow-violet)}"
    ".nav-btn{padding:7px 13px;border-radius:10px;border:1px solid var(--border-violet);background:var(--surface-card);"
    "color:var(--text-primary);text-decoration:none;font-size:13px;font-weight:600;transition:all .18s ease}"
    ".nav-btn:hover,.nav-btn:focus-visible{border-color:var(--border-violet-hover);background:var(--surface-elevated);box-shadow:0 0 16px var(--glow-violet);color:var(--accent-lavender);outline:none}"
    ".nav-btn.primary{background:linear-gradient(135deg,var(--accent-primary),var(--accent-vibrant));border-color:transparent;color:var(--text-primary)}"
    ".nav-btn.primary:hover{box-shadow:0 0 22px rgba(168,85,247,.5);transform:translateY(-1px)}"
    ".container{max-width:1080px;margin:0 auto;padding:24px}"
    ".card{background:rgba(27,20,44,.84);backdrop-filter:blur(14px);border:1px solid var(--border-violet);border-radius:16px;"
    "padding:22px;margin-bottom:20px;box-shadow:0 8px 30px rgba(0,0,0,.35),0 0 24px rgba(139,92,246,.08);transition:border-color .2s ease,box-shadow .2s ease}"
    ".card:hover{border-color:var(--border-violet-hover);box-shadow:0 10px 34px rgba(0,0,0,.45),0 0 28px var(--glow-violet)}"
    "h1{margin:0 0 6px;font-size:22px;color:var(--text-primary)}h2{margin:0 0 12px;font-size:17px;color:var(--accent-lavender)}"
    "h3{margin:18px 0 10px;font-size:14px;text-transform:uppercase;letter-spacing:.06em;color:var(--accent-lavender)}"
    ".meta-line{margin:6px 0;color:var(--text-secondary)}.meta-line strong{color:var(--text-primary)}"
    ".status-badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;"
    "background:rgba(46,204,113,.15);border:1px solid rgba(46,204,113,.45);color:var(--success);margin-left:8px}"
    ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:16px 0}"
    ".stat{background:var(--surface-elevated);border:1px solid var(--border-violet);padding:14px 16px;border-radius:12px;transition:transform .18s ease,border-color .18s ease}"
    ".stat:hover{transform:translateY(-2px);border-color:var(--border-violet-hover)}"
    ".stat b{font-size:20px;color:var(--accent-lavender);display:block;margin-bottom:2px}.stat span{font-size:12px;color:var(--text-secondary)}"
    ".participants{list-style:none;padding:0;margin:0;display:grid;gap:10px}"
    ".participant-row{background:var(--surface-elevated);border:1px solid var(--border-violet);border-radius:10px;padding:10px 14px}"
    ".participant-head{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:6px}"
    ".count-pill{margin-left:auto;font-size:12px;font-weight:600;color:var(--accent-lavender)}"
    ".bar-track{height:6px;width:100%;border-radius:999px;background:var(--bg-obsidian);overflow:hidden}"
    ".bar-fill{height:100%;border-radius:999px}"
    ".msg-card{padding:16px;margin:12px 0;background:rgba(27,20,44,.78);backdrop-filter:blur(10px);border:1px solid var(--border-violet);"
    "border-radius:14px;overflow-wrap:anywhere;transition:border-color .18s ease,box-shadow .18s ease,background .18s ease}"
    ".msg-card:hover{background:var(--surface-card);border-color:var(--border-violet-hover);box-shadow:0 0 20px var(--glow-violet)}"
    "header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;border-bottom:1px solid var(--border-violet);padding-bottom:10px;margin-bottom:10px}"
    ".author-name{color:var(--text-primary);font-weight:700}"
    ".badge{padding:2px 8px;border-radius:999px;font-size:11px;background:rgba(139,92,246,.16);border:1px solid var(--border-violet);color:var(--accent-lavender)}"
    "time{color:var(--text-secondary);margin-left:auto;font-size:12px}"
    "p{margin:0;white-space:normal;color:var(--text-primary)}"
    ".attachments{margin-top:8px;display:flex;flex-wrap:wrap;gap:8px}"
    ".attachment-pill{display:inline-block;padding:5px 11px;border-radius:8px;background:var(--surface-elevated);border:1px solid var(--border-violet);"
    "color:var(--accent-lavender);text-decoration:none;font-size:12px;transition:all .18s ease}"
    ".attachment-pill:hover,.attachment-pill:focus-visible{border-color:var(--border-violet-hover);box-shadow:0 0 12px var(--glow-violet);color:var(--text-primary);outline:none}"
    "aside{border-left:3px solid var(--accent-vibrant);background:rgba(36,27,59,.75);border-radius:0 10px 10px 0;padding:10px 12px;margin-top:10px;color:var(--text-primary)}"
    ".muted-note{color:var(--text-secondary)}"
    "@media(max-width:640px){.container{padding:14px}.topbar{padding:10px 14px}.search-input{width:100%}time{margin-left:0}}"
    "@media(prefers-reduced-motion:reduce){*,*::before,*::after{transition:none!important;scroll-behavior:auto!important}}"
    "</style></head><body>"
    "<nav class='topbar'><div class='brand'><span>🌌 Nebula Manager</span><span class='brand-pill'>#" + safe_name + "</span></div>"
    "<div class='nav-actions'><input id='q' class='search-input' type='search' placeholder='Filter messages…' aria-label='Filter transcript messages'>"
    "<a class='nav-btn' href='#summary'>Summary</a><a class='nav-btn primary' href='#messages'>Messages</a></div></nav>"
    "<main class='container'>"
    "<section class='card'><h1>Ticket Transcript <span class='status-badge'>Archived</span></h1>"
    f"<p class='meta-line'><strong>Channel:</strong> #{safe_name} &nbsp;•&nbsp; <strong>Ticket ID:</strong> {channel.id} &nbsp;•&nbsp; <strong>Category:</strong> {html.escape(kind)}</p></section>"
    f"<section id='summary' class='card'><h2>Ticket Summary</h2>"
    f"<p class='meta-line'><strong>Creator:</strong> {html.escape(str(creator_id or 'Unknown'))} &nbsp;•&nbsp; <strong>Claimed by:</strong> {html.escape(str(claimed_by or 'Not claimed'))}{status_line_html}</p>"
    f"<p class='meta-line'><strong>Created:</strong> {created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} &nbsp;•&nbsp; <strong>Exported:</strong> {exported_at.strftime('%Y-%m-%d %H:%M:%S UTC')}</p>"
    f"<div class='grid'><div class='stat'><b>{len(messages)}</b><span>Total messages</span></div><div class='stat'><b>{len(counts)}</b><span>Participants</span></div>"
    f"<div class='stat'><b>{duration_text}</b><span>Ticket duration</span></div><div class='stat'><b>{attachment_count}</b><span>Attachments</span></div></div>"
    f"<h3>Participant Breakdown</h3><ul class='participants'>{summary_html}</ul></section>"
    f"<section id='messages'>{''.join(rows)}</section></main>"
    "<script>(function(){var i=document.getElementById('q');if(!i)return;i.addEventListener('input',function(){var q=i.value.toLowerCase();document.querySelectorAll('.msg-card').forEach(function(c){c.style.display=!q||c.textContent.toLowerCase().indexOf(q)!==-1?'':'none';});});})();</script>"
    "</body></html>"
  )
  # Also create a plain-text copy so staff and ticket creators can read it
  # without opening a browser. Keep the HTML export unchanged.
  text_lines = [
    "NEBULA MANAGER - TICKET TRANSCRIPT",
    "=" * 48,
    f"Ticket: #{channel.name}",
    f"Ticket ID: {channel.id}",
    f"Category: {kind}",
    f"Creator ID: {creator_id or 'Unknown'}",
    f"Claimed by: {claimed_by or 'Not claimed'}",
    status_line_txt,
    f"Created: {created_at.strftime('%Y-%m-%d %H:%M:%S UTC')}",
    f"Exported: {exported_at.strftime('%Y-%m-%d %H:%M:%S UTC')}",
    f"Duration: {duration_text}",
    f"Total messages: {len(messages)}",
    f"Participants: {len(counts)}",
    f"Attachments: {attachment_count}",
    "",
    "MESSAGE COUNTS",
    "-" * 48,
  ]
  for uid, count in sorted(counts.items(), key=lambda item: item[1], reverse=True):
    member = channel.guild.get_member(uid)
    text_lines.append(f"{member or 'Unknown user'} (ID: {uid}): {count} message(s)")
  text_lines.extend(["", "CONVERSATION", "=" * 48, ""])
  for message in messages:
    timestamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    v2_text = _extract_components_v2_text(message)
    text_lines.append(f"[{timestamp}] {message.author} (ID: {message.author.id})")
    text_lines.append(
      message.content
      or (v2_text if v2_text else None)
      or ("[Attachment]" if message.attachments else "[Embedded content]" if message.embeds else "[No text content]")
    )
    if message.content and v2_text:
      text_lines.append(v2_text)
    for attachment in message.attachments:
      text_lines.append(f"Attachment: {attachment.filename} - {attachment.url}")
    for item in message.embeds:
      if item.title:
        text_lines.append(f"Embed title: {item.title}")
      if item.description:
        text_lines.append(f"Embed description: {item.description}")
    text_lines.append("-" * 48)
  text_lines.extend(["", "END OF TRANSCRIPT"])
  text_transcript = io.BytesIO("\n".join(text_lines).encode("utf-8"))

  stats = {
    "participants": len(counts), "attachments": attachment_count, "embeds": embed_count,
    "duration": duration_text, "created_at": created_at, "exported_at": exported_at,
  }
  return io.BytesIO(page.encode("utf-8")), len(messages), counts, stats, text_transcript

async def _prepare_transcript_payload(channel, ticket_meta=None):
  """Generate HTML and TXT transcript bytes clamped to Discord upload size limits."""
  transcript, total_message_count, message_counts, transcript_stats, text_transcript = await build_ticket_transcript(
    channel, ticket_meta
  )
  max_file_bytes = 7_500_000
  transcript_bytes = transcript.getvalue()
  if len(transcript_bytes) > max_file_bytes:
    transcript_bytes = (
      transcript_bytes[:max_file_bytes]
      + b"\n<!-- Transcript truncated to fit Discord upload size limits -->\n</body></html>"
    )
  text_transcript_bytes = text_transcript.getvalue()
  if len(text_transcript_bytes) > max_file_bytes:
    text_transcript_bytes = (
      text_transcript_bytes[:max_file_bytes]
      + b"\n\n[Transcript truncated to stay within Discord upload size limits.]\n"
    )
  return transcript_bytes, text_transcript_bytes, total_message_count, message_counts, transcript_stats

pending_ticket_closures = {}  # channel_id -> asyncio.Task

class TicketCloseCountdownView(discord.ui.View):
  def __init__(self, channel_id):
    super().__init__(timeout=8)
    self.channel_id = int(channel_id)

  @discord.ui.button(label="Cancel Closing", style=discord.ButtonStyle.secondary, emoji="↩️")
  async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (self.channel_id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This ticket is already closed.", ephemeral=True)
    if interaction.user.id != row[0] and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket creator or staff can cancel closing.", ephemeral=True)
    task = pending_ticket_closures.get(self.channel_id)
    if not task or task.done():
      return await interaction.response.send_message("There is no active closing process to cancel.", ephemeral=True)
    task.cancel()
    await interaction.response.send_message("✅ Ticket closing cancelled. The ticket remains open.", ephemeral=True)

async def start_ticket_closure(channel, actor):
  """Announce closure, allow a 5-second cancel window, then save and deliver transcripts."""
  if channel.id in pending_ticket_closures and not pending_ticket_closures[channel.id].done():
    return False
  status = await channel.send(
    embed=discord.Embed(
      title="🔒 Ticket Closing Started",
      description=(
        f"Closing will begin in **5 seconds**.\n"
        "The bot will collect the ticket messages and create both HTML and easy-to-read TXT transcripts.\n"
        "Use the button below or `$cancelclose` to stop the process."
      ),
      colour=_theme_colour("warning"),
      timestamp=discord.utils.utcnow()
    ),
    view=TicketCloseCountdownView(channel.id)
  )

  async def runner():
    try:
      await asyncio.sleep(5)
      try:
        await status.edit(embed=discord.Embed(
          title="📄 Creating Ticket Transcript",
          description="The closing countdown has finished. I'm collecting messages and delivering both HTML and TXT transcripts to the log channel and ticket creator's DM.",
          colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow()
        ), view=None)
      except discord.HTTPException:
        pass
      await close_ticket_channel(channel, actor)
    except asyncio.CancelledError:
      try:
        await status.edit(embed=discord.Embed(
          title="✅ Ticket Closing Cancelled",
          description="The ticket is still open. No transcript was created and no messages were deleted.",
          colour=_theme_colour("success"), timestamp=discord.utils.utcnow()
        ), view=None)
      except discord.HTTPException:
        pass
      raise
    except Exception as exc:
      print(f"[TICKET CLOSE ERROR] channel={channel.id}: {type(exc).__name__}: {exc}")
      try:
        await status.edit(embed=discord.Embed(
          title="❌ Ticket Closing Failed",
          description=f"I couldn't finish closing this ticket. It should remain open. Error: `{type(exc).__name__}`. Please contact an administrator.",
          colour=_theme_colour("danger"), timestamp=discord.utils.utcnow()
        ), view=None)
      except discord.HTTPException:
        pass
    finally:
      pending_ticket_closures.pop(channel.id, None)

  task = asyncio.create_task(runner())
  pending_ticket_closures[channel.id] = task
  return True

async def close_ticket_channel(channel, actor):
  row = database.db.execute("SELECT guild_id,owner_id,kind,claimed_by FROM tickets WHERE channel_id=?", (channel.id,)).fetchone()
  if not row:
    return False
  guild_id, owner_id, kind, claimed_by = row
  closing_staff_id = None
  if isinstance(actor, discord.Member) and is_ticket_performance_staff(actor):
    closing_staff_id = actor.id
  elif claimed_by:
    closing_staff_id = int(claimed_by)

  closed_at = discord.utils.utcnow()
  transcript_bytes, text_transcript_bytes, total_message_count, message_counts, transcript_stats = await _prepare_transcript_payload(
    channel,
    {"owner_id": owner_id, "claimed_by": claimed_by, "kind": kind, "closed_by": actor.id},
  )
  # Save a local auto-transcript archive on disk (keeping last 50 ticket pairs).
  try:
    tx_dir = Path(database.DB_PATH).resolve().parent / ".nebula_transcripts"
    tx_dir.mkdir(parents=True, exist_ok=True)
    stamp = closed_at.strftime("%Y%m%d-%H%M%S")
    (tx_dir / f"ticket-{channel.id}-{stamp}.html").write_bytes(transcript_bytes)
    (tx_dir / f"ticket-{channel.id}-{stamp}.txt").write_bytes(text_transcript_bytes)
    for ext in ("html", "txt"):
      old_files = sorted(tx_dir.glob(f"ticket-*.{ext}"), key=lambda p: p.stat().st_mtime, reverse=True)
      for stale in old_files[50:]:
        try:
          stale.unlink()
        except OSError:
          pass
  except OSError as exc:
    print(f"[TRANSCRIPT] Local archive write failed for ticket {channel.id}: {exc}")
  message_count_lines = [
    f"<@{user_id}> — **{count}** message(s)"
    for user_id, count in sorted(message_counts.items(), key=lambda item: item[1], reverse=True)
  ]
  message_count_text = "\n".join(message_count_lines) if message_count_lines else "No member messages recorded."

  # Resolve the configured log channel even if it is not present in cache.
  config = database.db.execute("SELECT log_channel_id FROM ticket_config WHERE guild_id=?", (guild_id,)).fetchone()
  log_channel = channel.guild.get_channel(config[0]) if config and config[0] else None
  if log_channel is None and config and config[0]:
    try:
      log_channel = await channel.guild.fetch_channel(config[0])
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
      print(f"[TRANSCRIPT] Could not fetch configured log channel {config[0]}: {exc}")

  log_delivered = False
  if isinstance(log_channel, (discord.TextChannel, discord.Thread)):
    try:
      duration_seconds = max(0, int((closed_at - channel.created_at).total_seconds()))
      duration_label = (f"{duration_seconds // 86400}d {(duration_seconds % 86400) // 3600}h "
                        f"{(duration_seconds % 3600) // 60}m" if duration_seconds >= 86400 else
                        f"{duration_seconds // 3600}h {(duration_seconds % 3600) // 60}m "
                        f"{duration_seconds % 60}s" if duration_seconds >= 3600 else
                        f"{duration_seconds // 60}m {duration_seconds % 60}s")
      log_embed = discord.Embed(
        title="📁 Ticket Transcript Archived",
        description=(f"**{channel.name}** has been successfully archived.\n"
                     "Both HTML and easy-to-read TXT conversation files are attached."),
        colour=_theme_colour("accent_primary"), timestamp=closed_at
      )
      log_embed.add_field(name="🎫 Ticket details", value=(
        f"**Ticket ID:** `{channel.id}`\n**Creator:** <@{owner_id}>\n"
        f"**Category:** {str(kind).replace('_', ' ').title()}\n**Status:** Archived"), inline=True)
      log_embed.add_field(name="👮 Staff activity", value=(
        f"**Claimed by:** {f'<@{claimed_by}>' if claimed_by else 'Not claimed'}\n"
        f"**Closed by:** {actor.mention}"), inline=True)
      log_embed.add_field(name="📊 Conversation statistics", value=(
        f"**Messages:** {total_message_count}\n**Participants:** {transcript_stats['participants']}\n"
        f"**Attachments:** {transcript_stats['attachments']}\n**Embeds:** {transcript_stats['embeds']}\n"
        f"**Duration:** {duration_label}"), inline=True)
      log_embed.add_field(name="🕒 Timeline", value=(
        f"**Created:** <t:{int(channel.created_at.timestamp())}:F>\n"
        f"**Closed:** <t:{int(closed_at.timestamp())}:F>"), inline=True)
      log_embed.add_field(name="💬 Message counts", value=message_count_text[:1000], inline=False)
      log_embed.set_footer(text=f"Nebula Manager • Transcript archive • {channel.id}")
      await log_channel.send(
        embed=log_embed,
        files=[
          discord.File(io.BytesIO(transcript_bytes), filename=f"ticket-{channel.id}.html"),
          discord.File(io.BytesIO(text_transcript_bytes), filename=f"ticket-{channel.id}.txt"),
        ],
        allowed_mentions=discord.AllowedMentions.none()
      )
      log_delivered = True
    except (discord.Forbidden, discord.HTTPException) as exc:
      print(f"[TRANSCRIPT] Channel delivery failed for ticket {channel.id}: {type(exc).__name__}: {exc}")
  else:
    print(f"[TRANSCRIPT] No valid ticket log channel configured for guild {guild_id}.")

  # Never delete the only copy of a ticket if the configured transcript archive failed.
  if not log_delivered:
    try:
      await channel.send(
        "⚠️ **Ticket not closed:** I couldn't deliver the HTML transcript to the configured log channel. "
        "Please check `$ticketlog` and the bot's View Channel / Send Messages / Attach Files permissions, then try `$close` again."
      )
    except discord.HTTPException:
      pass
    return False

  creator = channel.guild.get_member(owner_id)
  if creator is None:
    try:
      creator = await channel.guild.fetch_member(owner_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
      creator = None
  dm_delivered = False
  if creator:
    try:
      dm_embed = discord.Embed(
        title="📁 Your Ticket Has Been Archived",
        description=(f"Your **{channel.name}** ticket is now closed.\n"
                     "Both HTML and easy-to-read TXT copies of the complete conversation are attached for your records."),
        colour=_theme_colour("accent_primary"), timestamp=closed_at
      )
      dm_embed.add_field(name="🎫 Ticket details", value=(
        f"**Ticket ID:** `{channel.id}`\n**Category:** {str(kind).replace('_', ' ').title()}\n"
        f"**Status:** Closed"), inline=True)
      dm_embed.add_field(name="📊 Conversation summary", value=(
        f"**Messages:** {total_message_count}\n**Participants:** {transcript_stats['participants']}\n"
        f"**Attachments:** {transcript_stats['attachments']}\n**Duration:** {transcript_stats['duration']}"), inline=True)
      dm_embed.add_field(name="👮 Staff", value=(
        f"**Claimed by:** {f'<@{claimed_by}>' if claimed_by else 'Not claimed'}\n"
        f"**Closed by:** {actor.mention}"), inline=False)
      dm_embed.set_footer(text=f"Nebula Manager • Your ticket record • {channel.id}")
      await creator.send(
        embed=dm_embed,
        files=[
          discord.File(io.BytesIO(transcript_bytes), filename=f"ticket-{channel.id}.html"),
          discord.File(io.BytesIO(text_transcript_bytes), filename=f"ticket-{channel.id}.txt"),
        ]
      )
      dm_delivered = True
    except (discord.Forbidden, discord.HTTPException) as exc:
      print(f"[TRANSCRIPT] DM delivery failed for ticket {channel.id}, creator {owner_id}: {type(exc).__name__}: {exc}")

  if not dm_delivered:
    try:
      dm_status_embed = discord.Embed(
        title="⚠️ Ticket Creator DM Not Delivered",
        description=(
          f"The transcript for ticket `{channel.id}` was archived successfully, "
          f"but Discord did not allow the transcript DM to be delivered to <@{owner_id}>. "
          "The ticket will still close because both transcript files are safely stored in this log channel."
        ),
        colour=_theme_colour("warning"),
        timestamp=discord.utils.utcnow()
      )
      dm_status_embed.set_footer(text=f"Nebula Manager • Transcript delivery notice • {channel.id}")
      await log_channel.send(
        embed=dm_status_embed,
        allowed_mentions=discord.AllowedMentions.none()
      )
    except (discord.Forbidden, discord.HTTPException) as exc:
      print(f"[TRANSCRIPT] Could not post DM-failure notice for ticket {channel.id}: {type(exc).__name__}: {exc}")

  try:
    await channel.delete(reason=f"Ticket closed by {actor}; transcript channel={'sent' if log_delivered else 'failed'}, DM={'sent' if dm_delivered else 'failed'}")
  except discord.HTTPException as exc:
    print(f"Ticket channel deletion failed for {channel.id}: {exc}")
    try:
      await channel.send(
        f"⚠️ Ticket transcript delivery status: log channel **{'sent' if log_delivered else 'failed'}**, creator DM **{'sent' if dm_delivered else 'failed'}**. I could not delete this channel: {exc}"
      )
    except discord.HTTPException:
      pass
    return False

  if closing_staff_id:
    database.record_ticket_performance(guild_id, channel.id, closing_staff_id, "closed", channel.created_at.timestamp())
  database.db.execute("DELETE FROM tickets WHERE channel_id=?", (channel.id,))
  database.db.execute("DELETE FROM ticket_activity WHERE channel_id=?", (channel.id,))
  database.db.execute("DELETE FROM ticket_staff_activity WHERE channel_id=?", (channel.id,))
  database.db.execute("DELETE FROM ticket_hold WHERE channel_id=?", (channel.id,))
  database.db.execute("DELETE FROM order_ticket_staff WHERE channel_id=?", (channel.id,))
  database.db.execute("DELETE FROM ticket_ping_cooldowns WHERE channel_id=?", (channel.id,))
  database.db.commit()
  print(f"[TRANSCRIPT] Ticket {channel.id} closed. Log channel: {log_delivered}; creator DM: {dm_delivered}; messages: {total_message_count}")
  return True

class TicketInactivityView(discord.ui.View):
  def __init__(self, channel_id):
    super().__init__(timeout=None)
    self.channel_id = int(channel_id)
    keep = discord.ui.Button(label="Keep Open", style=discord.ButtonStyle.success,
                             custom_id=f"nebula_ticket_keep_open:{self.channel_id}")
    close = discord.ui.Button(label="Close Ticket", style=discord.ButtonStyle.danger,
                              custom_id=f"nebula_ticket_inactivity_close:{self.channel_id}")
    keep.callback = self.keep_open
    close.callback = self.close_ticket
    self.add_item(keep)
    self.add_item(close)

  async def keep_open(self, interaction):
    if interaction.channel.id != self.channel_id:
      return await interaction.response.send_message("This button belongs to another ticket.", ephemeral=True)
    database.db.execute("UPDATE ticket_activity SET last_activity=?,alerted=0 WHERE channel_id=?",
               (time.time(), self.channel_id))
    database.db.commit()
    await interaction.response.send_message("✅ Ticket kept open. The inactivity timer has restarted.")

  async def close_ticket(self, interaction):
    row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (self.channel_id,)).fetchone()
    if not row:
      return await interaction.response.send_message("This ticket is already closed.", ephemeral=True)
    if interaction.user.id != row[0] and not _is_ticket_staff_member(interaction.guild.id, interaction.user):
      return await interaction.response.send_message("Only the ticket creator or staff can close this ticket.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    started = await start_ticket_closure(interaction.channel, interaction.user)
    if started:
      await interaction.followup.send("⏳ Ticket closure started. You have **5 seconds** to cancel it.", ephemeral=True)
    else:
      await interaction.followup.send("⏳ This ticket is already in the closing countdown.", ephemeral=True)

async def send_ticket_panel(ctx, kinds, title):
  _, _, _, _, _, colour = database.ticket_settings(ctx.guild.id)
  try:
    embed_colour = discord.Colour(int(colour, 16))
  except (TypeError, ValueError):
    embed_colour = _theme_colour("accent_primary")
  descriptions = {
    "buy": "🛒 **Buy** — Purchase something from our shop.",
    "sell": "📦 **Sell** — Sell an item through our shop.",
    "middleman": "🤝 **Middleman** — Connect with our Middleman Team.",
    "support": "🎧 **Support** — Get help with an order or another issue."
  }
  embed = discord.Embed(
    title="🌌 NEBULA SHOP — CREATE A TICKET",
    description=(
      "**Welcome to Nebula Shop!**\n\n"
      "Please select the type of ticket you need from the dropdown below.\n\n"
      + "\n".join(descriptions[k] for k in kinds if k in descriptions)
      + "\n\nOur team will assist you as soon as possible.\n\n"
      "**NEBULA SHOP • Safe & Trusted Trading**"
    ),
    color=embed_colour
  )
  banner = database.db.execute("SELECT image_url FROM ticket_banners WHERE guild_id=?", (ctx.guild.id,)).fetchone()
  if banner and banner[0]:
    embed.set_image(url=banner[0])
  await ctx.send(embed=embed, view=TicketPanelView(kinds))

async def create_ticket_from_command(ctx, kind: str):
  # Remove the user's prefix command (for example, $buy or $sell) from chat.
  # Slash commands have no user message to delete, so they are left untouched.
  command_message = getattr(ctx, "message", None)
  if command_message is not None:
    try:
      await command_message.delete()
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
      pass

  guild = ctx.guild
  if guild is None:
    return await ctx.reply("Tickets can only be opened inside a server.")
  existing = database.db.execute(
    "SELECT channel_id FROM tickets WHERE guild_id=? AND owner_id=? ORDER BY channel_id DESC",
    (guild.id, ctx.author.id)
  ).fetchall()
  limit_row = database.db.execute("SELECT ticket_limit,limit_enabled FROM ticket_config WHERE guild_id=?", (guild.id,)).fetchone()
  limit_amount, limit_enabled = limit_row if limit_row else (1, 1)
  limit_amount = max(1, int(limit_amount or 1))
  active_channels = []
  stale_ids = []
  for (channel_id,) in existing:
    existing_channel = guild.get_channel(channel_id)
    if existing_channel:
      active_channels.append(existing_channel)
    else:
      stale_ids.append(channel_id)
  for stale_id in stale_ids:
    for table in ("tickets", "ticket_activity", "ticket_staff_activity", "ticket_hold", "order_ticket_staff", "ticket_ping_cooldowns"):
      database.db.execute(f"DELETE FROM {table} WHERE channel_id=?", (stale_id,))
  if stale_ids:
    database.db.commit()
  if limit_enabled and len(active_channels) >= limit_amount:
    return await ctx.reply(
      f"You have reached your ticket limit (**{limit_amount}** open ticket(s)). Existing: {active_channels[0].mention}",
      mention_author=False
    )

  category_id, ping_role_id, view_role_id, claim_role_id, welcome, colour = database.ticket_settings(guild.id)
  category_id = database.ticket_category_id(guild.id, kind)
  ticket_ping_ids = database.ticket_ping_role_ids(guild.id, kind)
  ticket_ping_roles = [guild.get_role(rid) for rid in ticket_ping_ids]
  ticket_ping_roles = [role for role in ticket_ping_roles if role is not None]
  try:
    category = await resolve_ticket_category(guild, category_id)
  except discord.Forbidden:
    return await ctx.reply(
      "❌ I can't access this ticket category. Give Nebula Manager **View Channel** and **Manage Channels** permissions on that category.",
      mention_author=False
    )
  except (discord.NotFound, ValueError):
    return await ctx.reply(
      f"❌ The configured category for **{kind}** tickets is invalid or isn't a category. Fix it with `$ticketcategory {kind} <category ID>`.",
      mention_author=False
    )
  except discord.HTTPException:
    return await ctx.reply(
      "❌ Discord couldn't check the configured ticket category. Please try again.",
      mention_author=False
    )
  overwrites = {
    guild.default_role: discord.PermissionOverwrite(view_channel=False),
    ctx.author: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, read_message_history=True),
  }
  for role in [guild.get_role(rid) for rid in (view_role_id, claim_role_id) if rid] + ticket_ping_roles:
    if role:
      overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
  safe_name = re.sub(r"[^a-z0-9-]", "-", ctx.author.name.lower())[:18] or "member"
  channel = await guild.create_text_channel(
    name=f"{kind}-{safe_name}", category=category, overwrites=overwrites,
    reason=f"{kind} ticket opened by {ctx.author}"
  )
  database.db.execute("INSERT OR REPLACE INTO tickets (channel_id,guild_id,owner_id,kind,claimed_by) VALUES (?,?,?,?,NULL)",
        (channel.id, guild.id, ctx.author.id, kind))
  database.db.commit()
  try:
    embed_colour_int = int(colour, 16)
  except (TypeError, ValueError):
    embed_colour_int = NEBULA_TICKET_ACCENT_INT
  ticket_guidance = {
    "buy": "Please share the product/service you want, your budget, and any preferences. Our sales team will help you with availability and pricing.",
    "sell": "Please provide the item/service you are offering, your asking price, stock, and delivery details. Our team will review your offer.",
    "middleman": "Please clearly explain the trade, both traders, items, and total value. Wait for the middleman to confirm the process before proceeding.",
    "support": "Please explain your issue clearly and include your order ID if you have one. Our support team will review it and guide you.",
  }
  ping = " ".join(role.mention for role in ticket_ping_roles)
  welcome_view = TicketControlView(
    order_ticket=False,
    title=f"📩 {kind.title()} Ticket — Welcome!",
    description=(
      f"Welcome {ctx.author.mention}! Your **{kind.title()}** ticket has been created.\n\n"
      f"{ticket_guidance.get(kind, 'A staff member will assist you shortly.')}\n\n"
      f"{welcome}\n\n"
      "**Please remember:**\n"
      "• Keep all discussion and proofs inside this ticket.\n"
      "• Do not spam ping staff.\n"
      "• Never share passwords or sensitive account information."
    ),
    footer="Nebula Shop • Safe & Trusted Trading",
    ping_text=f"{ctx.author.mention} {ping}".strip(),
    accent_colour=embed_colour_int,
  )
  await channel.send(
    view=welcome_view,
    allowed_mentions=discord.AllowedMentions(users=True, roles=ticket_ping_roles, everyone=False)
  )
  await ctx.reply(f"✅ Created your {kind} ticket: {channel.mention}",
          mention_author=False)

TICKET_CATEGORY_KINDS = ("buy", "sell", "middleman", "support", "order", "exchange")

class TicketsCog(commands.Cog):
    """Ticket panels, channel management, transcripts, holds, alerts, and staff performance."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="ticketconfig", help="Show the current ticket configuration.")
    @commands.guild_only()
    async def ticket_config_command(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      category_id,ping_id,view_id,claim_id,welcome,colour = database.ticket_settings(ctx.guild.id)
      row = database.db.execute("SELECT log_channel_id,ticket_limit,limit_enabled FROM ticket_config WHERE guild_id=?",(ctx.guild.id,)).fetchone()
      log_id,limit,enabled = row if row else (None,1,1)
      def ch(cid):
        obj=ctx.guild.get_channel(cid) if cid else None
        return obj.mention if obj else "Not configured"
      def role(rid):
        obj=ctx.guild.get_role(rid) if rid else None
        return obj.mention if obj else "Not configured"
      embed=discord.Embed(title="🎫 Nebula Shop • Ticket Configuration",colour=_theme_colour("accent_primary"))
      embed.add_field(name="Category",value=ch(category_id),inline=False)
      embed.add_field(name="Transcript channel",value=ch(log_id),inline=False)
      embed.add_field(name="Ping role",value=role(ping_id),inline=True)
      embed.add_field(name="View role",value=role(view_id),inline=True)
      embed.add_field(name="Claim role",value=role(claim_id),inline=True)
      embed.add_field(name="Ticket limit",value=str(limit) if enabled else "Unlimited",inline=True)
      embed.add_field(name="Welcome text",value=(welcome or "Not configured")[:1000],inline=False)
      await ctx.reply(embed=embed)

    @commands.command(name="ticketstats", help="Show ticket activity for this server.")
    @commands.guild_only()
    async def ticket_stats_command(self, ctx):
      rows = database.db.execute(
        "SELECT kind, COUNT(*) FROM tickets WHERE guild_id=? GROUP BY kind ORDER BY kind",
        (ctx.guild.id,)
      ).fetchall()
      total = sum(count for _, count in rows)
      claimed = database.db.execute(
        "SELECT COUNT(*) FROM tickets WHERE guild_id=? AND claimed_by IS NOT NULL",
        (ctx.guild.id,)
      ).fetchone()[0]
      embed = discord.Embed(title="🎫 Ticket Statistics", colour=_theme_colour("accent_primary"))
      embed.add_field(name="Open Tickets", value=str(total), inline=True)
      embed.add_field(name="Claimed Tickets", value=str(claimed), inline=True)
      embed.add_field(name="Unclaimed Tickets", value=str(total - claimed), inline=True)
      if rows:
        embed.add_field(
          name="By Category",
          value="\n".join(f"• **{kind.title()}**: {count}" for kind, count in rows),
          inline=False
        )
      await ctx.reply(embed=embed)

    @commands.hybrid_command(name="ticketclaim", description="Claim the current ticket.")
    @commands.guild_only()
    async def ticket_claim_command(self, ctx):
      row=database.db.execute("SELECT claimed_by FROM tickets WHERE channel_id=? AND guild_id=?",(ctx.channel.id,ctx.guild.id)).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      _,_,_,claim_role_id,_,_=database.ticket_settings(ctx.guild.id)
      permitted=ctx.author.guild_permissions.manage_channels or ctx.author.guild_permissions.administrator
      if claim_role_id and any(role.id==claim_role_id for role in ctx.author.roles):
        permitted=True
      if not permitted:
        raise commands.MissingPermissions(["ticket claim role"])
      if row[0] == ctx.author.id:
        return await ctx.reply("You already claimed this ticket.")
      if row[0] is not None:
        current=ctx.guild.get_member(row[0])
        return await ctx.reply(f"This ticket is already claimed by {current.mention if current else '`'+str(row[0])+'`'}.")
      database.db.execute("UPDATE tickets SET claimed_by=? WHERE channel_id=?",(ctx.author.id,ctx.channel.id))
      ticket_created = ctx.channel.created_at.timestamp()
      database.record_ticket_performance(ctx.guild.id, ctx.channel.id, ctx.author.id, "claim", ticket_created)
      database.db.commit()
      await ctx.reply(f"✅ Ticket claimed by {ctx.author.mention}.")

    @commands.hybrid_command(name="ticketunclaim", description="Release your claim on the current ticket.")
    @commands.guild_only()
    async def ticket_unclaim_command(self, ctx):
      row=database.db.execute("SELECT claimed_by FROM tickets WHERE channel_id=? AND guild_id=?",(ctx.channel.id,ctx.guild.id)).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      _,_,_,claim_role_id,_,_=database.ticket_settings(ctx.guild.id)
      permitted=ctx.author.guild_permissions.manage_channels or ctx.author.guild_permissions.administrator
      if claim_role_id and any(role.id==claim_role_id for role in ctx.author.roles):
        permitted=True
      if not permitted:
        raise commands.MissingPermissions(["ticket claim role"])
      if row[0] is None:
        return await ctx.reply("This ticket is not currently claimed.")
      if row[0] != ctx.author.id and not (ctx.author.guild_permissions.manage_channels or ctx.author.guild_permissions.administrator):
        raise commands.MissingPermissions(["manage_channels to release another staff member's claim"])
      database.db.execute("UPDATE tickets SET claimed_by=NULL WHERE channel_id=?",(ctx.channel.id,))
      database.db.commit()
      await ctx.reply("✅ Ticket claim released.")

    @commands.command(name="ticketlog", help="Set the channel for HTML and TXT ticket transcripts.")
    @commands.guild_only()
    async def ticket_log(self, ctx, channel: discord.TextChannel):
      await ensure_mod(ctx,"manage_guild")
      database.db.execute("INSERT INTO ticket_config(guild_id,log_channel_id) VALUES (?,?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET log_channel_id=excluded.log_channel_id",
                 (ctx.guild.id,channel.id))
      database.db.commit()
      await ctx.reply(f"✅ Ticket HTML and TXT transcripts will be sent to {channel.mention}.")

    @commands.command(name="ticketlimit", help="Set the maximum number of open tickets per member.")
    @commands.guild_only()
    async def ticket_limit(self, ctx, amount: str):
      await ensure_mod(ctx,"manage_guild")
      if amount.lower() in {"off","unlimited","none"}:
        database.db.execute("INSERT INTO ticket_config(guild_id,limit_enabled) VALUES (?,0) "
                   "ON CONFLICT(guild_id) DO UPDATE SET limit_enabled=0",(ctx.guild.id,))
        database.db.commit()
        return await ctx.reply("♾️ Ticket limit disabled. Members can create unlimited tickets.")
      try:
        limit_value = int(amount)
      except ValueError:
        return await ctx.reply(f"Use `{ctx.clean_prefix}ticketlimit <amount>` or `{ctx.clean_prefix}ticketlimit off`.")
      if not 1 <= limit_value <= 50:
        return await ctx.reply("Ticket limit must be between 1 and 50.")
      database.db.execute("INSERT INTO ticket_config(guild_id,ticket_limit,limit_enabled) VALUES (?,?,1) "
                 "ON CONFLICT(guild_id) DO UPDATE SET ticket_limit=excluded.ticket_limit,limit_enabled=1",
                 (ctx.guild.id,limit_value))
      database.db.commit()
      await ctx.reply(f"✅ Ticket limit set to **{limit_value}** open ticket(s) per member.")

    @commands.command(name="ticketlimitoff", help="Allow unlimited open tickets per member.")
    @commands.guild_only()
    async def ticket_limit_off(self, ctx):
      await ensure_mod(ctx,"manage_guild")
      database.db.execute("INSERT INTO ticket_config(guild_id,limit_enabled) VALUES (?,0) "
                 "ON CONFLICT(guild_id) DO UPDATE SET limit_enabled=0",(ctx.guild.id,))
      database.db.commit()
      await ctx.reply("♾️ Ticket limit disabled. Members can create unlimited tickets.")

    @commands.command(name="hold", help="Place the current ticket on hold and get notified when the creator replies.")
    @commands.guild_only()
    async def ticket_hold(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      row = database.db.execute(
        "SELECT owner_id,kind FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not row:
        return await ctx.reply("❌ This command can only be used inside a registered ticket.", mention_author=False)

      owner_id, ticket_kind = int(row[0]), str(row[1]).title()
      hold_started_at = time.time()
      database.db.execute(
        "INSERT INTO ticket_hold(channel_id,staff_id,created_at) VALUES (?,?,?) "
        "ON CONFLICT(channel_id) DO UPDATE SET staff_id=excluded.staff_id,created_at=excluded.created_at",
        (ctx.channel.id, ctx.author.id, hold_started_at)
      )
      database.db.commit()

      hold_timestamp = int(hold_started_at)
      embed = discord.Embed(
        title="⏸️ Ticket On Hold",
        description="This ticket has been put on hold.",
        colour=_theme_colour("warning")
      )
      embed.add_field(name="🆔 Ticket", value=f"`#T-{ctx.channel.id}`", inline=True)
      embed.add_field(name="👤 By", value=ctx.author.mention, inline=True)
      embed.add_field(name="🕒 Since", value=f"<t:{hold_timestamp}:R>", inline=True)
      embed.set_footer(text="Nebula Manager • Ticket Hold System")
      await ctx.reply(embed=embed, mention_author=False)

    @commands.command(name="alert", help="Remind the ticket creator in the ticket and by DM.")
    @commands.guild_only()
    async def ticket_alert(self, ctx, *, message: str = "Staff is waiting for your reply. Please respond when you can."):
      await ensure_mod(ctx, "manage_channels")
      row = database.db.execute(
        "SELECT owner_id FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not row:
        return await ctx.reply(f"Use `{ctx.clean_prefix}alert` inside a ticket.")

      owner_id = int(row[0])
      reminder = message.strip()[:800] or "Staff is waiting for your reply. Please respond when you can."
      sent_at = discord.utils.utcnow()

      # Post the reminder in the ticket and retain its direct message URL.
      alert_embed = discord.Embed(
        title="🔔 Staff Reminder",
        description=f"Attention required in this ticket.\n> {reminder}",
        colour=_theme_colour("danger")
      )
      alert_embed.add_field(name="🆔 Ticket", value=f"`#T-{ctx.channel.id}`", inline=True)
      alert_embed.add_field(name="👤 By", value=ctx.author.mention, inline=True)
      alert_embed.add_field(name="🕒 Sent", value=f"<t:{int(sent_at.timestamp())}:R>", inline=True)
      ticket_message = await ctx.send(
        content=f"<@{owner_id}>", embed=alert_embed,
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
      )
      database.db.execute(
        "INSERT INTO ticket_alert_history(guild_id,channel_id,customer_id,staff_id,reminder,sent_at,alert_message_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (ctx.guild.id, ctx.channel.id, owner_id, ctx.author.id, reminder, time.time(), ticket_message.id)
      )
      database.db.commit()

      try:
        member = ctx.guild.get_member(owner_id)
        if member is None:
          member = await ctx.guild.fetch_member(owner_id)
        dm_embed = discord.Embed(
          title="🔔 Ticket Reminder",
          description=reminder,
          colour=_theme_colour("warning"),
          timestamp=sent_at
        )
        # Show a real Discord mention (clickable staff identity), not just a username.
        dm_embed.add_field(name="Sent by staff", value=ctx.author.mention, inline=True)
        dm_embed.add_field(name="Reminder sent", value=f"<t:{int(sent_at.timestamp())}:R>", inline=True)
        dm_embed.add_field(name="Server", value=ctx.guild.name, inline=True)
        dm_embed.add_field(name="Ticket", value=f"#{ctx.channel.name}", inline=True)
        dm_embed.add_field(name="Jump to ticket", value=f"[Open this ticket reminder]({ticket_message.jump_url})", inline=False)
        dm_embed.set_footer(text="Nebula Manager • Ticket Notification")
        if ctx.guild.icon:
          dm_embed.set_thumbnail(url=ctx.guild.icon.url)
        await member.send(embed=dm_embed, allowed_mentions=discord.AllowedMentions.none())
        await ctx.reply("✅ Reminder posted in the ticket and sent to the ticket creator's DM with a ticket link.", mention_author=False)
      except discord.Forbidden:
        await ctx.reply("⚠️ Reminder posted in the ticket, but I couldn't DM the ticket creator. Their DMs may be closed.", mention_author=False)
      except discord.NotFound:
        await ctx.reply("⚠️ Reminder posted in the ticket, but I couldn't find the ticket creator to DM them.", mention_author=False)
      except discord.HTTPException:
        await ctx.reply("⚠️ Reminder posted in the ticket, but Discord couldn't deliver the DM.", mention_author=False)

    @commands.command(name="alertlog", help="View reminder history for the current ticket.")
    @commands.guild_only()
    async def ticket_alert_log(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      ticket = database.db.execute(
        "SELECT owner_id FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not ticket:
        return await ctx.reply(f"❌ Use `{ctx.clean_prefix}alertlog` inside a registered ticket.", mention_author=False)

      rows = database.db.execute(
        "SELECT staff_id,reminder,sent_at,replied_at FROM ticket_alert_history "
        "WHERE channel_id=? ORDER BY sent_at DESC LIMIT 10",
        (ctx.channel.id,)
      ).fetchall()
      embed = discord.Embed(
        title="📨  TICKET REMINDER HISTORY",
        description=f"Customer: <@{int(ticket[0])}>\nShowing the latest {len(rows)} reminder(s).",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow()
      )
      if not rows:
        embed.description += "\n\nNo reminders have been sent in this ticket yet."
      else:
        total_chars = len(embed.title or "") + len(embed.description or "") + 60
        for index, (staff_id, reminder, sent_at, replied_at) in enumerate(rows, start=1):
          status = f"🟢 Replied <t:{int(replied_at)}:R>" if replied_at else "🟠 Awaiting reply"
          value = (
            f"**Sent by:** <@{staff_id}>\n"
            f"**Sent:** <t:{int(sent_at)}:f>\n"
            f"**Status:** {status}\n"
            f"**Message:** {reminder[:350]}"
          )[:1024]
          if total_chars + len(value) + 30 > 5800:
            break
          embed.add_field(name=f"Reminder #{index}", value=value, inline=False)
          total_chars += len(value) + 30
      embed.set_footer(text="Nebula Manager • Alert Tracking")
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="alertstats", help="Show reminder response statistics for the current ticket.")
    @commands.guild_only()
    async def ticket_alert_stats(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      ticket = database.db.execute(
        "SELECT 1 FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not ticket:
        return await ctx.reply("❌ Use `$alertstats` inside a registered ticket.", mention_author=False)
      total, replied, pending = database.db.execute(
        "SELECT COUNT(*), SUM(CASE WHEN replied_at IS NOT NULL THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN replied_at IS NULL THEN 1 ELSE 0 END) "
        "FROM ticket_alert_history WHERE channel_id=?",
        (ctx.channel.id,)
      ).fetchone()
      embed = discord.Embed(
        title="📊  TICKET ALERT STATISTICS",
        description="A quick overview of customer responses to staff reminders.",
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow()
      )
      embed.add_field(name="Total reminders", value=f"**{total or 0}**", inline=True)
      embed.add_field(name="Customer replied", value=f"🟢 **{replied or 0}**", inline=True)
      embed.add_field(name="Awaiting reply", value=f"🟠 **{pending or 0}**", inline=True)
      embed.set_footer(text="Nebula Manager • Alert Tracking")
      await ctx.reply(embed=embed, mention_author=False)

    @commands.command(name="staffperformance", help="View staff performance or enable/disable tracking: `$staffperformance [on/off]`.")
    @commands.guild_only()
    async def staff_performance(self, ctx, action: str = None):
      if action and action.casefold() in {"off", "disable", "stop"}:
        await ensure_main_owner(ctx)
        database.db.execute(
          "INSERT INTO ticket_staff_performance_settings(guild_id,enabled) VALUES (?,0) "
          "ON CONFLICT(guild_id) DO UPDATE SET enabled=0", (ctx.guild.id,)
        )
        database.db.commit()
        return await ctx.reply("⏸️ **Ticket staff performance tracking disabled.** Existing records have been kept. Use `$staffperformance on` to resume.", mention_author=False)
      if action and action.casefold() in {"on", "enable", "start"}:
        await ensure_main_owner(ctx)
        database.db.execute(
          "INSERT INTO ticket_staff_performance_settings(guild_id,enabled) VALUES (?,1) "
          "ON CONFLICT(guild_id) DO UPDATE SET enabled=1", (ctx.guild.id,)
        )
        database.db.commit()
        return await ctx.reply("✅ **Ticket staff performance tracking enabled.** New activity will now be recorded.", mention_author=False)
      if action:
        return await ctx.reply("Usage: `$staffperformance`, `$staffperformance on`, or `$staffperformance off`.", mention_author=False)
      require_ticket_performance_access(ctx)
      since = 0
      rows = database.db.execute(
        "SELECT staff_id, COUNT(DISTINCT CASE WHEN event_type='claim' THEN channel_id END), "
        "COUNT(DISTINCT CASE WHEN event_type='closed' THEN channel_id END), "
        "SUM(CASE WHEN event_type='reply' THEN 1 ELSE 0 END) "
        "FROM ticket_staff_performance_events WHERE guild_id=? AND created_at>=? GROUP BY staff_id "
        "ORDER BY 3 DESC, 4 DESC LIMIT 10",
        (ctx.guild.id, since)
      ).fetchall()
      embed = discord.Embed(
        title="🌌 NEBULA — TICKET STAFF PERFORMANCE",
        description="All-time staff activity overview. Detailed reports are available with `$staffstats` and `$staffleaderboard`.",
        colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow()
      )
      totals = database.db.execute(
        "SELECT COUNT(DISTINCT staff_id), "
        "COUNT(DISTINCT CASE WHEN event_type='closed' THEN channel_id END), "
        "SUM(CASE WHEN event_type='reply' THEN 1 ELSE 0 END) "
        "FROM ticket_staff_performance_events WHERE guild_id=?", (ctx.guild.id,)
      ).fetchone()
      embed.add_field(name="Staff tracked", value=f"**{totals[0] or 0}**", inline=True)
      embed.add_field(name="Tickets closed by staff", value=f"**{totals[1] or 0}**", inline=True)
      embed.add_field(name="Staff replies", value=f"**{totals[2] or 0}**", inline=True)
      if not database.ticket_performance_enabled(ctx.guild.id):
        embed.add_field(name="Tracking status", value="⏸️ Paused — historical reports remain available", inline=False)
      if rows:
        lines = []
        for rank, (staff_id, claimed, closed, replies) in enumerate(rows, 1):
          lines.append(f"**{rank}.** <@{staff_id}> — `{closed or 0}` closed • `{claimed or 0}` claimed • `{replies or 0}` replies")
        embed.add_field(name="Performance ranking", value="\n".join(lines)[:1024], inline=False)
      else:
        embed.add_field(name="No activity yet", value="Staff performance records will appear as staff claim, reply to, and close tickets.", inline=False)
      embed.set_footer(text="Private report • Main Owner & authorized ticket staff")
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="staffstats", help="Show performance for a staff member: `$staffstats @member`.")
    @commands.guild_only()
    async def staff_stats(self, ctx, member: discord.Member = None):
      require_ticket_performance_access(ctx)
      member = member or ctx.author
      if not is_ticket_performance_staff(member):
        return await ctx.reply("That member is not an authorized ticket staff member.", mention_author=False)
      claimed, completed, replies, avg_first, first_count = database.ticket_staff_metrics(ctx.guild.id, member.id)
      embed = discord.Embed(title="📊 STAFF PERFORMANCE PROFILE", description=f"Staff member: {member.mention}", colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow())
      embed.add_field(name="Tickets claimed", value=f"**{claimed}**", inline=True)
      embed.add_field(name="Tickets closed", value=f"**{completed}**", inline=True)
      embed.add_field(name="Staff replies", value=f"**{replies}**", inline=True)
      avg_text = f"{int(avg_first // 60)}m {int(avg_first % 60)}s" if avg_first is not None else "No data yet"
      embed.add_field(name="Average first response", value=avg_text, inline=True)
      embed.add_field(name="Tickets first responded to", value=f"**{first_count}**", inline=True)
      embed.set_footer(text="All-time records • Private staff report")
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="staffleaderboard", help="Show the staff performance leaderboard.")
    @commands.guild_only()
    async def staff_leaderboard(self, ctx):
      require_ticket_performance_access(ctx)
      rows = database.db.execute(
        "SELECT staff_id, COUNT(DISTINCT CASE WHEN event_type='closed' THEN channel_id END) AS closed, "
        "COUNT(DISTINCT CASE WHEN event_type='claim' THEN channel_id END) AS claimed, "
        "SUM(CASE WHEN event_type='reply' THEN 1 ELSE 0 END) AS replies "
        "FROM ticket_staff_performance_events WHERE guild_id=? GROUP BY staff_id "
        "ORDER BY closed DESC, replies DESC LIMIT 15", (ctx.guild.id,)
      ).fetchall()
      embed = discord.Embed(title="🏆 NEBULA STAFF LEADERBOARD", description="Ranked by tickets closed, then staff replies.", colour=_theme_colour("success"), timestamp=discord.utils.utcnow())
      if rows:
        embed.description += "\n\n" + "\n".join(
          f"**{i}.** <@{sid}> — **{closed or 0}** closed • {claimed or 0} claimed • {replies or 0} replies"
          for i, (sid, closed, claimed, replies) in enumerate(rows, 1)
        )
      else:
        embed.description += "\n\nNo staff activity recorded yet."
      embed.set_footer(text="Private report • Main Owner & authorized ticket staff")
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="staffreport", help="Show staff performance for a period: `$staffreport weekly/monthly/all`.")
    @commands.guild_only()
    async def staff_report(self, ctx, period: str = "weekly"):
      require_ticket_performance_access(ctx)
      since, label = database.ticket_performance_period(period)
      if since is None:
        return await ctx.reply("Use `$staffreport weekly`, `$staffreport monthly`, or `$staffreport all`.", mention_author=False)
      rows = database.db.execute(
        "SELECT staff_id, COUNT(DISTINCT CASE WHEN event_type='closed' THEN channel_id END), "
        "COUNT(DISTINCT CASE WHEN event_type='claim' THEN channel_id END), "
        "SUM(CASE WHEN event_type='reply' THEN 1 ELSE 0 END) "
        "FROM ticket_staff_performance_events WHERE guild_id=? AND created_at>=? GROUP BY staff_id "
        "ORDER BY 2 DESC, 4 DESC LIMIT 15", (ctx.guild.id, since)
      ).fetchall()
      embed = discord.Embed(title="📅 STAFF PERFORMANCE REPORT", description=f"Period: **{label}**", colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow())
      if rows:
        embed.add_field(name="Staff breakdown", value="\n".join(
          f"<@{sid}> — **{closed or 0}** closed • {claimed or 0} claimed • {replies or 0} replies"
          for sid, closed, claimed, replies in rows
        )[:1024], inline=False)
      else:
        embed.add_field(name="No activity", value="No staff activity was recorded during this period.", inline=False)
      embed.set_footer(text="Private report • Main Owner & authorized ticket staff")
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="staffcompare", help="Compare two ticket staff members: `$staffcompare @member1 @member2`.")
    @commands.guild_only()
    async def staff_compare(self, ctx, first: discord.Member, second: discord.Member):
      require_ticket_performance_access(ctx)
      if not is_ticket_performance_staff(first) or not is_ticket_performance_staff(second):
        return await ctx.reply("Both members must be authorized ticket staff.", mention_author=False)
      embed = discord.Embed(title="⚖️ STAFF PERFORMANCE COMPARISON", colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow())
      for member in (first, second):
        claimed, completed, replies, avg_first, first_count = database.ticket_staff_metrics(ctx.guild.id, member.id)
        avg_text = f"{int(avg_first // 60)}m {int(avg_first % 60)}s" if avg_first is not None else "No data"
        embed.add_field(name=member.display_name, value=f"**Closed:** {completed}\n**Claimed:** {claimed}\n**Replies:** {replies}\n**Avg first response:** {avg_text}", inline=True)
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="staffhistory", help="Show recent ticket activity for a staff member: `$staffhistory @member`.")
    @commands.guild_only()
    async def staff_history(self, ctx, member: discord.Member):
      require_ticket_performance_access(ctx)
      if not is_ticket_performance_staff(member):
        return await ctx.reply("That member is not an authorized ticket staff member.", mention_author=False)
      rows = database.db.execute(
        "SELECT channel_id,event_type,created_at FROM ticket_staff_performance_events "
        "WHERE guild_id=? AND staff_id=? ORDER BY created_at DESC LIMIT 12",
        (ctx.guild.id, member.id)
      ).fetchall()
      embed = discord.Embed(title="🧾 STAFF ACTIVITY HISTORY", description=f"Recent activity for {member.mention}", colour=_theme_colour("accent_primary"), timestamp=discord.utils.utcnow())
      if rows:
        labels = {"claim": "🙋 Claimed ticket", "reply": "💬 Replied in ticket", "closed": "🔒 Closed ticket"}
        embed.description += "\n\n" + "\n".join(
          f"**{labels.get(event, event)}** • <t:{int(stamp)}:R> • Channel ID `{channel_id}`"
          for channel_id, event, stamp in rows
        )
      else:
        embed.description += "\n\nNo recorded activity yet."
      await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_command(description='Post the full Nebula Shop ticket panel.')
    async def panel(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      await send_ticket_panel(ctx, ["buy", "sell", "middleman", "support"], "Nebula Manager | Ticket Panel")

    @commands.hybrid_command(description='Post the full Nebula Shop ticket panel.')
    async def ticketpanel(self, ctx):
      await self.panel(ctx)

    @commands.hybrid_command(name="exchangepanel", description="Post a separate Crypto and INR exchange panel.")
    async def exchangepanel(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      _, _, _, _, _, colour = database.ticket_settings(ctx.guild.id)
      try:
        embed_colour = discord.Colour(int(colour, 16))
      except (TypeError, ValueError):
        embed_colour = _theme_colour("accent_primary")

      embed = discord.Embed(
        title="💱 NEBULA SHOP — EXCHANGE CENTER",
        description=(
          "🟣 **EXCHANGE CENTER**\n"
          "**Welcome to our Exchange Service**\n\n"
          "Select the service you need. Our exchange team will guide you through "
          "the process and confirm all details before any transaction."
        ),
        colour=embed_colour
      )
      embed.add_field(
        name="01 — 💱 INR TO CRYPTO",
        value=(
          "Convert your INR into cryptocurrency. Choose your preferred coin "
          "and provide the amount you wish to exchange."
        ),
        inline=False
      )
      embed.add_field(
        name="02 — 💰 CRYPTO TO INR",
        value=(
          "Convert your cryptocurrency into INR. Specify the coin, network "
          "and amount for review."
        ),
        inline=False
      )
      embed.add_field(
        name="03 — 🔁 CRYPTO TO CRYPTO",
        value=(
          "Swap one cryptocurrency for another. Tell us which coin you have "
          "and which coin you want."
        ),
        inline=False
      )
      embed.add_field(
        name="📋 HOW IT WORKS",
        value=(
          "**1.** Select an exchange service.\n"
          "**2.** Submit your exchange details.\n"
          "**3.** Receive a private exchange ticket.\n"
          "**4.** Wait for staff to confirm the rate and instructions."
        ),
        inline=False
      )
      embed.add_field(
        name="🔐 IMPORTANT",
        value=(
          "Never share your private keys, recovery phrase or wallet password. "
          "Do not transfer funds before staff confirms the exchange details."
        ),
        inline=False
      )

      banner = database.db.execute(
        "SELECT image_url FROM ticket_banners WHERE guild_id=?", (ctx.guild.id,)
      ).fetchone()
      if banner and banner[0]:
        embed.set_image(url=banner[0])
      embed.set_footer(text="NEBULA SHOP • EXCHANGE SUPPORT")
      await ctx.send(embed=embed, view=ExchangeDirectionView())

    @commands.hybrid_command(description='Post a Buy and Sell ticket panel.')
    async def panelbs(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      await send_ticket_panel(ctx, ["buy", "sell"], "Nebula Manager | Buy / Sell")

    @commands.hybrid_command(description='Post a Middleman ticket panel.')
    async def middleman(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      await send_ticket_panel(ctx, ["middleman"], "Nebula Manager | Middleman")

    @commands.hybrid_command(name="supportpanel", description='Post a Support ticket panel.')
    async def support_panel(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      await send_ticket_panel(ctx, ["support"], "Nebula Manager | Support")

    @commands.guild_only()
    @commands.command(
      name="ticketcategory",
      help="Configure a category for one ticket type: $ticketcategory <buy|sell|middleman|support|order|exchange> <category ID|name|reset>"
    )
    async def ticketcategory(self, ctx, kind: str = "", *, category: str = ""):
      await ensure_mod(ctx, "manage_guild")
      kind = kind.casefold().strip()
      raw = category.strip()

      if kind not in TICKET_CATEGORY_KINDS:
        return await ctx.reply(
          "❌ **Invalid ticket type.** Choose `buy`, `sell`, `middleman`, `support`, `order`, or `exchange`.\n"
          "**Usage:** `$ticketcategory <type> <category ID|name|reset>`\n"
          "**Example:** `$ticketcategory buy 1579539852708552724`",
          mention_author=False
        )

      if not raw:
        return await ctx.reply(
          f"❌ Provide a category ID or exact category name for **{kind}** tickets.\n"
          f"**Example:** `$ticketcategory {kind} 1579539852708552724`",
          mention_author=False
        )

      if raw.casefold() == "reset":
        database.db.execute(
          "DELETE FROM ticket_kind_categories WHERE guild_id=? AND ticket_kind=?",
          (ctx.guild.id, kind)
        )
        database.db.commit()
        fallback_id = database.ticket_settings(ctx.guild.id)[0]
        fallback = ctx.guild.get_channel(fallback_id) if fallback_id else None
        fallback_text = f" Shared default: **{fallback.name}**." if isinstance(fallback, discord.CategoryChannel) else ""
        return await ctx.reply(
          f"♻️ Reset the category override for **{kind}** tickets. New tickets will use the shared default if configured, otherwise no category.{fallback_text}",
          mention_author=False
        )

      id_match = re.fullmatch(r"(?:<#)?(\d{15,22})>?", raw)
      category_obj = None
      category_id = None

      if id_match:
        category_id = int(id_match.group(1))
        category_obj = ctx.guild.get_channel(category_id)
        if category_obj is None:
          try:
            category_obj = await ctx.guild.fetch_channel(category_id)
          except (discord.Forbidden, discord.NotFound):
            # Save as pending when the category is hidden/inaccessible to the bot.
            # Ticket creation will verify it and show a permissions-specific error.
            category_obj = None
          except discord.HTTPException:
            return await ctx.reply(
              "❌ Discord couldn't check that category right now. Please try again.",
              mention_author=False
            )

        if category_obj is not None and not isinstance(category_obj, discord.CategoryChannel):
          return await ctx.reply(
            "❌ That ID belongs to a channel, not a category. Open the category's menu and choose **Copy Channel ID**.",
            mention_author=False
          )
      else:
        category_obj = discord.utils.find(
          lambda item: isinstance(item, discord.CategoryChannel)
          and item.name.casefold() == raw.casefold(),
          ctx.guild.categories
        )
        if category_obj is None:
          return await ctx.reply(
            "❌ I couldn't find that category name in this server. Use the category's **Copy Channel ID** option and provide its numeric ID.",
            mention_author=False
          )
        category_id = category_obj.id

      if not category_id:
        return await ctx.reply(
          "❌ I couldn't read that category. Please provide its numeric category ID.",
          mention_author=False
        )

      database.db.execute(
        "INSERT INTO ticket_kind_categories(guild_id,ticket_kind,category_id) VALUES (?,?,?) "
        "ON CONFLICT(guild_id,ticket_kind) DO UPDATE SET category_id=excluded.category_id",
        (ctx.guild.id, kind, category_id)
      )
      database.db.commit()

      if isinstance(category_obj, discord.CategoryChannel):
        return await ctx.reply(
          f"✅ Category for **{kind} tickets** set to **{category_obj.name}** (`{category_id}`).",
          mention_author=False
        )

      await ctx.reply(
        f"✅ Saved category ID `{category_id}` for **{kind} tickets**. "
        "I couldn't verify it because it may be hidden from the bot. Give Nebula Manager "
        "**View Channel** and **Manage Channels** permissions on that category. "
        "Ticket creation will verify it before opening a ticket.",
        mention_author=False
      )

    @commands.command()
    async def ticketwelcome(self, ctx, *, message: str):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO ticket_settings(guild_id,welcome_text) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET welcome_text=excluded.welcome_text",
            (ctx.guild.id, message[:1000]))
      database.db.commit()
      await ctx.reply("✅ Ticket welcome message updated.")

    @commands.command(
      name="ticketpingrole",
      help="Manage ticket ping roles: $ticketpingrole <all|mm|support|buy|sell|order|exchange> <add|remove> @role"
    )
    @commands.guild_only()
    async def ticketpingrole(self, ctx, *, args: str = ""):
      await ensure_mod(ctx, "manage_guild")
      raw = args.strip()
      mentioned_role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None

      # Legacy form: $ticketpingrole @Staff sets that role for every ticket type.
      if mentioned_role is not None and (not raw.split() or len(raw.split()) == 1):
        database.db.execute("DELETE FROM ticket_ping_roles WHERE guild_id=?", (ctx.guild.id,))
        database.db.execute(
          "INSERT OR IGNORE INTO ticket_ping_roles(guild_id,ticket_kind,role_id) VALUES (?, 'all', ?)",
          (ctx.guild.id, mentioned_role.id)
        )
        database.db.execute("UPDATE ticket_settings SET ping_role_id=NULL WHERE guild_id=?", (ctx.guild.id,))
        database.db.commit()
        return await ctx.reply(
          f"✅ **Ticket ping role set for all ticket types:** {mentioned_role.mention}",
          allowed_mentions=discord.AllowedMentions.none()
        )

      parts = raw.split()
      valid_scopes = {"all", "mm", "middleman", "support", "buy", "sell", "order", "exchange"}
      if len(parts) != 3 or parts[0].lower() not in valid_scopes or parts[1].lower() not in {"add", "remove"}:
        return await ctx.reply(
          "**Usage**\n"
          "`$ticketpingrole <all|mm|support|buy|sell|order|exchange> add @role`\n"
          "`$ticketpingrole <all|mm|support|buy|sell|order|exchange> remove @role`\n"
          "**Legacy:** `$ticketpingrole @Staff`"
        )

      scope = parts[0].lower()
      scope = "middleman" if scope == "mm" else scope
      action = parts[1].lower()
      role = mentioned_role
      if role is None:
        # Accept both a Discord role mention (<@&ID>) and a raw numeric role ID.
        role_match = re.fullmatch(r"<@&(?P<id>\d+)>", parts[2])
        raw_id_match = re.fullmatch(r"\d{15,25}", parts[2])
        role_id = int(role_match.group("id")) if role_match else (
          int(parts[2]) if raw_id_match else None
        )
        if role_id is not None:
          role = ctx.guild.get_role(role_id)
      if role is None:
        return await ctx.reply("❌ Please mention a valid server role.")

      if action == "add":
        database.db.execute(
          "INSERT OR IGNORE INTO ticket_ping_roles(guild_id,ticket_kind,role_id) VALUES (?,?,?)",
          (ctx.guild.id, scope, role.id)
        )
        verb = "added to"
      else:
        database.db.execute(
          "DELETE FROM ticket_ping_roles WHERE guild_id=? AND ticket_kind=? AND role_id=?",
          (ctx.guild.id, scope, role.id)
        )
        verb = "removed from"
      database.db.commit()
      scope_label = "all ticket types" if scope == "all" else f"{scope.title()} tickets"
      await ctx.reply(
        f"✅ {role.mention} {verb} the ping list for **{scope_label}**.",
        allowed_mentions=discord.AllowedMentions.none()
      )

    @commands.command()
    async def ticketviewrole(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO ticket_settings(guild_id,view_role_id) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET view_role_id=excluded.view_role_id",
            (ctx.guild.id, role.id))
      database.db.commit()
      await ctx.reply(f"✅ Ticket view role set to {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.command()
    async def ticketclaimrole(self, ctx, role: discord.Role):
      await ensure_mod(ctx, "manage_guild")
      database.db.execute("INSERT INTO ticket_settings(guild_id,claim_role_id) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET claim_role_id=excluded.claim_role_id",
            (ctx.guild.id, role.id))
      database.db.commit()
      await ctx.reply(f"✅ Ticket claim role set to {role.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.command()
    async def ticketlock(self, ctx):
      await ensure_mod(ctx, "manage_channels")
      row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (ctx.channel.id,)).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a ticket channel.")
      member = ctx.guild.get_member(row[0])
      if member:
        await ctx.channel.set_permissions(member, send_messages=False)
      await ctx.reply("🔒 Ticket locked.")

    @commands.command(name="ticketrename", help="Rename the current ticket channel.")
    @commands.guild_only()
    async def ticket_rename(self, ctx, *, name: str):
      await ensure_mod(ctx, "manage_channels")
      if not database.db.execute("SELECT 1 FROM tickets WHERE channel_id=? AND guild_id=?",(ctx.channel.id,ctx.guild.id)).fetchone():
        raise commands.BadArgument("Use this inside a ticket channel.")
      safe_name=re.sub(r"[^a-zA-Z0-9-]","-",name.strip().lower()).strip("-")[:90]
      if not safe_name:
        raise commands.BadArgument("Choose a valid channel name.")
      await ctx.channel.edit(name=safe_name,reason=f"Ticket renamed by {ctx.author}")
      await ctx.reply(f"✏️ Ticket channel renamed to **{safe_name}**.")

    @commands.command(name="add", help="Add a member to the current ticket.")
    @commands.guild_only()
    async def ticket_add(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_channels")
      if not database.db.execute("SELECT 1 FROM tickets WHERE channel_id=? AND guild_id=?",
                        (ctx.channel.id, ctx.guild.id)).fetchone():
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      await ctx.channel.set_permissions(
        member, view_channel=True, send_messages=True, read_message_history=True
      )
      await ctx.reply(f"➕ Added {member.mention} to this ticket.")

    @commands.command(name="remove", help="Remove a member from the current ticket.")
    @commands.guild_only()
    async def ticket_remove(self, ctx, member: discord.Member):
      await ensure_mod(ctx, "manage_channels")
      ticket = database.db.execute(
        "SELECT owner_id FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not ticket:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      await ctx.channel.set_permissions(member, overwrite=None)
      await ctx.reply(f"➖ Removed {member.mention} from this ticket.")

    @commands.command()
    @commands.guild_only()
    async def transfer(self, ctx, member: discord.Member):
      row = database.db.execute(
        "SELECT owner_id FROM tickets WHERE channel_id=? AND guild_id=?",
        (ctx.channel.id, ctx.guild.id)
      ).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      if not _is_ticket_staff_member(ctx.guild.id, ctx.author):
        await ensure_mod(ctx, "manage_channels")
      database.db.execute("UPDATE tickets SET owner_id=? WHERE channel_id=? AND guild_id=?", (member.id, ctx.channel.id, ctx.guild.id))
      database.db.commit()
      await ctx.channel.set_permissions(
        member,
        view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
      )
      await ctx.reply(
        f"✅ Ticket ownership transferred to {member.mention}.",
        allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False)
      )

    @commands.hybrid_command(
      name="close", description="Start closing this ticket after a 5-second cancellation window.",
      help="Start ticket closure. The bot announces that it is closing, waits 5 seconds, creates HTML and TXT transcripts, sends both to the configured ticket log channel and the ticket creator's DM, then deletes the ticket. Use `$cancelclose` during the countdown to stop it."
    )
    @commands.guild_only()
    async def close(self, ctx):
      row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (ctx.channel.id,)).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      if ctx.author.id != row[0] and not _is_ticket_staff_member(ctx.guild.id, ctx.author):
        raise commands.MissingPermissions(["manage_channels"])
      if ctx.interaction is not None:
        await ctx.defer(ephemeral=True)
      started = await start_ticket_closure(ctx.channel, ctx.author)
      if not started:
        return await ctx.reply("⏳ This ticket is already in the closing countdown.", mention_author=False, ephemeral=True)
      if ctx.interaction is not None:
        await ctx.interaction.followup.send("🔒 Ticket closing countdown started (5 seconds). Use `/cancelclose` or **Cancel Closing** to cancel.", ephemeral=True)

    @commands.hybrid_command(
      name="cancelclose", description="Cancel a ticket's pending closing countdown.",
      help="Cancel a ticket closure during its 5-second countdown. Usage: `$cancelclose`. Only the ticket creator or staff with Manage Channels can cancel it."
    )
    @commands.guild_only()
    async def cancel_close(self, ctx):
      row = database.db.execute("SELECT owner_id FROM tickets WHERE channel_id=?", (ctx.channel.id,)).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel.")
      if ctx.author.id != row[0] and not _is_ticket_staff_member(ctx.guild.id, ctx.author):
        raise commands.MissingPermissions(["manage_channels"])
      task = pending_ticket_closures.get(ctx.channel.id)
      if not task or task.done():
        return await ctx.reply("There is no active ticket closing countdown.", mention_author=False)
      task.cancel()
      await ctx.reply("✅ Ticket closing cancelled. The ticket remains open.", mention_author=False)

    @discord.app_commands.describe(channel="Optional: the ticket channel to export. Defaults to the current channel.")
    @commands.hybrid_command(
      name="transcript",
      description="Generate readable HTML and TXT transcripts of this ticket without closing it.",
      help="Generate and send both HTML and easy-to-read TXT transcripts of the current (or specified) ticket without closing it. Usage: `$transcript [channel]`. Accessible to the ticket creator or ticket staff."
    )
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.channel)
    async def ticket_transcript(self, ctx, channel: Optional[discord.TextChannel] = None):
      target_channel = channel or ctx.channel
      row = database.db.execute(
        "SELECT owner_id, kind, claimed_by FROM tickets WHERE channel_id=? AND guild_id=?",
        (target_channel.id, ctx.guild.id),
      ).fetchone()
      if not row:
        raise commands.BadArgument("Use this inside a registered ticket channel (or pass a valid ticket channel).")
      owner_id, kind, claimed_by = row
      if ctx.author.id != owner_id and not _is_ticket_staff_member(ctx.guild.id, ctx.author):
        raise commands.MissingPermissions(["manage_channels"])

      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()

      async with ctx.typing():
        transcript_bytes, text_transcript_bytes, total_message_count, message_counts, transcript_stats = await _prepare_transcript_payload(
          target_channel,
          {"owner_id": owner_id, "claimed_by": claimed_by, "kind": kind, "exported_by": ctx.author.id},
        )

      message_count_lines = [
        f"<@{user_id}> — **{count}** message(s)"
        for user_id, count in sorted(message_counts.items(), key=lambda item: item[1], reverse=True)
      ]
      message_count_text = "\n".join(message_count_lines[:15]) if message_count_lines else "No member messages recorded."
      embed = discord.Embed(
        title="📄 Ticket Transcript Ready",
        description=(
          f"Generated both **HTML** and **TXT** transcripts for {target_channel.mention}.\n"
          "The ticket remains **open**."
        ),
        colour=_theme_colour("accent_primary"),
        timestamp=discord.utils.utcnow(),
      )
      embed.add_field(
        name="🎫 Ticket",
        value=f"**Channel:** {target_channel.mention}\n**Creator:** <@{owner_id}>\n**Category:** {str(kind).replace('_', ' ').title()}",
        inline=True,
      )
      embed.add_field(
        name="📊 Summary",
        value=(
          f"**Messages:** {total_message_count}\n**Participants:** {transcript_stats['participants']}\n"
          f"**Attachments:** {transcript_stats['attachments']}\n**Duration:** {transcript_stats['duration']}"
        ),
        inline=True,
      )
      embed.add_field(name="💬 Message counts", value=message_count_text[:1000], inline=False)
      embed.set_footer(text=f"Nebula Manager • On-demand transcript • {target_channel.id}")

      files = [
        discord.File(io.BytesIO(transcript_bytes), filename=f"ticket-{target_channel.id}.html"),
        discord.File(io.BytesIO(text_transcript_bytes), filename=f"ticket-{target_channel.id}.txt"),
      ]
      await ctx.reply(embed=embed, files=files, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command()
    async def panelcolour(self, ctx, colour: str):
      await ensure_mod(ctx, "manage_guild")
      try:
        int(colour.strip("#"), 16)
      except ValueError:
        raise commands.BadArgument(f"Use a hex colour such as `#{THEME_PANEL_DEFAULT_HEX}`.")
      database.db.execute("INSERT INTO ticket_settings(guild_id,panel_colour) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET panel_colour=excluded.panel_colour",
            (ctx.guild.id, colour.strip("#")))
      database.db.commit()
      await ctx.reply("✅ Ticket panel colour saved for future panel configuration.")

    @commands.command()
    async def panelconfig(self, ctx):
      await ensure_mod(ctx, "manage_guild")
      category_id, ping_id, view_id, claim_id, welcome, colour = database.ticket_settings(ctx.guild.id)
      try:
        embed_colour = discord.Colour(int(colour, 16))
      except (TypeError, ValueError):
        embed_colour = _theme_colour("accent_primary")
      embed = discord.Embed(title="🎛️ Ticket Panel Configuration", colour=embed_colour, timestamp=discord.utils.utcnow())
      embed.add_field(name="Category", value=f"`{category_id}`" if category_id else "Not set", inline=True)
      embed.add_field(name="Ping Role", value=f"<@&{ping_id}>" if ping_id else "Not set", inline=True)
      embed.add_field(name="View Role", value=f"<@&{view_id}>" if view_id else "Not set", inline=True)
      embed.add_field(name="Claim Role", value=f"<@&{claim_id}>" if claim_id else "Not set", inline=True)
      embed.add_field(name="Panel Colour", value=f"`#{colour}`", inline=True)
      embed.add_field(name="Welcome Message", value=str(welcome)[:900], inline=False)
      embed.set_footer(text="Nebula Manager • Panel Settings")
      await ctx.reply(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command()
    async def panelbanner(self, ctx, *, image_url: str):
      await ensure_mod(ctx, "manage_guild")
      if not image_url.startswith(("https://", "http://")):
        raise commands.BadArgument("Provide an image URL.")
      database.db.execute("INSERT INTO ticket_banners(guild_id,image_url) VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET image_url=excluded.image_url",
            (ctx.guild.id, image_url[:500]))
      database.db.commit()
      await ctx.reply("✅ Ticket panel banner saved. It will appear on newly posted panels.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TicketsCog(bot))
