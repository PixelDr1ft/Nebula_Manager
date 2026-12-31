"""Tests for the $dlt channel deletion command with 5-second countdown and Cancel button."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"


@pytest.fixture(scope="module")
def dlt_bot(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("nebula_dlt_test")
    old_db = os.environ.get("BOT_DB_PATH")
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.environ["BOT_DB_PATH"] = str(tmp_dir / "dlt_qa.sqlite3")
    os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
    commands.Bot.run = lambda *a, **kw: None
    spec = importlib.util.spec_from_file_location("nebula_dlt_mod", str(BOT_PY))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nebula_dlt_mod"] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        commands.Bot.run = orig_run
        if old_token is None:
            os.environ.pop("DISCORD_TOKEN", None)
        else:
            os.environ["DISCORD_TOKEN"] = old_token
    yield mod
    try:
        import database
        database.db.close()
    except Exception:
        pass
    if old_db is None:
        os.environ.pop("BOT_DB_PATH", None)
    else:
        os.environ["BOT_DB_PATH"] = old_db
    sys.modules.pop("nebula_dlt_mod", None)


def _make_channel(cid: int, name: str, *, can_manage: bool = True):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = cid
    ch.name = name
    ch.mention = f"<#{cid}>"
    ch.delete = AsyncMock()
    ch.permissions_for = MagicMock(return_value=discord.Permissions(manage_channels=can_manage))
    return ch


def _make_ctx(guild, author, channel, status_msg):
    ctx = MagicMock()
    ctx.guild = guild
    ctx.author = author
    ctx.channel = channel
    ctx.command = SimpleNamespace(name="dlt")
    ctx.reply = AsyncMock(return_value=status_msg)
    return ctx


def test_dlt_registration_and_permission(dlt_bot):
    cmd = dlt_bot.bot.get_command("dlt")
    assert cmd is not None
    assert dlt_bot.command_default_permission(cmd) == "manage_channels"


def test_dlt_cancels_cleanly_and_blocks_unauthorized_cancel(dlt_bot):
    from cogs import moderation

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111222
    guild.owner_id = 999
    guild.me = MagicMock()
    author = MagicMock(spec=discord.Member)
    author.id = 100
    author.guild = guild
    author.roles = []
    author.guild_permissions = discord.Permissions(manage_channels=True)
    author.__str__ = lambda self: "ModUser#0001"
    stranger = MagicMock(spec=discord.Member)
    stranger.id = 200
    stranger.guild = guild
    stranger.roles = []
    stranger.guild_permissions = discord.Permissions.none()

    ch = _make_channel(5001, "temp-chat")
    status_msg = MagicMock()
    status_msg.edit = AsyncMock()
    ctx = _make_ctx(guild, author, ch, status_msg)

    async def _exercise():
        moderation.pending_channel_deletions.clear()
        cog = moderation.ModerationCog(dlt_bot.bot)
        await cog.dlt.callback(cog, ctx, channel=None)  # defaults to ctx.channel
        assert ch.id in moderation.pending_channel_deletions
        view = ctx.reply.call_args.kwargs["view"]
        assert isinstance(view, moderation.ChannelDeleteCountdownView)

        # Duplicate invocation blocked
        await cog.dlt.callback(cog, ctx, channel=ch)
        assert "already counting down" in ctx.reply.call_args.args[0]

        # Unauthorized user cannot cancel
        bad_inter = MagicMock()
        bad_inter.user = stranger
        bad_inter.response = MagicMock(send_message=AsyncMock())
        await view.cancel_button.callback(bad_inter)
        assert "Only the person" in bad_inter.response.send_message.call_args.args[0]
        assert not moderation.pending_channel_deletions[ch.id].done()

        # Authorized caller cancels -> channel is NOT deleted
        ok_inter = MagicMock()
        ok_inter.user = author
        ok_inter.response = MagicMock(edit_message=AsyncMock(), send_message=AsyncMock())
        await view.cancel_button.callback(ok_inter)
        await asyncio.sleep(0.05)
        ch.delete.assert_not_awaited()
        assert ch.id not in moderation.pending_channel_deletions
        assert "Cancelled" in ok_inter.response.edit_message.call_args.kwargs["embed"].title

    asyncio.run(_exercise())


def test_dlt_deletes_target_channel_after_5s_countdown(dlt_bot, monkeypatch):
    from cogs import moderation

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111222
    guild.owner_id = 999
    guild.me = MagicMock()
    author = MagicMock(spec=discord.Member)
    author.id = 100
    author.guild = guild
    author.roles = []
    author.mention = "<@100>"
    author.guild_permissions = discord.Permissions(manage_channels=True)
    author.__str__ = lambda self: "ModUser#0001"

    current_ch = _make_channel(6001, "commands")
    target_ch = _make_channel(6002, "old-channel")
    status_msg = MagicMock()
    status_msg.edit = AsyncMock()
    ctx = _make_ctx(guild, author, current_ch, status_msg)

    recorded_sleeps = []

    async def fake_sleep(secs):
        recorded_sleeps.append(secs)

    monkeypatch.setattr(moderation.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(moderation, "send_action_log", AsyncMock())

    async def _exercise():
        moderation.pending_channel_deletions.clear()
        cog = moderation.ModerationCog(dlt_bot.bot)
        await cog.dlt.callback(cog, ctx, channel=target_ch)
        task = moderation.pending_channel_deletions[target_ch.id]
        await task
        assert recorded_sleeps == [5]
        target_ch.delete.assert_awaited_once()
        current_ch.delete.assert_not_awaited()
        assert "Channel Deleted" in status_msg.edit.call_args.kwargs["embed"].title
        assert target_ch.id not in moderation.pending_channel_deletions

    asyncio.run(_exercise())
