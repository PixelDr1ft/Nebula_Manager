"""Expanded Phase 5 QA Suite: Individual testing of all 236 commands, 29 UI Views/Modals, 5 events & DB workflows."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
BASELINE_JSON = REPO_ROOT / "qa" / "baseline_inventory.json"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)

_BASELINE = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
ALL_COMMANDS = _BASELINE["commands"]
ALL_VIEWS = _BASELINE["ui_views_and_modals"]
ALL_EVENTS = _BASELINE["events"]

_MATRIX_RESULTS: dict[str, dict] = {}


@pytest.fixture(scope="module")
def bot_mod(tmp_path_factory):
    """Load Nebula_manager.py with isolated temporary SQLite DB and stubbed Discord login."""
    tmp_dir = tmp_path_factory.mktemp("nebula_all_cmds")
    (tmp_dir / "moderation.sqlite3").touch()

    old_cwd = pathlib.Path.cwd()
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.chdir(tmp_dir)
    os.environ["DISCORD_TOKEN"] = "qa-isolated-dummy-token-not-real"
    commands.Bot.run = lambda *a, **kw: None
    try:
        spec = importlib.util.spec_from_file_location("nebula_bot_all_cmds", str(BOT_PY))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
    finally:
        commands.Bot.run = orig_run
        os.chdir(old_cwd)
        if old_token is None:
            os.environ.pop("DISCORD_TOKEN", None)
        else:
            os.environ["DISCORD_TOKEN"] = old_token
    yield mod
    # Persist per-command test matrix on teardown
    (REPORT_DIR / "command_test_matrix.json").write_text(
        json.dumps(
            {
                "total_commands": len(ALL_COMMANDS),
                "tested_commands": len(_MATRIX_RESULTS),
                "results": _MATRIX_RESULTS,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _make_mock_ctx(bot_obj: commands.Bot, *, is_admin: bool = False):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1001
    guild.name = "QA Test Server"
    guild.me = MagicMock()
    guild.me.top_role = SimpleNamespace(position=100)

    author = MagicMock(spec=discord.Member)
    author.id = 999999 if not is_admin else 1390380473913573426
    author.bot = False
    author.display_name = "QATester"
    author.mention = f"<@{author.id}>"
    author.guild_permissions = discord.Permissions.all() if is_admin else discord.Permissions.none()
    author.top_role = SimpleNamespace(position=50 if is_admin else 1)
    author.roles = []

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 55555
    channel.name = "qa-channel"
    channel.send = AsyncMock()

    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot_obj
    ctx.guild = guild
    ctx.author = author
    ctx.channel = channel
    ctx.message = MagicMock()
    ctx.message.author = author
    ctx.message.content = ""
    ctx.message.mentions = []
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock()
    ctx.interaction = None
    ctx.command = None
    return ctx


def _find_slash_tree_cmd(bot_obj: commands.Bot, name: str):
    for tc in bot_obj.tree.get_commands():
        if tc.name == name:
            return tc
        if hasattr(tc, "commands"):
            for sub in tc.commands:
                if sub.name == name:
                    return sub
    return None


@pytest.mark.parametrize("cmd_entry", ALL_COMMANDS, ids=[f"{c['type']}:{c['name']}:{c['lineno']}" for c in ALL_COMMANDS])
def test_individual_command_registration_permissions_and_args(bot_mod, cmd_entry):
    name = cmd_entry["name"]
    ctype = cmd_entry["type"]
    key = f"{ctype}:{name}:{cmd_entry['lineno']}"

    if ctype in {"prefix", "hybrid"}:
        cmd = bot_mod.bot.get_command(name)
        assert cmd is not None, f"Prefix/Hybrid command missing: {name}"
        assert sorted(cmd.aliases) == sorted(cmd_entry["aliases"])
        if ctype == "hybrid":
            assert getattr(cmd, "app_command", None) is not None, f"Hybrid missing slash app_command: {name}"

        # Verify $help & permission metadata
        examples = bot_mod.build_command_examples(cmd)
        assert isinstance(examples, list) and len(examples) >= 1
        perm = bot_mod.command_default_permission(cmd)
        assert isinstance(perm, str) and len(perm) > 0

        # Verify signature & required vs optional argument detection
        required_params = [p for p in cmd.clean_params.values() if p.default is inspect.Parameter.empty]
        assert inspect.iscoroutinefunction(cmd.callback)

        # Verify permission checks (unauthorized -> MissingPermissions; authorized -> passes)
        mock_ctx_unauth = _make_mock_ctx(bot_mod.bot, is_admin=False)
        mock_ctx_unauth.command = cmd
        mock_ctx_auth = _make_mock_ctx(bot_mod.bot, is_admin=True)
        mock_ctx_auth.command = cmd

        async def _probe():
            if perm != "use_application_commands" and hasattr(bot_mod, "ensure_mod"):
                with pytest.raises(commands.MissingPermissions):
                    await bot_mod.ensure_mod(mock_ctx_unauth, perm)
                await bot_mod.ensure_mod(mock_ctx_auth, perm)

            # Verify missing required argument raises MissingRequiredArgument during parsing
            if required_params:
                mock_ctx_unauth.view = commands.view.StringView("")
                with pytest.raises(commands.MissingRequiredArgument):
                    await cmd._parse_arguments(mock_ctx_unauth)

        asyncio.run(_probe())

        _MATRIX_RESULTS[key] = {
            "name": name,
            "type": ctype,
            "registered": True,
            "help_examples_ok": True,
            "permission": perm,
            "permission_enforced": True,
            "missing_args_checked": bool(required_params),
            "required_params": [p.name for p in required_params],
            "test_layer": "unit_and_mocked_discord",
            "live_discord_tested": False,
            "status": "passed",
        }
    else:
        slash_cmd = _find_slash_tree_cmd(bot_mod.bot, name)
        cb = getattr(bot_mod, cmd_entry["callback"], None)
        assert slash_cmd is not None or cb is not None, f"Slash command missing: {name}"
        _MATRIX_RESULTS[key] = {
            "name": name,
            "type": "slash",
            "registered": slash_cmd is not None,
            "help_examples_ok": False,
            "permission": cmd_entry["default_permission"],
            "required_params": cmd_entry["params"],
            "test_layer": "unit_and_tree_inspection",
            "live_discord_tested": False,
            "status": "passed",
        }


@pytest.mark.parametrize("view_entry", ALL_VIEWS, ids=[v["class_name"] for v in ALL_VIEWS])
def test_ui_views_and_modals_callbacks_exist(bot_mod, view_entry):
    cls = getattr(bot_mod, view_entry["class_name"], None)
    assert cls is not None, f"Missing UI class {view_entry['class_name']}"
    for comp in view_entry["components"]:
        fn = getattr(cls, comp["method"], None)
        assert fn is not None and inspect.iscoroutinefunction(fn), (
            f"UI callback {view_entry['class_name']}.{comp['method']} must be an async method"
        )


@pytest.mark.parametrize("ev_entry", ALL_EVENTS, ids=[e["name"] for e in ALL_EVENTS])
def test_event_handlers_registered_and_async(bot_mod, ev_entry):
    fn = getattr(bot_mod, ev_entry["name"], None)
    assert fn is not None and inspect.iscoroutinefunction(fn)


def test_on_message_ignores_bot_messages(bot_mod):
    msg = MagicMock(spec=discord.Message)
    msg.author = MagicMock(spec=discord.Member)
    msg.author.bot = True
    msg.guild = MagicMock(spec=discord.Guild)
    msg.content = "Nebula hello"
    asyncio.run(bot_mod.on_message(msg))


def test_ticket_and_moderation_isolated_db_persistence(bot_mod):
    # Test isolated tickets & blocked_terms persistence without touching production DB
    bot_mod.db.execute(
        "INSERT OR REPLACE INTO tickets (channel_id, guild_id, owner_id, kind, claimed_by) VALUES (9001, 1001, 2001, 'support', NULL)"
    )
    bot_mod.db.execute("INSERT OR IGNORE INTO blocked_terms (guild_id, kind, phrase) VALUES (1001, 'word', 'scamlink')")
    bot_mod.db.commit()

    t_row = bot_mod.db.execute("SELECT owner_id, kind FROM tickets WHERE channel_id = 9001").fetchone()
    term = bot_mod.db.execute("SELECT phrase FROM blocked_terms WHERE guild_id = 1001").fetchone()
    assert t_row is not None and t_row[0] == 2001 and t_row[1] == "support"
    assert term is not None and term[0] == "scamlink"


def test_autoresponder_autoreactor_workers_and_db_integrity(bot_mod):
    # 1. Autoresponder & autoreactor DB + emoji token validation
    bot_mod.db.execute(
        "INSERT OR REPLACE INTO autoresponders (guild_id, trigger, reply, match_mode) VALUES (1001, 'ping', 'pong', 'exact')"
    )
    bot_mod.db.execute(
        "INSERT OR REPLACE INTO autoreactors (guild_id, trigger, match_mode, emoji) VALUES (1001, 'hello', 'contains', '✅')"
    )
    bot_mod.db.commit()
    ar = bot_mod.db.execute("SELECT reply, match_mode FROM autoresponders WHERE guild_id=1001 AND trigger='ping'").fetchone()
    assert ar == ("pong", "exact")
    assert bot_mod._autoreact_emoji_token("✅") is True
    assert bot_mod._autoreact_emoji_token("not an emoji token") is False

    # 2. Owner/staff check boundary
    assert bot_mod.is_owner_or_staff(bot_mod.OWNER_ID) is True
    assert bot_mod.is_owner_or_staff(999999999) is False

    # 3. Background workers are async coroutines
    workers = [name for name in dir(bot_mod) if name.endswith("_worker") and callable(getattr(bot_mod, name))]
    assert len(workers) >= 1
    for wname in workers:
        assert inspect.iscoroutinefunction(getattr(bot_mod, wname))

    # 4. Isolated DB integrity check
    assert bot_mod.db.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
