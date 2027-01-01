"""Tests for the 24h automated cloud checkup worker and owner-only $checkup command."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"


@pytest.fixture(scope="module")
def checkup_bot(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("nebula_checkup_test")
    old_db = os.environ.get("BOT_DB_PATH")
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.environ["BOT_DB_PATH"] = str(tmp_dir / "checkup_qa.sqlite3")
    os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
    commands.Bot.run = lambda *a, **kw: None
    spec = importlib.util.spec_from_file_location("nebula_checkup_mod", str(BOT_PY))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nebula_checkup_mod"] = mod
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
    sys.modules.pop("nebula_checkup_mod", None)


def test_daily_checkup_detects_issues_and_stays_silent_when_healthy(checkup_bot, monkeypatch):
    import bot as bot_core
    import database
    from cogs import analytics

    # Set up clean healthy state isolated from repo root
    monkeypatch.setattr(database, "_PROJECT_ROOT", os.path.dirname(database.DB_PATH))
    backup_dir = os.path.join(os.path.dirname(database.DB_PATH), ".nebula_backups")
    os.makedirs(backup_dir, exist_ok=True)
    open(os.path.join(backup_dir, "moderation-20270101-000000.sqlite3"), "wb").close()

    running_task = MagicMock()
    running_task.done = MagicMock(return_value=False)
    for attr in analytics._EXPECTED_WORKERS:
        setattr(bot_core.bot, attr, running_task)

    owner = MagicMock()
    owner.send = AsyncMock()
    monkeypatch.setattr(bot_core.bot, "is_ready", lambda: True)
    monkeypatch.setattr(bot_core.bot, "get_user", lambda uid: owner)
    monkeypatch.setattr(bot_core, "_runtime_error_events", [])
    database._set_error_alert_enabled(True)
    database.db.execute("DELETE FROM ticket_config")
    database.db.execute("DELETE FROM bot_log_channels")
    database.db.execute("DELETE FROM action_log_channels")
    database.db.execute("DELETE FROM guild_settings")
    database.db.execute("DELETE FROM restock_settings")
    database.db.execute("DELETE FROM suggestion_settings")
    database.db.execute("DELETE FROM giveaways")
    database.db.execute("DELETE FROM reminders")
    database.db.execute("DELETE FROM tempbans")
    database.db.commit()

    # Fake healthy guild list
    monkeypatch.setattr(type(bot_core.bot), "guilds", property(lambda self: []))
    monkeypatch.setattr(type(bot_core.bot), "latency", property(lambda self: 0.042))
    monkeypatch.setattr(type(bot_core.bot), "persistent_views", property(lambda self: [1, 2, 3, 4, 5]))

    async def _exercise():
        # 1. Healthy -> check_gemini=False produces 0 issues and sends NO DM
        orig_run = analytics.run_daily_checkup
        monkeypatch.setattr(analytics, "run_daily_checkup", lambda: orig_run(check_gemini=False))
        sent = await analytics.send_daily_checkup_dm_if_needed()
        assert sent is False
        owner.send.assert_not_awaited()

        # 2. Inject real issues -> overdue giveaway + recent runtime error + dead worker
        database.db.execute(
            "INSERT INTO giveaways (guild_id, channel_id, message_id, prize, winners_count, ends_at, ended) "
            "VALUES (1, 2, 3, 'Nitro', 1, ?, 0)",
            (time.time() - 900,),
        )
        database.db.commit()
        bot_core._runtime_error_events.append((time.time(), "prefix:$ban", "KeyError", "boom"))
        dead_task = MagicMock()
        dead_task.done = MagicMock(return_value=True)
        setattr(bot_core.bot, "_auto_backup_task", dead_task)

        sent2 = await analytics.send_daily_checkup_dm_if_needed()
        assert sent2 is True
        owner.send.assert_awaited_once()
        emb = owner.send.call_args.kwargs["embed"]
        field_names = " ".join(f.name for f in emb.fields)
        assert "Stopped Workers" in field_names
        assert "Overdue Tasks" in field_names
        assert "Runtime Errors" in field_names

        # 3. $erroralertoff suppresses automated checkup DM
        owner.send.reset_mock()
        database._set_error_alert_enabled(False)
        sent3 = await analytics.send_daily_checkup_dm_if_needed()
        assert sent3 is False
        owner.send.assert_not_awaited()
        database._set_error_alert_enabled(True)

    asyncio.run(_exercise())


def test_checkup_command_owner_only(checkup_bot, monkeypatch):
    import database
    from cogs import analytics

    monkeypatch.setattr(analytics, "run_daily_checkup", AsyncMock(return_value=([], [("Gateway", "Connected")])))
    owner_id = database._get_error_alert_settings()[1]
    cog = analytics.AnalyticsCog(checkup_bot.bot)

    async def _exercise():
        # Non-owner denied
        bad_ctx = MagicMock()
        bad_ctx.guild = None
        bad_ctx.author = SimpleNamespace(id=123456)
        bad_ctx.reply = AsyncMock()
        await cog.checkup_command.callback(cog, bad_ctx)
        assert "Only the bot owner" in bad_ctx.reply.call_args.args[0]

        # Owner allowed
        ok_ctx = MagicMock()
        ok_ctx.guild = None
        ok_ctx.author = SimpleNamespace(id=owner_id)
        ok_ctx.typing = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)))
        ok_ctx.reply = AsyncMock()
        await cog.checkup_command.callback(cog, ok_ctx)
        emb = ok_ctx.reply.call_args.kwargs["embed"]
        assert "All Systems Healthy" in emb.title

    asyncio.run(_exercise())
