"""Litecoin wallet lookups, price quotes, and crypto currency conversion."""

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
from urllib.parse import quote
from bot import bot

LTC_SATOSHIS = 100_000_000

def is_plausible_ltc_address(address: str) -> bool:
  """Basic format check; the explorer API performs the authoritative validation."""
  address = address.strip()
  return (
    26 <= len(address) <= 90
    and (address.startswith("L") or address.startswith("M") or address.lower().startswith("ltc1"))
    and re.fullmatch(r"[A-Za-z0-9]+", address) is not None
  )

async def fetch_ltc_wallet(address: str) -> dict:
  """Fetch public on-chain wallet data from BlockCypher (values are satoshis)."""
  url = f"https://api.blockcypher.com/v1/ltc/main/addrs/{quote(address, safe='')}?limit=5&txlimit=5"
  timeout = aiohttp.ClientTimeout(total=12)
  async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "NebulaManager/1.0"}) as session:
    async with session.get(url) as response:
      if response.status >= 400:
        raise aiohttp.ClientResponseError(
          response.request_info,
          response.history,
          status=response.status,
          message=response.reason or "",
        )
      data = await response.json(content_type=None)
  return {
    "confirmed": int(data.get("balance", 0)),
    "unconfirmed": int(data.get("unconfirmed_balance", 0)),
    "final": int(data.get("final_balance", data.get("balance", 0))),
    "total_received": int(data.get("total_received", 0)),
    "transactions": data.get("txrefs", []) or [],
  }

async def fetch_ltc_market() -> tuple[float, float, float]:
  url = "https://api.coingecko.com/api/v3/simple/price?ids=litecoin&vs_currencies=usd,inr&include_24hr_change=true"
  timeout = aiohttp.ClientTimeout(total=12)
  async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "NebulaManager/1.0"}) as session:
    async with session.get(url) as response:
      if response.status >= 400:
        raise aiohttp.ClientResponseError(
          response.request_info,
          response.history,
          status=response.status,
          message=response.reason or "",
        )
      payload = await response.json(content_type=None)
  data = (payload or {}).get("litecoin", {})
  return float(data["usd"]), float(data["inr"]), float(data.get("usd_24h_change", 0.0))

def format_ltc(satoshis: int) -> str:
  return f"{satoshis / LTC_SATOSHIS:.8f} LTC"

def build_ltc_wallet_embed(address: str, balance: dict, market: tuple[float, float, float], label: str, show_transactions: bool = True) -> discord.Embed:
  usd, inr, change = market
  ltc_amount = balance["final"] / LTC_SATOSHIS
  embed = discord.Embed(title=f"🌌 NEBULA • LITECOIN WALLET", colour=_theme_colour("accent_primary"))
  embed.description = f"**{label}'s wallet overview**\n`{address}`"
  embed.add_field(name="WALLET VALUE", value=f"**${ltc_amount * usd:,.2f} USD**\n{format_ltc(balance['final'])}", inline=True)
  embed.add_field(name="LTC MARKET PRICE", value=f"**${usd:,.2f}**\n₹{inr:,.2f}", inline=True)
  change_icon = "🟢" if change >= 0 else "🔴"
  embed.add_field(name="24H PRICE CHANGE", value=f"{change_icon} **{change:+.2f}%**", inline=True)
  total_received_ltc = balance["total_received"] / LTC_SATOSHIS
  embed.add_field(
    name="TOTAL RECEIVED",
    value=f"**${total_received_ltc * usd:,.2f} USD**\n{total_received_ltc:.8f} LTC",
    inline=True,
  )
  embed.add_field(name="CONFIRMED", value=format_ltc(balance["confirmed"]), inline=True)
  embed.add_field(name="PENDING", value=format_ltc(balance["unconfirmed"]), inline=True)
  if show_transactions:
    txs = balance.get("transactions", [])[:5]
    if txs:
      lines = []
      for tx in txs:
        value_ltc = int(tx.get("value", 0)) / LTC_SATOSHIS
        value_usd = abs(value_ltc) * usd
        direction = "Received" if value_ltc >= 0 else "Sent"
        tx_hash = str(tx.get("tx_hash", ""))
        short_hash = (tx_hash[:10] + "…") if tx_hash else "Transaction"
        lines.append(f"• **{direction}:** ${value_usd:,.2f} USD · `{short_hash}`")
      embed.add_field(name="RECENT TRANSACTIONS", value="\n".join(lines), inline=False)
    else:
      embed.add_field(name="RECENT TRANSACTIONS", value="No recent transactions found.", inline=False)
  embed.set_footer(text="Public on-chain data • BlockCypher & CoinGecko • values may be delayed")
  return embed

class LTCWalletView(discord.ui.View):
  def __init__(self, owner_id: int, address: str, label: str, show_transactions: bool = True):
    super().__init__(timeout=300)
    self.owner_id = owner_id
    self.address = address
    self.label = label
    self.show_transactions = show_transactions

  @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary)
  async def refresh_wallet(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.user.id != self.owner_id:
      return await interaction.response.send_message("Only the wallet owner can refresh this display.", ephemeral=True)
    await interaction.response.defer()
    try:
      balance, market = await asyncio.gather(
        fetch_ltc_wallet(self.address),
        fetch_ltc_market(),
      )
      embed = build_ltc_wallet_embed(self.address, balance, market, self.label, self.show_transactions)
      await interaction.message.edit(embed=embed, view=self)
    except aiohttp.ClientResponseError as exc:
      message = "The Litecoin service is rate-limited. Try again shortly." if exc.status == 429 else f"The wallet service returned HTTP {exc.status}."
      await interaction.followup.send(f"⚠️ {message}", ephemeral=True)
    except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, ValueError, KeyError):
      await interaction.followup.send("⚠️ Couldn't refresh wallet data right now. Please try again later.", ephemeral=True)

async def send_ltc_address_balance(ctx, address: str, label: str = "Wallet", owner_id: Optional[int] = None, show_transactions: bool = True):
  address = address.strip()
  if not is_plausible_ltc_address(address):
    return await ctx.reply("❌ That doesn't look like a valid Litecoin address.", mention_author=False)
  try:
    balance, market = await asyncio.gather(
      fetch_ltc_wallet(address),
      fetch_ltc_market(),
    )
  except aiohttp.ClientResponseError as exc:
    if exc.status == 404:
      return await ctx.reply("❌ The Litecoin explorer couldn't find that address. Please check it and try again.", mention_author=False)
    if exc.status == 429:
      return await ctx.reply("⏳ Litecoin data service is rate-limited. Please try again shortly.", mention_author=False)
    return await ctx.reply(f"⚠️ Litecoin data service returned HTTP {exc.status}. Try again later.", mention_author=False)
  except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, ValueError, KeyError):
    return await ctx.reply("⚠️ Couldn't reach the Litecoin data services. Please try again later.", mention_author=False)
  embed = build_ltc_wallet_embed(address, balance, market, label, show_transactions)
  view = LTCWalletView(owner_id or ctx.author.id, address, label, show_transactions)
  await ctx.reply(embed=embed, view=view, mention_author=False)

async def send_ltc_balance(ctx, member: discord.Member):
  row = database.db.execute("SELECT address FROM litecoin_addresses WHERE user_id=?", (member.id,)).fetchone()
  if not row:
    return await ctx.reply(f"ℹ️ {member.mention} hasn't saved a Litecoin address. They can use `$setaddy <LTC address>`.", mention_author=False)
  await send_ltc_address_balance(ctx, row[0], member.display_name, owner_id=member.id, show_transactions=False)

_CONVERT_COIN_IDS = {
  "ltc": "litecoin",
  "litecoin": "litecoin",
  "btc": "bitcoin",
  "bitcoin": "bitcoin",
  "eth": "ethereum",
  "ethereum": "ethereum",
  "sol": "solana",
  "solana": "solana",
  "usdt": "tether",
}

_CONVERT_FIAT = {"usd", "inr"}

class LTCWalletCog(commands.Cog):
    """Litecoin wallet lookups, price quotes, and crypto currency conversion."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @discord.app_commands.describe(address='The public Litecoin address to check or save.')
    @commands.hybrid_command(name="setaddy", aliases=["setaddress"], description="Save or update your Litecoin address.")
    async def set_addy(self, ctx, address: str):
      address = address.strip()
      if not is_plausible_ltc_address(address):
        return await ctx.reply("❌ That doesn't look like a valid Litecoin address. Check it and try again.", mention_author=False)
      database.db.execute(
        "INSERT INTO litecoin_addresses (user_id, address, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET address=excluded.address, updated_at=excluded.updated_at",
        (ctx.author.id, address, time.time())
      )
      database.db.commit()
      await ctx.reply("✅ Your Litecoin address has been saved. Use `$addy` to view it and `$mybal` to check its balance.", mention_author=False)

    @discord.app_commands.describe(member='The server member this command applies to.')
    @commands.hybrid_command(name="addy", description="Show your or another member's saved Litecoin address.")
    async def addy(self, ctx, member: Optional[discord.Member] = None):
      member = member or ctx.author
      row = database.db.execute("SELECT address FROM litecoin_addresses WHERE user_id=?", (member.id,)).fetchone()
      if not row:
        return await ctx.reply(f"ℹ️ {member.mention} hasn't saved a Litecoin address yet.", mention_author=False)
      await ctx.reply(f"**Litecoin address • {member.display_name}**\n`{row[0]}`", mention_author=False)

    @commands.hybrid_command(name="mybal", description="Show your Litecoin wallet value and balance.")
    async def mybal(self, ctx):
      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()
      await send_ltc_balance(ctx, ctx.author)

    @discord.app_commands.describe(target='A saved-address member mention or a public Litecoin address.')
    @commands.hybrid_command(name="bal", description="Show a saved member wallet or a public Litecoin address balance.")
    async def bal(self, ctx, *, target: str):
      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()
      target = target.strip()

      # A member mention should load that member's saved address, not be
      # treated as though the mention text were a Litecoin address.
      mention_match = re.fullmatch(r"<@!?(\d+)>", target)
      mentioned_member = None
      if mention_match and ctx.guild:
        member_id = int(mention_match.group(1))
        mentioned_member = ctx.guild.get_member(member_id)
        if mentioned_member is None:
          try:
            mentioned_member = await ctx.guild.fetch_member(member_id)
          except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            mentioned_member = None

      if mentioned_member is not None:
        return await send_ltc_balance(ctx, mentioned_member)

      # Keep direct public-address lookup working as before. Hide transaction
      # history for both member lookups and direct-address lookups.
      await send_ltc_address_balance(
        ctx, target, "Wallet", owner_id=ctx.author.id, show_transactions=False
      )

    @commands.hybrid_command(name="ltcprice", description="Show the current Litecoin price in USD and INR.")
    async def ltc_price(self, ctx):
      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()
      url = "https://api.coingecko.com/api/v3/simple/price?ids=litecoin&vs_currencies=usd,inr"
      try:
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "NebulaManager/1.0"}) as session:
          async with session.get(url) as response:
            if response.status >= 400:
              raise aiohttp.ClientResponseError(response.request_info, response.history, status=response.status, message=response.reason or "")
            payload = await response.json(content_type=None)
        values = (payload or {}).get("litecoin", {})
        if "usd" not in values or "inr" not in values:
          raise ValueError("Price data unavailable")
        usd, inr = float(values["usd"]), float(values["inr"])
      except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, ValueError):
        return await ctx.reply("⚠️ Couldn't fetch the Litecoin price right now. Please try again later.")
      embed = discord.Embed(title="Ł Litecoin • Live Market Price", colour=_theme_colour("accent_primary"))
      embed.add_field(name="USD", value=f"**${usd:,.2f}**", inline=True)
      embed.add_field(name="INR", value=f"**₹{inr:,.2f}**", inline=True)
      embed.set_footer(text="Market quote from CoinGecko • may be delayed • not a guaranteed exchange rate")
      await ctx.reply(embed=embed, mention_author=False)

    @commands.command(name="convert", description="Convert live between Crypto (LTC/BTC/ETH/SOL/USDT) and INR/USD.", help="Convert live between Crypto (LTC/BTC/ETH/SOL/USDT) and INR/USD. Usage: `$convert 500 inr to ltc`.")
    async def convert_currency(self, ctx, *, expression: str):
      if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.defer()
      cleaned = re.sub(r"\s+", " ", (expression or "").strip().lower())
      m = re.fullmatch(r"(\d+(?:\.\d+)?)\s+([a-z]+)(?:\s+to)?\s+([a-z]+)", cleaned)
      if not m:
        return await ctx.reply("⚠️ Usage: `$convert 500 inr to ltc` or `$convert 0.5 ltc usd` (supports LTC, BTC, ETH, SOL, USDT, INR, USD).")
      amount = float(m.group(1))
      src, dst = m.group(2), m.group(3)
      if amount <= 0:
        return await ctx.reply("⚠️ Amount must be greater than `0`.")
      if src not in _CONVERT_COIN_IDS and src not in _CONVERT_FIAT:
        return await ctx.reply(f"⚠️ Unsupported source currency: `{src.upper()}`.")
      if dst not in _CONVERT_COIN_IDS and dst not in _CONVERT_FIAT:
        return await ctx.reply(f"⚠️ Unsupported target currency: `{dst.upper()}`.")
      if src == dst:
        return await ctx.reply(f"💱 `{amount:g} {src.upper()}` = **`{amount:,.6f} {dst.upper()}`**")

      coin_ids = set()
      if src in _CONVERT_COIN_IDS:
        coin_ids.add(_CONVERT_COIN_IDS[src])
      if dst in _CONVERT_COIN_IDS:
        coin_ids.add(_CONVERT_COIN_IDS[dst])
      if not coin_ids:
        coin_ids.add("tether")  # pivot for USD <-> INR
      url = f"https://api.coingecko.com/api/v3/simple/price?ids={','.join(sorted(coin_ids))}&vs_currencies=usd,inr"
      try:
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "NebulaManager/1.0"}) as session:
          async with session.get(url) as response:
            if response.status >= 400:
              raise aiohttp.ClientResponseError(response.request_info, response.history, status=response.status, message=response.reason or "")
            data = await response.json(content_type=None)
      except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, ValueError):
        return await ctx.reply("⚠️ Couldn't fetch live exchange rates right now. Please try again later.")

      def _to_usd(val: float, cur: str) -> float:
        if cur == "usd":
          return val
        if cur == "inr":
          ref = data.get("tether") or next(iter(data.values()), {})
          return val * (float(ref["usd"]) / float(ref["inr"]))
        return val * float(data[_CONVERT_COIN_IDS[cur]]["usd"])

      def _from_usd(usd_val: float, cur: str) -> float:
        if cur == "usd":
          return usd_val
        if cur == "inr":
          ref = data.get("tether") or next(iter(data.values()), {})
          return usd_val * (float(ref["inr"]) / float(ref["usd"]))
        return usd_val / float(data[_CONVERT_COIN_IDS[cur]]["usd"])

      try:
        result = _from_usd(_to_usd(amount, src), dst)
      except (KeyError, ZeroDivisionError, TypeError, ValueError):
        return await ctx.reply("⚠️ Rate data for one of those currencies is currently unavailable.")
      fmt = f"{result:,.2f}" if dst in _CONVERT_FIAT else f"{result:,.6f}"
      embed = discord.Embed(title="💱 Live Currency Conversion", colour=_theme_colour("accent_primary"))
      embed.add_field(name="From", value=f"**{amount:,.6f} {src.upper()}**" if src not in _CONVERT_FIAT else f"**{amount:,.2f} {src.upper()}**", inline=True)
      embed.add_field(name="To", value=f"**{fmt} {dst.upper()}**", inline=True)
      embed.set_footer(text="Market quote from CoinGecko • may be delayed • not a guaranteed exchange rate")
      await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LTCWalletCog(bot))
