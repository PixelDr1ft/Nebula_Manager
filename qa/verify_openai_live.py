"""Safe live OpenAI API verification for Nebula Manager QA (runs on qa branch only, never prints secrets)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def _load_bot_isolated():
    tmp_dir = tempfile.mkdtemp(prefix="nebula_live_openai_")
    (pathlib.Path(tmp_dir) / "moderation.sqlite3").touch()
    old_cwd = pathlib.Path.cwd()
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.chdir(tmp_dir)
    os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
    commands.Bot.run = lambda *a, **kw: None
    try:
        spec = importlib.util.spec_from_file_location("nebula_bot_live_openai", str(BOT_PY))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        commands.Bot.run = orig_run
        os.chdir(old_cwd)
        if old_token is None:
            os.environ.pop("DISCORD_TOKEN", None)
        else:
            os.environ["DISCORD_TOKEN"] = old_token


def _make_mock_ctx(bot_mod):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 999000111222333444
    guild.name = "QA Live OpenAI Server"
    guild.owner_id = 1390380473913573426
    guild.me = MagicMock()
    guild.me.top_role = SimpleNamespace(position=100)
    guild.roles = []
    guild.text_channels = []
    guild.channels = []
    guild.get_channel = MagicMock(return_value=None)
    guild.get_role = MagicMock(return_value=None)

    author = MagicMock(spec=discord.Member)
    author.id = 1390380473913573426
    author.guild = guild
    author.display_name = "QAOwner"
    author.name = "qaowner"
    author.mention = f"<@{author.id}>"
    author.bot = False
    author.roles = []
    author.top_role = SimpleNamespace(position=50)
    author.guild_permissions = discord.Permissions.all()

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 1523349331745181817
    channel.name = "general"
    channel.category_id = None
    channel.mention = "<#1523349331745181817>"
    channel.send = AsyncMock()
    channel.typing = MagicMock(
        return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=None),
            __aexit__=AsyncMock(return_value=False),
        )
    )

    ctx = MagicMock()
    ctx.bot = bot_mod.bot
    ctx.guild = guild
    ctx.author = author
    ctx.channel = channel
    ctx.prefix = "$"
    ctx.clean_prefix = "$"
    ctx.message = MagicMock()
    ctx.message.mentions = []
    ctx.message.attachments = []
    ctx.message.reference = None
    ctx.message.delete = AsyncMock()
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock()
    ctx.defer = AsyncMock()
    ctx.typing = channel.typing
    ctx.interaction = None
    return ctx


async def _run_checks() -> dict:
    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return {"status": "skipped", "reason": "OPENAI_API_KEY is not configured in environment."}

    # Ensure OpenAI path is tested directly without Gemini overriding it
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("OPENAI_BASE_URL", None)
    os.environ.pop("GEMINI_MODEL", None)
    os.environ.pop("OPENAI_MODEL", None)

    bot_mod = _load_bot_isolated()
    from openai import AsyncOpenAI

    results: dict = {
        "status": "passed",
        "secret_present": True,
        "default_model": bot_mod.DEFAULT_OPENAI_MODEL,
        "checks": {},
    }

    # 1. Real OpenAI models.list() authentication & model availability
    client = AsyncOpenAI(api_key=api_key, timeout=15.0, max_retries=0)
    try:
        models_page = await client.models.list()
        model_ids = [getattr(m, "id", "") for m in (getattr(models_page, "data", models_page) or [])]
        results["checks"]["models_list"] = {
            "status": "PASS",
            "http_status": 200,
            "model_count": len(model_ids),
            "default_model_available": bot_mod.DEFAULT_OPENAI_MODEL in model_ids,
        }
    except Exception as exc:
        results["status"] = "failed"
        results["checks"]["models_list"] = {
            "status": "FAIL",
            "error": bot_mod._sanitize_ai_error_text(f"{type(exc).__name__}: {exc}"),
        }
        return results

    # 2. Real OpenAI completion via Nebula_manager._run_ai_completion
    ctx = _make_mock_ctx(bot_mod)
    try:
        reply = await bot_mod._run_ai_completion(ctx.guild, "Reply with exactly: OK", allow_tools=False)
        results["checks"]["run_ai_completion_default"] = {
            "status": "PASS" if reply else "FAIL",
            "model": bot_mod.DEFAULT_OPENAI_MODEL,
            "response_preview": bot_mod._sanitize_ai_error_text(reply[:80]),
        }
    except Exception as exc:
        results["status"] = "failed"
        results["checks"]["run_ai_completion_default"] = {
            "status": "FAIL",
            "error": bot_mod._sanitize_ai_error_text(f"{type(exc).__name__}: {exc}"),
        }

    # 3. Real OpenAI HTTP 404 handling on nonexistent model
    os.environ["OPENAI_MODEL"] = "gpt-nonexistent-qa-check-999"
    try:
        await bot_mod._run_ai_completion(ctx.guild, "hi", allow_tools=False)
        results["checks"]["real_http_404_model"] = {"status": "FAIL", "error": "Expected AIUserFacingError"}
        results["status"] = "failed"
    except bot_mod.AIUserFacingError as exc:
        err_text = str(exc)
        ok = "openai" in err_text.casefold() and ("404" in err_text or "not be found" in err_text.casefold())
        results["checks"]["real_http_404_model"] = {
            "status": "PASS" if ok else "FAIL",
            "user_message": bot_mod._sanitize_ai_error_text(err_text),
        }
        if not ok:
            results["status"] = "failed"
    finally:
        os.environ.pop("OPENAI_MODEL", None)

    # 4. Real OpenAI $aistatus check
    await bot_mod.ai_status.callback(ctx)
    embed = ctx.reply.call_args.kwargs["embed"]
    model_field = next(f for f in embed.fields if f.name == "Model")
    results["checks"]["aistatus_real_env"] = {
        "status": "PASS" if bot_mod.DEFAULT_OPENAI_MODEL in model_field.value else "FAIL",
        "reported_model": model_field.value,
    }

    # 5. Real OpenAI writer commands (_generate_ai_writer_text)
    try:
        writer_reply = await bot_mod._generate_ai_writer_text(
            ctx.guild,
            "Server maintenance at 10 PM UTC for 10 minutes.",
            "Rewrite into 1 concise sentence under 150 chars.",
            max_tokens=80,
        )
        results["checks"]["generate_ai_writer_text"] = {
            "status": "PASS" if writer_reply else "FAIL",
            "response_preview": bot_mod._sanitize_ai_error_text(writer_reply[:120]),
        }
    except Exception as exc:
        results["status"] = "failed"
        results["checks"]["generate_ai_writer_text"] = {
            "status": "FAIL",
            "error": bot_mod._sanitize_ai_error_text(f"{type(exc).__name__}: {exc}"),
        }

    return results


def main() -> int:
    report = asyncio.run(_run_checks())
    out_path = REPORT_DIR / "openai_live_api_report.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"OPENAI_LIVE_VERIFY: status={report['status']} checks={list(report.get('checks', {}).keys())}")
    return 0 if report["status"] in {"passed", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
