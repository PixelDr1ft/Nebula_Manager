"""Comprehensive OpenAI / AI command, interaction, compatibility, and error-handling tests."""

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
def bot_mod(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("openai_qa")
    (tmp_dir / "moderation.sqlite3").touch()
    old_cwd = pathlib.Path.cwd()
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.chdir(tmp_dir)
    os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
    commands.Bot.run = lambda *a, **kw: None
    spec = importlib.util.spec_from_file_location("nebula_bot_openai_qa", str(BOT_PY))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nebula_bot_openai_qa"] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        commands.Bot.run = orig_run
        os.chdir(old_cwd)
        if old_token is None:
            os.environ.pop("DISCORD_TOKEN", None)
        else:
            os.environ["DISCORD_TOKEN"] = old_token
    yield mod
    sys.modules.pop("nebula_bot_openai_qa", None)


def _make_ctx(bot_mod, *, is_owner=False, is_admin=False, interaction=False):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 888888888888888888
    guild.name = "QA OpenAI Server"
    guild.owner_id = 1390380473913573426
    guild.me = MagicMock()
    guild.me.top_role = SimpleNamespace(position=100)
    guild.roles = []
    guild.text_channels = []
    guild.channels = []
    guild.get_channel = MagicMock(return_value=None)
    guild.get_role = MagicMock(return_value=None)

    author = MagicMock(spec=discord.Member)
    author.id = 1390380473913573426 if is_owner else 777777777777777777
    author.guild = guild
    author.display_name = "QAUser"
    author.name = "qauser"
    author.mention = f"<@{author.id}>"
    author.bot = False
    author.roles = []
    author.top_role = SimpleNamespace(position=50 if is_admin else 1)
    perms = discord.Permissions.all() if is_admin else discord.Permissions.none()
    author.guild_permissions = perms

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 1523349331745181817
    channel.name = "general"
    channel.category_id = None
    channel.mention = "<#1523349331745181817>"
    channel.send = AsyncMock()
    channel.typing = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)))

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
    if interaction:
        inter = MagicMock()
        inter.response = MagicMock()
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        ctx.interaction = inter
    else:
        ctx.interaction = None
    return ctx


def _make_api_exc(status_code: int, message: str, body: dict | None = None):
    from openai import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        AuthenticationError,
        BadRequestError,
        InternalServerError,
        NotFoundError,
        PermissionDeniedError,
        RateLimitError,
    )

    req = MagicMock()
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = message
    resp.headers = {}
    resp.json.return_value = body or {"error": {"message": message}}
    cls_map = {
        400: BadRequestError,
        401: AuthenticationError,
        403: PermissionDeniedError,
        404: NotFoundError,
        429: RateLimitError,
        500: InternalServerError,
        503: InternalServerError,
    }
    exc_cls = cls_map.get(status_code, APIStatusError)
    return exc_cls(message, response=resp, body=body or {"error": {"message": message}})


def _completion_response(content: str = "OK", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def test_openai_sdk_and_base_url_compatibility(bot_mod):
    import openai

    assert hasattr(openai, "AsyncOpenAI")
    assert bot_mod._normalize_ai_base_url("", using_gemini=False) == ""
    assert bot_mod._normalize_ai_base_url("https://api.openai.com/v1", using_gemini=False) == "https://api.openai.com/v1/"
    assert bot_mod._normalize_ai_base_url("", using_gemini=True) == bot_mod.GEMINI_OPENAI_BASE_URL
    assert bot_mod._normalize_ai_base_url("https://generativelanguage.googleapis.com", using_gemini=True) == bot_mod.GEMINI_OPENAI_BASE_URL


def test_openai_secret_redaction(bot_mod, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-unit-test-key-99999")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDummySecretValue123456")
    raw = "Auth failed: Bearer sk-secret-unit-test-key-99999 and AIzaSyDummySecretValue123456 ?key=abc123"
    cleaned = bot_mod._sanitize_ai_error_text(raw)
    assert "sk-secret-unit-test-key-99999" not in cleaned
    assert "AIzaSyDummySecretValue123456" not in cleaned
    assert "Bearer [REDACTED]" in cleaned
    assert "key=[REDACTED]" in cleaned


@pytest.mark.parametrize(
    "status_code,body_msg,expected_fragment",
    [
        (400, "Invalid parameter: messages", "openai ai request was rejected as invalid (http 400)"),
        (400, "User location is not supported for the API use.", "hosting region (http 400"),
        (401, "Incorrect API key provided", "rejected as invalid (http 401)"),
        (403, "Country, region, or territory not supported", "was denied (http 403)"),
        (404, "The model `gpt-nonexistent` does not exist", "could not be found (http 404)"),
        (429, "You exceeded your current quota, insufficient_quota", "quota is exhausted"),
        (500, "The server had an error while processing your request", "temporarily unavailable (http 500)"),
        (503, "Service unavailable", "temporarily unavailable (http 503)"),
    ],
)
def test_openai_http_error_matrix(bot_mod, monkeypatch, status_code, body_msg, expected_fragment):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setattr(bot_mod.asyncio, "sleep", AsyncMock())

    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=_make_api_exc(status_code, body_msg))
    monkeypatch.setattr(bot_mod, "_get_ai_client", lambda k, b: (fake_client, (k, b)))

    ctx = _make_ctx(bot_mod)
    with pytest.raises(bot_mod.AIUserFacingError) as exc_info:
        asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))
    assert expected_fragment in str(exc_info.value).casefold()


def test_openai_http_400_max_tokens_and_temperature_adaptation(bot_mod, monkeypatch):
    """Regression test: HTTP 400 for max_tokens/temperature on OpenAI reasoning models adapts cleanly."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")
    monkeypatch.setenv("OPENAI_MODEL", "o3-mini")

    seen_calls = []

    async def fake_create(**kwargs):
        seen_calls.append(dict(kwargs))
        if "max_tokens" in kwargs:
            raise _make_api_exc(400, "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.")
        if "temperature" in kwargs:
            raise _make_api_exc(400, "Unsupported value: 'temperature' does not support 0.4 with this model.")
        return _completion_response("Adapted OK")

    fake_client = MagicMock()
    fake_client.chat.completions.create = fake_create
    monkeypatch.setattr(bot_mod, "_get_ai_client", lambda k, b: (fake_client, (k, b)))

    ctx = _make_ctx(bot_mod)
    reply = asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))
    assert reply == "Adapted OK"
    assert len(seen_calls) == 3
    assert "max_tokens" in seen_calls[0]
    assert "max_completion_tokens" in seen_calls[1] and "max_tokens" not in seen_calls[1]
    assert "temperature" not in seen_calls[2]


def test_openai_timeout_and_empty_response(bot_mod, monkeypatch):
    from openai import APITimeoutError

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")
    monkeypatch.setattr(bot_mod.asyncio, "sleep", AsyncMock())

    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=APITimeoutError(request=MagicMock()))
    monkeypatch.setattr(bot_mod, "_get_ai_client", lambda k, b: (fake_client, (k, b)))

    ctx = _make_ctx(bot_mod)
    with pytest.raises(bot_mod.AIUserFacingError) as exc_info:
        asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))
    assert "timed out" in str(exc_info.value).casefold()

    fake_client.chat.completions.create = AsyncMock(return_value=SimpleNamespace(choices=[]))
    with pytest.raises(bot_mod.AIUserFacingError) as exc_info2:
        asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))
    assert "did not return a response" in str(exc_info2.value).casefold()


def test_aistatus_reports_openai_default_model_when_openai_configured(bot_mod, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")

    ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.ai_status.callback(ctx))
    embed = ctx.reply.call_args.kwargs["embed"]
    model_field = next(f for f in embed.fields if f.name == "Model")
    assert bot_mod.DEFAULT_OPENAI_MODEL in model_field.value


def test_all_ai_commands_individually(bot_mod, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")

    # 1. aion & aioff (owner vs non-owner)
    unauth_ctx = _make_ctx(bot_mod, is_owner=False, is_admin=False)
    asyncio.run(bot_mod.ai_on.callback(unauth_ctx, target=None))
    assert "Permission Denied" in unauth_ctx.reply.call_args.kwargs["embed"].title

    owner_ctx = _make_ctx(bot_mod, is_owner=True, is_admin=True)
    asyncio.run(bot_mod.ai_off.callback(owner_ctx, target=None))
    assert not bot_mod.ai_server_is_enabled(owner_ctx.guild.id)
    asyncio.run(bot_mod.ai_on.callback(owner_ctx, target="all"))
    assert bot_mod.ai_server_is_enabled(owner_ctx.guild.id)

    # 2. ai ($ai / /ai)
    monkeypatch.setattr(bot_mod, "_run_ai_completion", AsyncMock(return_value="OpenAI reply OK"))
    ai_ctx = _make_ctx(bot_mod)
    asyncio.run(bot_mod.ai_assistant.callback(ai_ctx, question="hi"))
    assert ai_ctx.send.called or ai_ctx.reply.called

    # 3. sayai
    monkeypatch.setattr(bot_mod, "_generate_ai_writer_text", AsyncMock(return_value="Polished announcement"))
    monkeypatch.setattr(bot_mod, "_send_say_style_message", AsyncMock())
    say_ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.sayai.callback(say_ctx, prompt="rough notes"))
    assert bot_mod._send_say_style_message.called

    # 4. anai (alias announceai)
    assert "announceai" in bot_mod.anai.aliases
    an_ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.anai.callback(an_ctx, prompt="maintenance tonight"))
    assert an_ctx.channel.send.called

    # 5. pollai
    monkeypatch.setattr(
        bot_mod,
        "_generate_ai_writer_text",
        AsyncMock(return_value="DURATION: 2h\nQUESTION: Best flavor?\nOPTIONS:\n- Vanilla\n- Chocolate"),
    )
    monkeypatch.setattr(bot_mod, "_create_and_start_poll", AsyncMock())
    poll_ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.pollai.callback(poll_ctx, notes="2h best flavor"))
    assert bot_mod._create_and_start_poll.called

    # 6. restockai
    monkeypatch.setattr(
        bot_mod,
        "_generate_ai_writer_text",
        AsyncMock(return_value="PRODUCT: Nitro\nDURATION: 1m\nPRICE: $5\nNOTE: Open a ticket."),
    )
    monkeypatch.setattr(bot_mod, "_post_restock_announcement", AsyncMock())
    restock_ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.restockai.callback(restock_ctx, details="nitro 1m $5"))
    assert bot_mod._post_restock_announcement.called

    # 7. embedai
    monkeypatch.setattr(
        bot_mod,
        "_generate_ai_writer_text",
        AsyncMock(return_value="TITLE: Shop Update\nBODY: Restocked today."),
    )
    embed_ctx = _make_ctx(bot_mod, is_admin=True)
    asyncio.run(bot_mod.embedai.callback(embed_ctx, prompt="shop update"))
    assert bot_mod._send_say_style_message.called


def test_non_command_openai_integrations(bot_mod, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")

    # _prewarm_gemini_models skips cleanly when OpenAI key is used
    asyncio.run(bot_mod._prewarm_gemini_models())

    # _send_ai_ticket_greeting posts cleanly when enabled
    monkeypatch.setattr(bot_mod, "_generate_ai_writer_text", AsyncMock(return_value="Hello! Staff will be right with you."))
    ctx = _make_ctx(bot_mod)
    bot_mod.set_ai_enabled(ctx.guild.id, True)
    customer = SimpleNamespace(display_name="Buyer", name="buyer", mention="<@123>")
    asyncio.run(bot_mod._send_ai_ticket_greeting(ctx.guild, ctx.channel, customer, "Order", "Nitro", "$5", "fast"))
    assert ctx.channel.send.called

    # Malformed tool call JSON raises AIUserFacingError instead of crashing
    bad_call = SimpleNamespace(function=SimpleNamespace(arguments="{not-valid-json"))
    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(return_value=_completion_response("", tool_calls=[bad_call]))
    monkeypatch.setattr(bot_mod, "_get_ai_client", lambda k, b: (fake_client, (k, b)))
    with pytest.raises(bot_mod.AIUserFacingError):
        asyncio.run(bot_mod._run_ai_completion(ctx.guild, "help me organize this", allow_tools=True, ctx=ctx))


def test_prefix_and_slash_hybrid_ai_commands_separately(bot_mod, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")
    monkeypatch.setattr(bot_mod, "_run_ai_completion", AsyncMock(return_value="Hybrid OpenAI OK"))

    # $ai (prefix) vs /ai (slash)
    p_ai = _make_ctx(bot_mod, interaction=False)
    asyncio.run(bot_mod.ai_assistant.callback(p_ai, question="hello"))
    assert p_ai.send.called or p_ai.reply.called

    s_ai = _make_ctx(bot_mod, interaction=True)
    asyncio.run(bot_mod.ai_assistant.callback(s_ai, question="hello"))
    assert s_ai.defer.called or s_ai.interaction.response.defer.called

    # $aistatus (prefix) vs /aistatus (slash)
    p_st = _make_ctx(bot_mod, is_admin=True, interaction=False)
    asyncio.run(bot_mod.ai_status.callback(p_st))
    assert p_st.reply.called

    s_st = _make_ctx(bot_mod, is_admin=True, interaction=True)
    asyncio.run(bot_mod.ai_status.callback(s_st))
    assert s_st.reply.called

    # $aioff / $aion (prefix) vs /aioff / /aion (slash)
    p_own = _make_ctx(bot_mod, is_owner=True, is_admin=True, interaction=False)
    asyncio.run(bot_mod.ai_off.callback(p_own, target=None))
    assert not bot_mod.ai_server_is_enabled(p_own.guild.id)

    s_own = _make_ctx(bot_mod, is_owner=True, is_admin=True, interaction=True)
    asyncio.run(bot_mod.ai_on.callback(s_own, target="all"))
    assert bot_mod.ai_server_is_enabled(s_own.guild.id)


def test_openai_missing_key_network_error_and_edge_inputs(bot_mod, monkeypatch):
    from openai import APIConnectionError

    # Missing both keys returns clean configuration guidance
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    ctx = _make_ctx(bot_mod)
    msg = asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))
    assert "OPENAI_API_KEY" in msg

    # Empty input returns prompt guidance
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key")
    empty_msg = asyncio.run(bot_mod._run_ai_completion(ctx.guild, "   ", allow_tools=False))
    assert "provide a question" in empty_msg.casefold()

    # Network failure (APIConnectionError) retries and raises AIUserFacingError
    monkeypatch.setattr(bot_mod.asyncio, "sleep", AsyncMock())
    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))
    monkeypatch.setattr(bot_mod, "_get_ai_client", lambda k, b: (fake_client, (k, b)))
    with pytest.raises(bot_mod.AIUserFacingError):
        asyncio.run(bot_mod._run_ai_completion(ctx.guild, "hello", allow_tools=False))

    # Long response (>5500 chars) is safely bounded
    fake_client.chat.completions.create = AsyncMock(return_value=_completion_response("X" * 7000))
    long_reply = asyncio.run(bot_mod._run_ai_completion(ctx.guild, "long", allow_tools=False))
    assert len(long_reply) == 5500
