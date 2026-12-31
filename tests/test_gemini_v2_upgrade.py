"""Regression tests for native google-genai SDK, Vision, aiosqlite chat history, and Components V2 LayoutViews."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
from google.genai import types as genai_types
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"


@pytest.fixture(scope="module")
def v2_bot(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("nebula_v2_upgrade")
    db_file = tmp_dir / "qa_v2.sqlite3"
    old_db = os.environ.get("BOT_DB_PATH")
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.environ["BOT_DB_PATH"] = str(db_file)
    os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
    commands.Bot.run = lambda *a, **kw: None
    spec = importlib.util.spec_from_file_location("nebula_v2_test_mod", str(BOT_PY))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nebula_v2_test_mod"] = mod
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
    sys.modules.pop("nebula_v2_test_mod", None)


def _walk_buttons(view: discord.ui.LayoutView) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.Button):
            buttons.append(item)
    return buttons


def _find_containers(view: discord.ui.LayoutView) -> list[discord.ui.Container]:
    return [item for item in view.walk_children() if isinstance(item, discord.ui.Container)]


def test_aiosqlite_chat_history_wal_and_10_turn_retention(v2_bot):
    import database

    mode = sqlite3.connect(database.DB_PATH).execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).casefold() == "wal"

    async def _exercise():
        await database.clear_ai_chat_history(111, 222)
        assert await database.get_ai_chat_history(111, 222) == []

        for i in range(13):
            await database.append_ai_chat_turn(
                999,
                111,
                222,
                f"user turn {i}",
                f"model turn {i}",
                max_turns=10,
            )
        rows = await database.get_ai_chat_history(111, 222, limit_turns=10)
        assert len(rows) == 20
        assert rows[0] == {"role": "user", "content": "user turn 3"}
        assert rows[-1] == {"role": "model", "content": "model turn 12"}

        # Other user/channel remains isolated
        assert await database.get_ai_chat_history(111, 333) == []

        removed = await database.clear_ai_chat_history(111, 222)
        assert removed == 20
        assert await database.get_ai_chat_history(111, 222) == []

    asyncio.run(_exercise())


def test_gemini_vision_part_extraction(v2_bot):
    from cogs import ai_assistant

    png_att = SimpleNamespace(
        id=1,
        filename="proof.png",
        content_type="image/png",
        size=16,
        read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake"),
    )
    txt_att = SimpleNamespace(
        id=2,
        filename="notes.txt",
        content_type="text/plain",
        size=10,
        read=AsyncMock(return_value=b"hello"),
    )
    big_att = SimpleNamespace(
        id=3,
        filename="huge.webp",
        content_type="image/webp",
        size=ai_assistant.MAX_IMAGE_ATTACHMENT_BYTES + 1,
        read=AsyncMock(return_value=b"x"),
    )

    async def _exercise():
        msg = SimpleNamespace(attachments=[png_att, txt_att], reference=None)
        parts = await ai_assistant._extract_image_parts(msg)
        assert len(parts) == 1
        assert isinstance(parts[0], genai_types.Part)
        assert parts[0].inline_data.mime_type == "image/png"
        assert parts[0].inline_data.data == b"\x89PNG\r\n\x1a\nfake"
        txt_att.read.assert_not_awaited()

        with pytest.raises(ai_assistant.AIUserFacingError):
            await ai_assistant._extract_image_parts(SimpleNamespace(attachments=[big_att], reference=None))

    asyncio.run(_exercise())


def test_components_v2_order_request_card_persistent(v2_bot):
    from cogs.shop_orders import OrderStaffActionView

    async def _exercise():
        stateless = OrderStaffActionView()
        assert isinstance(stateless, discord.ui.LayoutView)
        assert stateless.is_persistent()
        assert [b.custom_id for b in _walk_buttons(stateless)] == [
            "nebula_order_staff_claim",
            "nebula_order_staff_cancel",
        ]
        assert _find_containers(stateless)[0].accent_colour == 0x8B5CF6

        pending_card = OrderStaffActionView(
            None,
            "Pending",
            customer_id=123456,
            item="Nitro Boost",
            budget="$10",
            order_id=7,
            ping_role_id=987654,
        )
        assert pending_card.is_persistent()
        assert pending_card.content_length() < 4000
        assert any("#ORD-0007" in getattr(c, "content", "") for c in pending_card.walk_children())

        claimed_card = OrderStaffActionView(
            555555,
            "Claimed",
            customer_id=123456,
            item="Nitro Boost",
            budget="$10",
            order_id=7,
        )
        assert claimed_card.is_persistent()
        btn_ids = [b.custom_id for b in _walk_buttons(claimed_card)]
        assert btn_ids == [
            "nebula_order_staff_complete",
            "nebula_order_staff_delivered",
            "nebula_order_staff_pending",
            "nebula_order_staff_unclaim",
            "nebula_order_staff_transfer",
            "nebula_order_staff_cancel",
        ]
        rows = [item for item in claimed_card.walk_children() if isinstance(item, discord.ui.ActionRow)]
        assert len(rows) == 2
        assert all(len(row.children) <= 5 for row in rows)

        closed_card = OrderStaffActionView(
            555555,
            "Completed",
            customer_id=123456,
            item="Nitro Boost",
            budget="$10",
            order_id=7,
            include_actions=False,
        )
        assert _walk_buttons(closed_card) == []

    asyncio.run(_exercise())


def test_components_v2_ticket_welcome_card_and_order_hiding(v2_bot):
    from cogs.tickets import TicketControlView

    async def _exercise():
        normal = TicketControlView(
            order_ticket=False,
            title="🎫 Buy Ticket",
            description="A new buy ticket has been created.",
            fields=[
                ("👤 Customer", "<@123>"),
                ("📋 Request", "1k members"),
                ("📝 Extra Notes", "fast delivery"),
                ("🛡️ Safety Reminder", "Do not share personal, password, or payment details in this ticket."),
            ],
            footer="Nebula Shop • Safe & Trusted Trading",
            ping_text="<@123> <@&456>",
        )
        assert isinstance(normal, discord.ui.LayoutView)
        assert normal.is_persistent()
        assert normal.content_length() < 4000
        assert _find_containers(normal)[0].accent_colour == 0x8B5CF6
        normal_ids = [b.custom_id for b in _walk_buttons(normal)]
        assert normal_ids == [
            "nebula_ticket_claim",
            "nebula_ticket_ping_staff",
            "nebula_ticket_add_member",
            "nebula_ticket_rename",
            "nebula_ticket_summary",
            "nebula_ticket_lock_toggle",
            "nebula_ticket_close",
        ]
        all_text = "\n".join(getattr(c, "content", "") for c in normal.walk_children() if isinstance(c, discord.ui.TextDisplay))
        assert "Ticket ID" not in all_text
        assert "Extra Notes" in all_text
        assert all_text.rfind("Safety Reminder") > all_text.rfind("Extra Notes")

        order_ticket = TicketControlView(order_ticket=True)
        assert order_ticket.is_persistent()
        order_ids = [b.custom_id for b in _walk_buttons(order_ticket)]
        assert "nebula_ticket_add_member" not in order_ids
        assert len(order_ids) == 6

    asyncio.run(_exercise())


def test_components_v2_ai_response_and_summary_cards(v2_bot, monkeypatch):
    from cogs import ai_assistant

    async def _exercise():
        view = ai_assistant.AIResponseLayoutView(
            "Hello! " * 800,
            author_id=1390380473913573426,
            guild_id=1516498288239706212,
            channel_id=1516498288944218154,
            question="Explain something long",
        )
        assert isinstance(view, discord.ui.LayoutView)
        assert view.content_length() <= 4000
        assert _find_containers(view)[0].accent_colour == 0x8B5CF6
        labels = [b.label for b in _walk_buttons(view)]
        assert labels == ["Regenerate", "Clear Chat"]
        rendered_text = "\n".join(
            getattr(c, "content", "") for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)
        )
        assert "gemini" not in rendered_text.casefold()
        assert "google" not in rendered_text.casefold()

        summary_view = ai_assistant.TicketAISummaryLayoutView(
            channel_name="buy-qa",
            summary_text="• **Topic:** Test\n• **Next Step:** Deliver",
            kind="buy",
            channel_id=55555,
        )
        assert isinstance(summary_view, discord.ui.LayoutView)
        assert summary_view.content_length() <= 4000
        assert _find_containers(summary_view)[0].accent_colour == 0x8B5CF6

        # Verify _send_ai_command_reply sends classic plain text chunks (no V2 card/embed/view)
        ctx = MagicMock()
        ctx.interaction = None
        ctx.message = MagicMock()
        ctx.author = SimpleNamespace(id=1390380473913573426, mention="<@1390380473913573426>")
        ctx.channel = SimpleNamespace(id=1516498288944218154)
        ctx.guild = SimpleNamespace(id=1516498288239706212)
        ctx.reply = AsyncMock()
        ctx.send = AsyncMock()
        await ai_assistant._send_ai_command_reply(ctx, "A" * 2500, query_text="long")
        assert ctx.reply.called
        r_args, r_kwargs = ctx.reply.call_args.args, ctx.reply.call_args.kwargs
        assert isinstance(r_args[0], str) and len(r_args[0]) <= 1950
        assert "view" not in r_kwargs and "embed" not in r_kwargs and "embeds" not in r_kwargs
        assert ctx.send.called
        s_args, s_kwargs = ctx.send.call_args.args, ctx.send.call_args.kwargs
        assert isinstance(s_args[0], str) and len(s_args[0]) <= 1950
        assert "view" not in s_kwargs and "embed" not in s_kwargs

    asyncio.run(_exercise())


def test_ai_reset_and_completion_roundtrip_with_history_and_vision(v2_bot, monkeypatch):
    import database
    from cogs import ai_assistant

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTestGeminiKey123456")
    monkeypatch.setattr(ai_assistant, "_resolve_gemini_candidate_models", AsyncMock(return_value=[ai_assistant.PREFERRED_GEMINI_MODEL]))

    seen_contents = []

    async def fake_generate(*, model, contents, config):
        seen_contents.append(contents)
        return SimpleNamespace(text="I see your screenshot!", function_calls=None, candidates=[SimpleNamespace()])

    fake_client = MagicMock()
    fake_client.models.generate_content = fake_generate
    monkeypatch.setattr(ai_assistant, "_get_ai_client", lambda k, b: (fake_client, (k, b)))

    async def _exercise():
        await database.clear_ai_chat_history(777, 888)
        guild = SimpleNamespace(id=999, name="QA", member_count=5)
        author = SimpleNamespace(id=888, display_name="Tester", name="tester")
        img_part = genai_types.Part.from_bytes(data=b"\x89PNGfake", mime_type="image/png")

        r1 = await ai_assistant._run_ai_completion(
            guild,
            "What is in this screenshot?",
            channel_id=777,
            author=author,
            image_parts=[img_part],
        )
        assert r1 == "I see your screenshot!"
        # First request has 1 user Content containing image part + text part
        assert len(seen_contents[0]) == 1
        assert seen_contents[0][0].parts[0].inline_data.mime_type == "image/png"

        # Second request includes persisted history from aiosqlite!
        await ai_assistant._run_ai_completion(guild, "Follow-up?", channel_id=777, author=author)
        assert len(seen_contents[1]) == 3  # prior user + prior model + current user
        assert seen_contents[1][0].role == "user"
        assert seen_contents[1][1].role == "model"

        ctx = MagicMock()
        ctx.channel = SimpleNamespace(id=777)
        ctx.author = author
        ctx.reply = AsyncMock()
        cog = ai_assistant.AIAssistantCog(v2_bot.bot)
        await cog.ai_reset.callback(cog, ctx)
        assert "Cleared" in ctx.reply.call_args.args[0]
        assert await database.get_ai_chat_history(777, 888) == []

    asyncio.run(_exercise())


def test_v2_transcript_extraction_and_summary_attribution(v2_bot):
    from datetime import datetime, timezone
    from cogs import tickets

    class TextDisplay:
        def __init__(self, content):
            self.content = content

    class Button:
        def __init__(self, label):
            self.content = label

    class Container:
        def __init__(self, children):
            self.children = children

    v2_msg = SimpleNamespace(
        author=SimpleNamespace(id=1578809146457980940, bot=True, __str__=lambda self: "Nebula manager#3046"),
        content="",
        embeds=[],
        attachments=[],
        created_at=datetime(2026, 12, 31, 7, 0, tzinfo=timezone.utc),
        components=[
            Container([
                TextDisplay("## Buy Ticket"),
                TextDisplay("Request: 500 members • Budget: $10"),
                Button("Claim"),
            ])
        ],
    )
    extracted = tickets._extract_components_v2_text(v2_msg)
    assert "Buy Ticket" in extracted
    assert "500 members" in extracted
    assert "Claim" not in extracted

    member = SimpleNamespace(id=1390380473913573426, display_name="PixelDrift")
    guild = SimpleNamespace(get_member=lambda uid: member if uid == 1390380473913573426 else None)
    assert (
        tickets._resolve_mentions_for_summary("🙋 Ticket claimed by <@1390380473913573426>.", guild)
        == "🙋 Ticket claimed by @PixelDrift."
    )

    class _FakeChannel:
        id = 999888
        name = "buy-test"
        created_at = datetime(2026, 12, 31, 6, 55, tzinfo=timezone.utc)

        def __init__(self):
            self.guild = guild

        async def history(self, limit=None, oldest_first=True):
            yield v2_msg

    async def _run_tx():
        html_buf, total, _, _, txt_buf = await tickets.build_ticket_transcript(
            _FakeChannel(),
            {"owner_id": 1390380473913573426, "claimed_by": 1390380473913573426, "kind": "buy"},
        )
        assert total == 1
        html_out = html_buf.getvalue().decode("utf-8")
        txt_out = txt_buf.getvalue().decode("utf-8")
        assert "500 members" in html_out and "[No text content]" not in html_out
        assert "500 members" in txt_out and "[No text content]" not in txt_out

    asyncio.run(_run_tx())
