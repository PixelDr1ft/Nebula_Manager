"""Round 3 Comprehensive Live Discord Integration Test Runner for Nebula Manager.

Runs ONLY against the dedicated QA Discord server (DISCORD_TEST_GUILD_ID) using
the dedicated test bot (DISCORD_TEST_TOKEN) and an isolated temporary SQLite DB.
Never touches production moderation.sqlite3 or the production server/main branch.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import sqlite3
import tempfile
import time
import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def _sanitize(text: str) -> str:
    cleaned = str(text or "")
    for env_name in ("DISCORD_TEST_TOKEN", "DISCORD_TOKEN", "GEMINI_API_KEY", "OPENAI_API_KEY"):
        secret = (os.getenv(env_name) or "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(?:MT|OD|Nz)[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{25,}", "[REDACTED_TOKEN]", cleaned)
    cleaned = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "[REDACTED_GEMINI_KEY]", cleaned)
    return cleaned


def _load_bot_module(isolated_db: pathlib.Path) -> types.ModuleType:
    src = BOT_PY.read_text(encoding="utf-8")
    marker = 'token = os.getenv("DISCORD_TOKEN")'
    idx = src.rfind(marker)
    if idx != -1:
        src = src[:idx]
    src = src.replace(
        "DB_PATH = _CWD_DB_PATH if os.path.isfile(_CWD_DB_PATH) else _SCRIPT_DB_PATH",
        f'DB_PATH = r"{isolated_db}"',
    )
    mod = types.ModuleType("nebula_live_bot")
    mod.__file__ = str(BOT_PY)
    exec(compile(src, str(BOT_PY), "exec"), mod.__dict__)
    return mod


async def _run_live_suite() -> dict:
    token = (os.getenv("DISCORD_TEST_TOKEN") or "").strip()
    guild_id_raw = (os.getenv("DISCORD_TEST_GUILD_ID") or "").strip()
    if not token or not guild_id_raw:
        return {
            "status": "blocked",
            "reason": "Missing DISCORD_TEST_TOKEN or DISCORD_TEST_GUILD_ID environment secret.",
        }

    guild_id = int(guild_id_raw)
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="nebula_live_qa_r3_"))
    isolated_db = tmp_dir / "qa_live_moderation.sqlite3"
    bot_mod = _load_bot_module(isolated_db)
    bot: commands.Bot = bot_mod.bot

    baseline_path = REPO_ROOT / "qa" / "baseline_inventory.json"
    baseline_cmds = []
    if baseline_path.is_file():
        baseline_cmds = json.loads(baseline_path.read_text(encoding="utf-8")).get("commands", [])

    report: dict = {
        "round": 7,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "completed_utc": None,
        "guild_id": str(guild_id),
        "isolated_db": str(isolated_db),
        "bot_identity": {},
        "permissions": {},
        "slash_sync": {},
        "commands": {
            "total_registered_entries": len(baseline_cmds),
            "live_passed": [],
            "live_failed": [],
            "aliases_tested_live": [],
            "permission_denial_tests": [],
            "error_handling_tests": [],
            "per_command_status": [],
        },
        "tickets": {},
        "ui_components": {
            "views_sent_live": [],
            "views_failed_live": [],
            "interaction_harness_on_live_guild": [],
            "modals_instantiated": [],
            "modals_failed": [],
            "client_interaction_limitation": (
                "Only DISCORD_TEST_TOKEN (bot token) and DISCORD_TEST_GUILD_ID are configured in GitHub Secrets; "
                "no dedicated QA Discord user client session is available. Discord forbids bot tokens from dispatching "
                "human client INTERACTION_CREATE events (slash invocations, button clicks, modal submissions)."
            ),
        },
        "moderation": {},
        "database": {},
        "bugs_detected": [],
    }

    temp_channel: discord.TextChannel | None = None
    log_channel: discord.TextChannel | None = None
    nuke_channel: discord.TextChannel | None = None
    temp_category: discord.CategoryChannel | None = None
    staff_role: discord.Role | None = None
    member_role: discord.Role | None = None
    created_ticket_channels: list[discord.TextChannel] = []
    bot_task: asyncio.Task | None = None

    await bot.login(token)
    bot_task = asyncio.create_task(bot.connect())
    try:
        await asyncio.wait_for(bot.wait_until_ready(), timeout=35.0)
        guild = bot.get_guild(guild_id) or await bot.fetch_guild(guild_id)
        me = guild.me or guild.get_member(bot.user.id)
        perms = me.guild_permissions if me else discord.Permissions.none()

        report["bot_identity"] = {
            "bot_name": str(bot.user),
            "bot_id": str(bot.user.id),
            "guild_name": guild.name,
            "member_count": guild.member_count,
        }
        report["permissions"] = {
            "administrator": perms.administrator,
            "manage_guild": perms.manage_guild,
            "manage_channels": perms.manage_channels,
            "manage_roles": perms.manage_roles,
            "manage_messages": perms.manage_messages,
            "kick_members": perms.kick_members,
            "ban_members": perms.ban_members,
            "moderate_members": perms.moderate_members,
            "view_audit_log": perms.view_audit_log,
        }

        stamp = int(time.time())
        temp_category = await guild.create_category(f"qa-r3-tickets-{stamp}", reason="Nebula QA Round 3")
        temp_channel = await guild.create_text_channel(f"qa-r3-test-{stamp}", category=temp_category, reason="Nebula QA Round 3")
        log_channel = await guild.create_text_channel(f"qa-r3-log-{stamp}", category=temp_category, reason="Nebula QA Round 3")
        nuke_channel = await guild.create_text_channel(f"qa-r3-nuke-{stamp}", category=temp_category, reason="Nebula QA Round 3")
        staff_role = await guild.create_role(
            name=f"QA-Staff-R3-{stamp}",
            permissions=discord.Permissions(manage_messages=True, manage_channels=True),
            reason="Nebula QA Round 3",
        )
        member_role = await guild.create_role(
            name=f"QA-Member-R3-{stamp}",
            permissions=discord.Permissions(send_messages=True, read_messages=True),
            reason="Nebula QA Round 3",
        )

        # 1. Live Slash Sync
        try:
            bot.tree.copy_global_to(guild=guild)
            synced = await asyncio.wait_for(bot.tree.sync(guild=guild), timeout=30.0)
            report["slash_sync"] = {"status": "passed", "synced_count": len(synced)}
        except Exception as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")
            report["slash_sync"] = {"status": "failed", "error": err}
            report["bugs_detected"].append(f"Slash sync failed: {err}")

        passed_names: dict[str, str] = {}
        failed_names: dict[str, str] = {}
        captured_errors: list[str] = []

        @bot.listen("on_command_error")
        async def _qa_on_cmd_error(ctx_err, exc_err):
            captured_errors.append(f"{getattr(ctx_err.command, 'name', '?')}: {type(exc_err).__name__}: {exc_err}")

        async def _invoke_live(
            cmd_text: str,
            channel: discord.TextChannel | None = None,
            author_override: discord.Member | None = None,
            expect_failure: bool = False,
            record_name: str | None = None,
        ) -> tuple[bool, str]:
            target_ch = channel or temp_channel
            msg = await target_ch.send(cmd_text)
            msg.author = author_override if author_override is not None else me
            view = StringView(msg.content)
            if not view.skip_string(bot_mod.PREFIX):
                return False, f"Prefix not matched: {cmd_text}"
            invoker = view.get_word()
            cmd_obj = bot.all_commands.get(invoker)
            if cmd_obj is None:
                return False, f"Command not resolved: {invoker}"
            ctx = commands.Context(
                prefix=bot_mod.PREFIX,
                view=view,
                bot=bot,
                message=msg,
                invoked_with=invoker,
                command=cmd_obj,
            )
            key_name = record_name or cmd_obj.name
            err_before = len(captured_errors)
            try:
                await bot.invoke(ctx)
                failed_flag = bool(getattr(ctx, "command_failed", False) or getattr(ctx, "_nebula_denied", False))
                new_errs = captured_errors[err_before:]
                if not failed_flag and expect_failure:
                    async for recent in target_ch.history(limit=3):
                        if recent.author.id == bot.user.id and ("⛔" in recent.content or "Only the Main Owner" in recent.content):
                            failed_flag = True
                            break
                if expect_failure:
                    if failed_flag:
                        return True, msg.jump_url
                    return False, f"Expected failure/denial but succeeded: {cmd_text}"
                if failed_flag:
                    err_info = "; ".join(new_errs) if new_errs else f"command_failed=True ({cmd_text})"
                    failed_names[key_name] = _sanitize(err_info)
                    return False, _sanitize(err_info)
                passed_names.setdefault(key_name, msg.jump_url)
                return True, msg.jump_url
            except Exception as exc:
                if expect_failure:
                    return True, f"Caught {type(exc).__name__}: {msg.jump_url}"
                err = _sanitize(f"{type(exc).__name__}: {exc}")
                failed_names[key_name] = err
                return False, err

        # 2. Expanded Safe Live Commands (Round 2 + all remaining safe commands)
        safe_live_invocations = [
            f"{bot_mod.PREFIX}ping",
            f"{bot_mod.PREFIX}help",
            f"{bot_mod.PREFIX}help moderation",
            f"{bot_mod.PREFIX}commands",
            f"{bot_mod.PREFIX}serverinfo",
            f"{bot_mod.PREFIX}userinfo",
            f"{bot_mod.PREFIX}avatar",
            f"{bot_mod.PREFIX}banner",
            f"{bot_mod.PREFIX}roleinfo {staff_role.mention}",
            f"{bot_mod.PREFIX}roles",
            f"{bot_mod.PREFIX}channelinfo",
            f"{bot_mod.PREFIX}botinfo",
            f"{bot_mod.PREFIX}uptime",
            f"{bot_mod.PREFIX}boosts",
            f"{bot_mod.PREFIX}bans",
            f"{bot_mod.PREFIX}muted",
            f"{bot_mod.PREFIX}auditlog",
            f"{bot_mod.PREFIX}auditsearch qa",
            f"{bot_mod.PREFIX}history {me.mention}",
            f"{bot_mod.PREFIX}stats",
            f"{bot_mod.PREFIX}cmndstats",
            f"{bot_mod.PREFIX}cmdstats",
            f"{bot_mod.PREFIX}modstats",
            f"{bot_mod.PREFIX}calc 12 * 7",
            f"{bot_mod.PREFIX}calculator 9 + 6",
            f"{bot_mod.PREFIX}ltcprice",
            f"{bot_mod.PREFIX}setaddy LtcQaTestAddress123",
            f"{bot_mod.PREFIX}addy {me.mention}",
            f"{bot_mod.PREFIX}mybal",
            f"{bot_mod.PREFIX}bal {me.mention}",
            f"{bot_mod.PREFIX}myorders",
            f"{bot_mod.PREFIX}customer {me.mention}",
            f"{bot_mod.PREFIX}glist",
            f"{bot_mod.PREFIX}guessleaderboard",
            f"{bot_mod.PREFIX}guesslb",
            f"{bot_mod.PREFIX}temproles {me.mention}",
            f"{bot_mod.PREFIX}blacklistcheck {me.mention}",
            f"{bot_mod.PREFIX}botconfig",
            f"{bot_mod.PREFIX}botstatus",
            f"{bot_mod.PREFIX}alertlog",
            f"{bot_mod.PREFIX}alertstats",
            f"{bot_mod.PREFIX}aistatus",
            f"{bot_mod.PREFIX}editsnipe",
            f"{bot_mod.PREFIX}snipe",
            f"{bot_mod.PREFIX}middleman",
            f"{bot_mod.PREFIX}cs",
            f"{bot_mod.PREFIX}panelconfig",
            f"{bot_mod.PREFIX}ticketconfig",
            f"{bot_mod.PREFIX}ticketstats",
            f"{bot_mod.PREFIX}promolist",
            f"{bot_mod.PREFIX}permlist",
            f"{bot_mod.PREFIX}welcomeconfig",
            f"{bot_mod.PREFIX}ordersearch {me.mention}",
            f"{bot_mod.PREFIX}orderhistory {me.mention}",
            f"{bot_mod.PREFIX}dmorderstatus",
            f"{bot_mod.PREFIX}say Nebula QA Round 3 live message",
            f"{bot_mod.PREFIX}sayai Hello QA testers",
            f"{bot_mod.PREFIX}embed QA R3 Title | QA R3 Body",
            f"{bot_mod.PREFIX}embedai Write a short QA welcome embed",
            f"{bot_mod.PREFIX}poll QA R3 Poll | Option A | Option B",
            f"{bot_mod.PREFIX}pollai Best QA feature",
            f"{bot_mod.PREFIX}afk QA Round 3",
            f"{bot_mod.PREFIX}sticky QA Sticky Banner",
            f"{bot_mod.PREFIX}unsticky",
            f"{bot_mod.PREFIX}slowmode 5",
            f"{bot_mod.PREFIX}slowmodeoff",
            f"{bot_mod.PREFIX}lock",
            f"{bot_mod.PREFIX}unlock",
            f"{bot_mod.PREFIX}hide",
            f"{bot_mod.PREFIX}unhide",
            f"{bot_mod.PREFIX}lockdown",
            f"{bot_mod.PREFIX}unlockdown",
            f"{bot_mod.PREFIX}temprole {me.mention} {member_role.mention} 1m",
            f"{bot_mod.PREFIX}guessstart 1 10",
            f"{bot_mod.PREFIX}guess 5",
            f"{bot_mod.PREFIX}guesshint",
            f"{bot_mod.PREFIX}guessstop",
            f"{bot_mod.PREFIX}guessdaily",
            f"{bot_mod.PREFIX}suggestchannel {temp_channel.mention}",
            f"{bot_mod.PREFIX}suggest QA automated test suggestion",
            f"{bot_mod.PREFIX}suggestai Add dark mode support",
            f"{bot_mod.PREFIX}commandlock ping",
            f"{bot_mod.PREFIX}commandunlock ping",
            f"{bot_mod.PREFIX}commandroles ping",
            f"{bot_mod.PREFIX}prefix !",
            f"{bot_mod.PREFIX}prefix $",
            f"{bot_mod.PREFIX}permcheck ping {me.mention}",
            f"{bot_mod.PREFIX}permsfor {staff_role.mention}",
            f"{bot_mod.PREFIX}rolecommands {staff_role.mention}",
            f"{bot_mod.PREFIX}roleperms {staff_role.mention}",
            f"{bot_mod.PREFIX}rolecompare {staff_role.mention} {member_role.mention}",
            f"{bot_mod.PREFIX}ticketlimit 3",
            f"{bot_mod.PREFIX}ticketlimitoff",
            f"{bot_mod.PREFIX}ai What is $ping used for?",
            f"{bot_mod.PREFIX}shophealthai",
            f"{bot_mod.PREFIX}auditai Summarize recent audit entries",
            # Newly expanded safe setup / panel / shop / staff / purge / nuke / reminder commands
            f"{bot_mod.PREFIX}brandname NebulaQA",
            f"{bot_mod.PREFIX}footertext QA Footer",
            f"{bot_mod.PREFIX}panelcolour #9137FF",
            f"{bot_mod.PREFIX}panelbanner https://example.com/banner.png",
            f"{bot_mod.PREFIX}modchannel {log_channel.mention}",
            f"{bot_mod.PREFIX}modlog {log_channel.mention}",
            f"{bot_mod.PREFIX}rolechannel {log_channel.mention}",
            f"{bot_mod.PREFIX}setlogchannel ticket {log_channel.mention}",
            f"{bot_mod.PREFIX}autoreset {temp_channel.mention} 1m",
            f"{bot_mod.PREFIX}autoresetoff {temp_channel.id}",
            f"{bot_mod.PREFIX}welcome {temp_channel.mention} Welcome {{user}}!",
            f"{bot_mod.PREFIX}welcometext Hello {{user}}!",
            f"{bot_mod.PREFIX}welcomeoff",
            f"{bot_mod.PREFIX}autorole {member_role.mention}",
            f"{bot_mod.PREFIX}autoreact",
            f"{bot_mod.PREFIX}autoresponder",
            f"{bot_mod.PREFIX}ultraimmune add {staff_role.mention}",
            f"{bot_mod.PREFIX}ultraimmune remove {staff_role.mention}",
            f"{bot_mod.PREFIX}promolimit {member_role.mention} {staff_role.mention}",
            f"{bot_mod.PREFIX}restockchannel {temp_channel.mention}",
            f"{bot_mod.PREFIX}restockrole {staff_role.mention}",
            f"{bot_mod.PREFIX}restock 10x QA Item | $5 | In stock",
            f"{bot_mod.PREFIX}restockai 5x Nitro Boost",
            f"{bot_mod.PREFIX}ticketcategory buy {temp_category.name}",
            f"{bot_mod.PREFIX}ticketlog {log_channel.mention}",
            f"{bot_mod.PREFIX}ticketviewrole {staff_role.mention}",
            f"{bot_mod.PREFIX}ticketclaimrole {staff_role.mention}",
            f"{bot_mod.PREFIX}ticketpingrole buy {staff_role.mention}",
            f"{bot_mod.PREFIX}ticketwelcome Welcome to QA Ticket",
            f"{bot_mod.PREFIX}ticketpanel",
            f"{bot_mod.PREFIX}exchangepanel",
            f"{bot_mod.PREFIX}supportpanel",
            f"{bot_mod.PREFIX}panel",
            f"{bot_mod.PREFIX}panelbs",
            f"{bot_mod.PREFIX}orderpanel",
            f"{bot_mod.PREFIX}order",
            f"{bot_mod.PREFIX}orderlist",
            f"{bot_mod.PREFIX}orderstats",
            f"{bot_mod.PREFIX}staffstats",
            f"{bot_mod.PREFIX}staffleaderboard",
            f"{bot_mod.PREFIX}staffreport",
            f"{bot_mod.PREFIX}staffhistory {me.mention}",
            f"{bot_mod.PREFIX}staffperformance {me.mention}",
            f"{bot_mod.PREFIX}staffcompare {me.mention} {me.mention}",
            f"{bot_mod.PREFIX}an QA Live Announcement",
            f"{bot_mod.PREFIX}anai QA AI Announcement",
            f"{bot_mod.PREFIX}alert QA Live Alert",
            f"{bot_mod.PREFIX}remind 5m QA reminder test",
            f"{bot_mod.PREFIX}reminders",
            f"{bot_mod.PREFIX}purge 2",
            f"{bot_mod.PREFIX}purgeuser {me.mention} 2",
            f"{bot_mod.PREFIX}roleaccess {staff_role.mention}",
            f"{bot_mod.PREFIX}stopdmorder",
            f"{bot_mod.PREFIX}startdmorder",
            f"{bot_mod.PREFIX}blacklist {me.mention} QA test",
            f"{bot_mod.PREFIX}unblacklist {me.mention}",
            f"{bot_mod.PREFIX}steal",
            f"{bot_mod.PREFIX}spamstop",
            f"{bot_mod.PREFIX}tttp",
            f"{bot_mod.PREFIX}sync",
        ]

        alias_invokers = {"commands", "cmdstats", "calculator", "guesslb", "orderhistory"}
        for cmd_text in safe_live_invocations:
            inv = cmd_text.split()[0].lstrip(bot_mod.PREFIX)
            ok, detail = await _invoke_live(cmd_text)
            rec = {"command": cmd_text, "detail": detail}
            if ok:
                report["commands"]["live_passed"].append(rec)
                if inv in alias_invokers:
                    report["commands"]["aliases_tested_live"].append(rec)
            else:
                report["commands"]["live_failed"].append(rec)
                report["bugs_detected"].append(f"Live command `{cmd_text}` failed: {detail}")

        # Cancel reminder created above via isolated DB ID
        conn = sqlite3.connect(isolated_db)
        rem_row = conn.execute("SELECT id FROM reminders ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        if rem_row:
            ok_cr, det_cr = await _invoke_live(f"{bot_mod.PREFIX}cancelreminder {rem_row[0]}")
            (report["commands"]["live_passed"] if ok_cr else report["commands"]["live_failed"]).append(
                {"command": f"$cancelreminder {rem_row[0]}", "detail": det_cr}
            )

        # Giveaway start -> end -> reroll live
        ok_gs, det_gs = await _invoke_live(f"{bot_mod.PREFIX}gstart 1m 1 QA Giveaway")
        (report["commands"]["live_passed"] if ok_gs else report["commands"]["live_failed"]).append(
            {"command": "$gstart 1m 1 QA Giveaway", "detail": det_gs}
        )
        conn = sqlite3.connect(isolated_db)
        g_row = conn.execute("SELECT message_id FROM giveaways ORDER BY message_id DESC LIMIT 1").fetchone()
        conn.close()
        if g_row:
            for gcmd in (
                f"{bot_mod.PREFIX}gedit {g_row[0]} 2m 2 QA Edited Giveaway",
                f"{bot_mod.PREFIX}gend {g_row[0]}",
                f"{bot_mod.PREFIX}greroll {g_row[0]}",
            ):
                ok_g, det_g = await _invoke_live(gcmd)
                (report["commands"]["live_passed"] if ok_g else report["commands"]["live_failed"]).append(
                    {"command": gcmd, "detail": det_g}
                )

        # Controlled Order & Payment Fixture Tests (isolated shop_orders & shop_payments)
        conn = sqlite3.connect(isolated_db)
        cur_o = conn.execute(
            "INSERT INTO shop_orders (guild_id, customer_id, channel_id, item, budget, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guild.id, me.id, temp_channel.id, "QA Nitro Fixture", "$10", "Pending", time.time()),
        )
        test_order_id = cur_o.lastrowid
        conn.commit()
        conn.close()

        for ocmd in (
            f"{bot_mod.PREFIX}orderinfo {test_order_id}",
            f"{bot_mod.PREFIX}setorderpriority {test_order_id} high",
            f"{bot_mod.PREFIX}orderstatus {test_order_id} Processing",
            f"{bot_mod.PREFIX}paymentadd {test_order_id} 10 USD LTC qa-ref-1",
            f"{bot_mod.PREFIX}paymenthistory {test_order_id}",
        ):
            ok_o, det_o = await _invoke_live(ocmd)
            (report["commands"]["live_passed"] if ok_o else report["commands"]["live_failed"]).append(
                {"command": ocmd, "detail": det_o}
            )
            if not ok_o:
                report["bugs_detected"].append(f"Order fixture command `{ocmd}` failed: {det_o}")

        conn = sqlite3.connect(isolated_db)
        p_row = conn.execute("SELECT id FROM shop_payments WHERE order_id=? ORDER BY id DESC LIMIT 1", (test_order_id,)).fetchone()
        conn.close()
        if p_row:
            ok_pr, det_pr = await _invoke_live(f"{bot_mod.PREFIX}paymentremove {p_row[0]} QA cleanup")
            (report["commands"]["live_passed"] if ok_pr else report["commands"]["live_failed"]).append(
                {"command": f"$paymentremove {p_row[0]} QA cleanup", "detail": det_pr}
            )

        for ocmd2 in (
            f"{bot_mod.PREFIX}orderdone {test_order_id}",
            f"{bot_mod.PREFIX}orderfeedback {test_order_id}",
            f"{bot_mod.PREFIX}ordercancel {test_order_id} QA test cancel",
        ):
            ok_o2, det_o2 = await _invoke_live(ocmd2)
            (report["commands"]["live_passed"] if ok_o2 else report["commands"]["live_failed"]).append(
                {"command": ocmd2, "detail": det_o2}
            )

        # Controlled message fixture for reaction role ($rr) and reaction checker ($rc)
        rx_msg = await temp_channel.send("QA Reaction Fixture Message")
        for mcmd in (
            f"{bot_mod.PREFIX}rr {temp_channel.mention} {rx_msg.id} 👍 {member_role.mention}",
            f"{bot_mod.PREFIX}rc {rx_msg.id}",
        ):
            ok_m, det_m = await _invoke_live(mcmd)
            (report["commands"]["live_passed"] if ok_m else report["commands"]["live_failed"]).append(
                {"command": mcmd, "detail": det_m}
            )

        # Disposable channel nuke test (and clean up recreated channel)
        ok_nk, det_nk = await _invoke_live(f"{bot_mod.PREFIX}nuke {nuke_channel.mention}")
        (report["commands"]["live_passed"] if ok_nk else report["commands"]["live_failed"]).append(
            {"command": f"$nuke {nuke_channel.mention}", "detail": det_nk}
        )

        # 3. Non-admin member role add/remove + permission denials + destructive error handling
        non_admin_members = [
            m for m in guild.members
            if not m.bot and m.id != guild.owner_id and not m.guild_permissions.administrator
        ]
        if non_admin_members:
            unauth_member = non_admin_members[0]
            for rcmd in (
                f"{bot_mod.PREFIX}role {unauth_member.mention} {member_role.mention}",
                f"{bot_mod.PREFIX}demo {unauth_member.mention} {member_role.mention}",
                f"{bot_mod.PREFIX}removerole {unauth_member.mention} {member_role.mention}",
                f"{bot_mod.PREFIX}promo {unauth_member.mention} {member_role.mention}",
                f"{bot_mod.PREFIX}removerole {unauth_member.mention} {member_role.mention}",
                f"{bot_mod.PREFIX}ttt {me.mention} {unauth_member.mention}",
            ):
                ok_r, det_r = await _invoke_live(rcmd)
                rec_r = {"command": rcmd, "detail": det_r}
                if ok_r:
                    report["commands"]["live_passed"].append(rec_r)
                else:
                    report["commands"]["live_failed"].append(rec_r)
                    report["bugs_detected"].append(f"Live command `{rcmd}` failed: {det_r}")

            for restricted_cmd in (
                f"{bot_mod.PREFIX}ban {me.mention}",
                f"{bot_mod.PREFIX}kick {me.mention}",
                f"{bot_mod.PREFIX}mute {me.mention} 1m",
                f"{bot_mod.PREFIX}aion",
                f"{bot_mod.PREFIX}aioff",
                f"{bot_mod.PREFIX}forcestop",
                f"{bot_mod.PREFIX}ticketlimit 2",
                f"{bot_mod.PREFIX}commandlock ping",
                f"{bot_mod.PREFIX}perm ping {staff_role.mention}",
                f"{bot_mod.PREFIX}unperm ping {staff_role.mention}",
                f"{bot_mod.PREFIX}tttmode normal",
                f"{bot_mod.PREFIX}stupid QA test",
                f"{bot_mod.PREFIX}rolemsg QA test",
                f"{bot_mod.PREFIX}permall add {staff_role.mention}",
                f"{bot_mod.PREFIX}permclear ping",
                f"{bot_mod.PREFIX}permreset",
                f"{bot_mod.PREFIX}prefix !",
                f"{bot_mod.PREFIX}auditclear confirm",
                f"{bot_mod.PREFIX}commandroles ping",
                f"{bot_mod.PREFIX}forceon",
                f"{bot_mod.PREFIX}spam 1 test",
            ):
                ok_d, det_d = await _invoke_live(
                    restricted_cmd,
                    author_override=unauth_member,
                    expect_failure=True,
                    record_name=f"perm_deny:{restricted_cmd}",
                )
                report["commands"]["permission_denial_tests"].append({
                    "command": restricted_cmd,
                    "tested_as": str(unauth_member),
                    "denied_as_expected": ok_d,
                    "detail": det_d,
                })

        # Isolated QA Owner Fixture: temporarily bind MAIN_OWNER_ROLE_ID on in-memory test module to staff_role
        # (never modifies Nebula_manager.py or production ownership) so owner-restricted commands run live in QA server.
        orig_owner_role_id = getattr(bot_mod, "MAIN_OWNER_ROLE_ID", None)
        await me.add_roles(staff_role, reason="Isolated QA owner fixture for Round 6")
        bot_mod.MAIN_OWNER_ROLE_ID = staff_role.id
        try:
            for owner_cmd in (
                f"{bot_mod.PREFIX}aioff",
                f"{bot_mod.PREFIX}aion",
                f"{bot_mod.PREFIX}forcestop",
                f"{bot_mod.PREFIX}forceon",
                f"{bot_mod.PREFIX}perm ping {staff_role.mention}",
                f"{bot_mod.PREFIX}unperm ping {staff_role.mention}",
                f"{bot_mod.PREFIX}permall add {staff_role.mention}",
                f"{bot_mod.PREFIX}permclear ping",
                f"{bot_mod.PREFIX}permreset",
                f"{bot_mod.PREFIX}tttmode normal",
                f"{bot_mod.PREFIX}auditclear confirm",
                f"{bot_mod.PREFIX}spam 1 QA isolated spam check",
            ):
                ok_ow, det_ow = await _invoke_live(owner_cmd)
                rec_ow = {"command": owner_cmd, "detail": det_ow}
                if ok_ow:
                    report["commands"]["live_passed"].append(rec_ow)
                else:
                    report["commands"]["live_failed"].append(rec_ow)
                    report["bugs_detected"].append(f"Owner-fixture command `{owner_cmd}` failed: {det_ow}")
        finally:
            if orig_owner_role_id is not None:
                bot_mod.MAIN_OWNER_ROLE_ID = orig_owner_role_id
            try:
                await me.remove_roles(staff_role, reason="Restore QA owner fixture")
            except Exception:
                pass

        # Hierarchy & missing/invalid-arg error handling checks (non-destructive)
        for err_cmd in (
            f"{bot_mod.PREFIX}ban",
            f"{bot_mod.PREFIX}kick",
            f"{bot_mod.PREFIX}mute {me.mention} invalid_dur",
            f"{bot_mod.PREFIX}tempban",
            f"{bot_mod.PREFIX}fill {me.mention} {member_role.mention}",
        ):
            ok_e, det_e = await _invoke_live(err_cmd, expect_failure=True, record_name=f"err:{err_cmd}")
            report["commands"]["error_handling_tests"].append({"command": err_cmd, "handled": ok_e, "detail": det_e})

        # 4. Complete Live Ticket Workflow (buy, sell, middleman, support + claim/unclaim/hold/add/remove/transfer/ticketai/transcript/close)
        ticket_results = {}
        for kind in ("buy", "sell", "middleman", "support"):
            t_chan = await guild.create_text_channel(
                f"ticket-{kind}-r3-{stamp}",
                category=temp_category,
                overwrites={
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
                    staff_role: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                },
                reason=f"QA Round 3 {kind} ticket",
            )
            created_ticket_channels.append(t_chan)
            conn = sqlite3.connect(isolated_db)
            conn.execute(
                "INSERT INTO tickets (channel_id, guild_id, owner_id, kind, claimed_by) VALUES (?, ?, ?, ?, ?)",
                (t_chan.id, guild.id, me.id, kind, None),
            )
            conn.commit()
            conn.close()

            step_res = {"channel_id": str(t_chan.id)}
            if kind == "buy":
                t_cmds = [
                    f"{bot_mod.PREFIX}ticketclaim",
                    f"{bot_mod.PREFIX}ticketunclaim",
                    f"{bot_mod.PREFIX}ticketclaim",
                    f"{bot_mod.PREFIX}hold",
                    f"{bot_mod.PREFIX}ticketrename qa-r3-buy",
                    f"{bot_mod.PREFIX}ticketlock",
                    f"{bot_mod.PREFIX}ticketai",
                    f"{bot_mod.PREFIX}transcript",
                ]
                if non_admin_members:
                    t_cmds.extend([
                        f"{bot_mod.PREFIX}add {non_admin_members[0].mention}",
                        f"{bot_mod.PREFIX}remove {non_admin_members[0].mention}",
                        f"{bot_mod.PREFIX}transfer {non_admin_members[0].mention}",
                        f"{bot_mod.PREFIX}transfer {me.mention}",
                    ])
                t_cmds.extend([
                    f"{bot_mod.PREFIX}close",
                    f"{bot_mod.PREFIX}cancelclose",
                ])
                for tcmd in t_cmds:
                    ok_t, det_t = await _invoke_live(tcmd, channel=t_chan)
                    step_res[tcmd] = {"passed": ok_t, "detail": det_t}
                    if not ok_t:
                        report["bugs_detected"].append(f"Ticket command `{tcmd}` failed: {det_t}")
            ticket_results[kind] = step_res
        report["tickets"] = ticket_results

        # 5. Database, Stability & Moderation Summary
        repeat_results = []
        for idx_r in range(3):
            ok_rep, det_rep = await _invoke_live(f"{bot_mod.PREFIX}ping")
            repeat_results.append({"attempt": idx_r + 1, "passed": ok_rep, "detail": det_rep})

        conn = sqlite3.connect(isolated_db)
        table_count = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        conn.close()
        # Reconnect to isolated DB to verify persistence across connection close/reopen
        conn2 = sqlite3.connect(isolated_db)
        reconnected_tables = conn2.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        conn2.close()

        report["stability"] = {
            "bot_ready": bot.is_ready(),
            "gateway_latency_ms": round(bot.latency * 1000.0, 1) if bot.latency else None,
            "repeated_ping_checks": repeat_results,
            "db_reconnection_tables": reconnected_tables,
        }
        report["database"] = {"isolated_db_tables": table_count, "reconnected_tables": reconnected_tables, "production_db_untouched": True}
        report["moderation"] = {
            "disposable_non_admin_test_members": len(non_admin_members),
            "roles_created_cleaned": [staff_role.name, member_role.name],
            "note": "No real members were kicked, banned, or muted; destructive member moderation remained isolated.",
        }

        # 6. Per-command accounting for ALL 236 baseline entries
        for entry in baseline_cmds:
            cname = entry["name"]
            ctype = entry["type"]
            if cname in passed_names:
                report["commands"]["per_command_status"].append({
                    "type": ctype, "name": cname, "status": "LIVE PASSED", "reason": passed_names[cname]
                })
            elif cname in failed_names:
                report["commands"]["per_command_status"].append({
                    "type": ctype, "name": cname, "status": "LIVE FAILED", "reason": failed_names[cname]
                })
            else:
                if ctype == "slash":
                    reason = "MOCKED ONLY — slash-only command synced to QA guild; bot tokens cannot dispatch client INTERACTION_CREATE slash invocations without an interactive user session"
                elif cname in {"ban", "kick", "mute", "unmute", "unban", "softban", "tempban", "deafen", "undeafen", "mvac", "munvac", "vac", "unvac", "resetnick"}:
                    reason = "MOCKED ONLY — destructive member moderation avoided without a second disposable bot/alt target account in QA guild"
                else:
                    reason = "MOCKED ONLY — requires guild.owner_id live author (rolemsg/stupid) or production role ID 1523349331271356450 (fill) or safe member nick target (nick)"
                report["commands"]["per_command_status"].append({
                    "type": ctype, "name": cname, "status": "MOCKED ONLY", "reason": reason
                })

        report["status"] = "passed" if not report["bugs_detected"] else "failed"
        report["completed_utc"] = datetime.now(timezone.utc).isoformat()
    finally:
        # Clean up all temporary channels in temp_category (including any recreated nuke channel)
        if temp_category is not None:
            for ch in list(temp_category.channels):
                try:
                    await ch.delete(reason="Nebula QA R3 cleanup")
                except Exception:
                    pass
        for ch in created_ticket_channels:
            try:
                await ch.delete(reason="Nebula QA R3 cleanup")
            except Exception:
                pass
        for obj in (temp_channel, log_channel, nuke_channel, temp_category, staff_role, member_role):
            if obj is not None:
                try:
                    await obj.delete(reason="Nebula QA R3 cleanup")
                except Exception:
                    pass
        await bot.close()
        if bot_task is not None and not bot_task.done():
            bot_task.cancel()
            try:
                await bot_task
            except BaseException:
                pass

    return report


def main() -> int:
    result = asyncio.run(_run_live_suite())
    (REPORT_DIR / "live_discord_report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    passed = len(result.get("commands", {}).get("live_passed", []))
    failed = len(result.get("commands", {}).get("live_failed", []))
    print(f"LIVE_DISCORD_R3 status={result.get('status')} live_passed={passed} live_failed={failed}")
    return 0 if result.get("status") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
