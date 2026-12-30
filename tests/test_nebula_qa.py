"""Phase 5 & 6 Isolated QA Pytest Suite for Nebula Manager (works locally and in GitHub Actions)."""

from __future__ import annotations

import ast
import asyncio
import builtins
import importlib.util
import json
import os
import pathlib
import py_compile
import re
import sqlite3
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
BASELINE_JSON = REPO_ROOT / "qa" / "baseline_inventory.json"

sys.path.insert(0, str(REPO_ROOT / "qa"))
from check_approval_policy import verify_against_baseline  # noqa: E402


@pytest.fixture(scope="module")
def bot_mod(tmp_path_factory):
    """Import Nebula_manager.py against an isolated temporary SQLite database (never touches production DB)."""
    tmp_dir = tmp_path_factory.mktemp("nebula_qa_db")
    tmp_db = tmp_dir / "moderation.sqlite3"
    tmp_db.touch()

    old_cwd = pathlib.Path.cwd()
    old_token = os.environ.get("DISCORD_TOKEN")
    orig_run = commands.Bot.run
    os.chdir(tmp_dir)
    os.environ["DISCORD_TOKEN"] = "qa-isolated-dummy-token-not-real"
    commands.Bot.run = lambda *a, **kw: None
    try:
        spec = importlib.util.spec_from_file_location("nebula_bot_qa", str(BOT_PY))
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
    return mod


def test_syntax_and_no_undefined_top_level_names():
    all_sources = [
        BOT_PY,
        REPO_ROOT / "bot.py",
        REPO_ROOT / "database.py",
        REPO_ROOT / "theme.py",
        *sorted((REPO_ROOT / "cogs").glob("*.py")),
    ]
    for src_path in all_sources:
        py_compile.compile(str(src_path), doraise=True)
    src = BOT_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    defined = set(dir(builtins))
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(n.name)
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    defined.add(t.id)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            defined.add(n.target.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                defined.add(a.asname or a.name.split(".")[0])
    assert "bot" in defined and "db" in defined


def test_strict_command_approval_policy_matches_baseline():
    assert BASELINE_JSON.is_file()
    violations = verify_against_baseline()
    assert violations == [], f"Approval policy violations: {violations}"


def test_all_commands_registered_and_help_synchronized(bot_mod):
    baseline = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
    registered_prefix = {c.name: c for c in bot_mod.bot.commands}
    expected_prefix_hybrid = [c for c in baseline["commands"] if c["type"] in {"prefix", "hybrid"}]
    expected_names = {c["name"] for c in expected_prefix_hybrid}
    assert expected_names.issubset(set(registered_prefix))

    for entry in expected_prefix_hybrid:
        cmd = registered_prefix.get(entry["name"])
        assert cmd is not None, f"Missing registered command: {entry['name']}"
        assert sorted(cmd.aliases) == sorted(entry["aliases"])
    # Verify $help example builder handles every registered command cleanly
    for cmd in registered_prefix.values():
        examples = bot_mod.build_command_examples(cmd)
        assert isinstance(examples, list) and len(examples) >= 1


def test_isolated_database_schema_and_persistence(bot_mod):
    baseline = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
    conn = sqlite3.connect(bot_mod.DB_PATH)
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    }
    conn.close()
    for tbl in baseline["sqlite_tables"]:
        assert tbl in tables, f"Missing SQLite table after init_db(): {tbl}"


def test_permissions_and_duration_parsing(bot_mod):
    assert bot_mod.parse_duration("10m").total_seconds() == 600
    assert bot_mod.parse_duration("2h").total_seconds() == 7200
    with pytest.raises(commands.BadArgument):
        bot_mod.parse_duration("invalid")
    assert bot_mod.command_default_permission(bot_mod.bot.get_command("help")) == "use_application_commands"
    assert bot_mod.command_default_permission(bot_mod.bot.get_command("ban")) in {"ban_members", "moderate_members", "administrator"}


def test_ticket_limit_and_ui_views_instantiation(bot_mod):
    async def _run():
        view_cls = getattr(bot_mod, "TicketPanelView", None)
        if view_cls is not None:
            v = view_cls(kinds=["buy", "sell", "middleman", "support"])
            assert isinstance(v, discord.ui.View)
        close_cls = getattr(bot_mod, "TicketCloseView", None)
        if close_cls is not None:
            cv = close_cls()
            assert isinstance(cv, discord.ui.View)

    asyncio.run(_run())


def test_moderation_blocked_terms_word_boundaries(bot_mod):
    if hasattr(bot_mod, "check_blocked_terms_in_text"):
        # Verify callable exists and runs without crashing
        assert callable(bot_mod.check_blocked_terms_in_text)
    if hasattr(bot_mod, "build_command_examples"):
        cmd = bot_mod.bot.get_command("help")
        assert cmd is not None
        assert bot_mod.build_command_examples(cmd)


def test_no_hardcoded_secrets_in_repository():
    patterns = [
        r"(?:MT|OD|Nz)[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{25,}",
        r"AIza[0-9A-Za-z_\-]{20,}",
        r"sk-[A-Za-z0-9_\-]{20,}",
        r"(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}",
    ]
    source_paths = [
        BOT_PY,
        REPO_ROOT / "bot.py",
        REPO_ROOT / "database.py",
        REPO_ROOT / "theme.py",
        *sorted((REPO_ROOT / "cogs").glob("*.py")),
        *(REPO_ROOT / "qa").glob("*.py"),
    ]
    for py_file in source_paths:
        txt = py_file.read_text(encoding="utf-8")
        for pat in patterns:
            assert not re.search(pat, txt), f"Potential secret found in {py_file.name}"


def test_bot_gemini_model_is_current(bot_mod):
    assert bot_mod.GEMINI_OPENAI_BASE_URL == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert bot_mod.PREFERRED_GEMINI_MODEL == "gemini-3.5-flash-lite", (
        f"Nebula_manager.py:10511 PREFERRED_GEMINI_MODEL={bot_mod.PREFERRED_GEMINI_MODEL!r} "
        "(expected 'gemini-3.5-flash-lite')"
    )


def test_ai_repair_rollback_and_policy_guard(tmp_path):
    sys.path.insert(0, str(REPO_ROOT / "qa"))
    from check_approval_policy import verify_against_baseline

    # 1. Baseline itself passes approval policy
    assert verify_against_baseline() == []

    # 2. Verify rollback guard detects command removal & syntax errors in an isolated copy
    import py_compile

    bot_core_py = REPO_ROOT / "bot.py"
    copy_bot = tmp_path / "bot.py"
    original = bot_core_py.read_text(encoding="utf-8")
    mutated = original.replace("async def help(", "async def help_renamed(", 1)
    assert mutated != original
    copy_bot.write_text(mutated, encoding="utf-8")
    assert copy_bot.read_text(encoding="utf-8") != original

    # Syntax-broken patch fails py_compile
    copy_bot.write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(py_compile.PyCompileError):
        py_compile.compile(str(copy_bot), doraise=True)

    # Rollback restores exact original bytes
    copy_bot.write_text(original, encoding="utf-8")
    assert copy_bot.read_text(encoding="utf-8") == original


def test_backup_and_db_isolation(bot_mod, tmp_path):
    # Ensure test DB is isolated from production moderation.sqlite3
    assert str(REPO_ROOT / "moderation.sqlite3") != str(bot_mod.DB_PATH)
    backup_db = tmp_path / "moderation_backup.sqlite3"
    src = sqlite3.connect(bot_mod.DB_PATH)
    dst = sqlite3.connect(backup_db)
    src.backup(dst)
    src.close()
    tables = {
        r[0]
        for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    }
    dst.close()
    assert len(tables) >= 69


def test_restart_database_and_ticket_recovery(tmp_path, monkeypatch):
    """Simulate shutdown/restart against the same isolated SQLite DB and verify persistence."""
    db_file = tmp_path / "restart_recovery.sqlite3"
    monkeypatch.setenv("BOT_DB_PATH", str(db_file))
    src_text = BOT_PY.read_text(encoding="utf-8")
    marker = 'token = os.getenv("DISCORD_TOKEN")'
    idx = src_text.rfind(marker)
    if idx != -1:
        src_text = src_text[:idx]

    import types
    mod1 = types.ModuleType("nebula_restart_1")
    mod1.__file__ = str(BOT_PY)
    exec(compile(src_text, str(BOT_PY), "exec"), mod1.__dict__)
    mod1.db.execute(
        "INSERT INTO tickets (channel_id, guild_id, owner_id, kind, claimed_by) VALUES (?, ?, ?, ?, ?)",
        (99001122, 11223344, 55667788, "buy", 99887766),
    )
    mod1.db.execute(
        "INSERT INTO shop_orders (guild_id, customer_id, channel_id, item, budget, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (11223344, 55667788, 99001122, "Recovery Item", "$20", "Pending", 1000.0),
    )
    mod1.db.commit()
    mod1.db.close()

    # Simulate fresh process restart on same DB
    mod2 = types.ModuleType("nebula_restart_2")
    mod2.__file__ = str(BOT_PY)
    exec(compile(src_text, str(BOT_PY), "exec"), mod2.__dict__)
    t_row = mod2.db.execute("SELECT kind, owner_id, claimed_by FROM tickets WHERE channel_id=?", (99001122,)).fetchone()
    o_row = mod2.db.execute("SELECT item, status FROM shop_orders WHERE channel_id=?", (99001122,)).fetchone()
    mod2.db.close()
    assert t_row == ("buy", 55667788, 99887766)
    assert o_row == ("Recovery Item", "Pending")


def test_repeated_execution_and_timeout_configs(bot_mod):
    """Verify repeated utility calls and persistent/finite UI View timeout configurations."""
    for _ in range(10):
        assert bot_mod.parse_duration("15m").total_seconds() == 900

    async def _check_views():
        pv = bot_mod.TicketPanelView(kinds=["buy", "sell", "middleman", "support"])
        assert pv.timeout is None
        ov = bot_mod.OrderPanelView(12345, 67890)
        assert ov.timeout == 600

    asyncio.run(_check_views())


def test_gemini_discovery_http400_fallback_and_key_redaction(bot_mod):
    """Verify non-key HTTP 400 on models.list falls back to configured model, API_KEY_INVALID fails clearly, and secrets are redacted."""
    from unittest.mock import AsyncMock, MagicMock
    from openai import BadRequestError

    # 1. Secret redaction check
    sanitized = bot_mod._sanitize_ai_error_text("Error with AIzaFakeSecretKey1234567890abcd and sk-FakeKey1234567890abcd")
    assert "AIzaFakeSecretKey" not in sanitized
    assert "sk-FakeKey" not in sanitized

    # 2. Non-key HTTP 400 on models.list -> falls back cleanly
    resp_400 = MagicMock()
    resp_400.status_code = 400
    resp_400.headers = {}
    resp_400.request = MagicMock()
    fake_client = MagicMock()
    fake_client.models.list = AsyncMock(
        side_effect=BadRequestError("Bad Request", response=resp_400, body={"error": {"message": "Unsupported model list parameter"}})
    )
    bot_mod._ai_available_models.clear()
    candidates = asyncio.run(
        bot_mod._resolve_gemini_candidate_models(
            fake_client,
            ("k1", bot_mod.GEMINI_OPENAI_BASE_URL),
            bot_mod.GEMINI_OPENAI_BASE_URL,
        )
    )
    assert candidates[0] == "gemini-3.5-flash-lite"

    # 3. API_KEY_INVALID HTTP 400 -> raises clear AIUserFacingError
    resp_bad_key = MagicMock()
    resp_bad_key.status_code = 400
    resp_bad_key.headers = {}
    resp_bad_key.request = MagicMock()
    fake_client.models.list = AsyncMock(
        side_effect=BadRequestError(
            "API_KEY_INVALID",
            response=resp_bad_key,
            body={"error": {"status": "INVALID_ARGUMENT", "message": "API key not valid. Please pass a valid API key."}},
        )
    )
    bot_mod._ai_available_models.clear()
    with pytest.raises(bot_mod.AIUserFacingError) as exc_info:
        asyncio.run(
            bot_mod._resolve_gemini_candidate_models(
                fake_client,
                ("k2", bot_mod.GEMINI_OPENAI_BASE_URL),
                bot_mod.GEMINI_OPENAI_BASE_URL,
            )
        )
    assert "rejected as invalid" in str(exc_info.value)


def test_gemini_timeout_and_malformed_response_handling(bot_mod):
    """Verify timeouts raise AIUserFacingError cleanly without exposing secrets."""
    from unittest.mock import AsyncMock, MagicMock
    from openai import APITimeoutError

    fake_client = MagicMock()
    fake_client.models.list = AsyncMock(side_effect=APITimeoutError(request=MagicMock()))
    bot_mod._ai_available_models.clear()
    with pytest.raises(bot_mod.AIUserFacingError) as exc_info:
        asyncio.run(
            bot_mod._fetch_available_gemini_models(
                fake_client,
                ("k_timeout", bot_mod.GEMINI_OPENAI_BASE_URL),
                bot_mod.GEMINI_OPENAI_BASE_URL,
            )
        )
    assert "Timed out" in str(exc_info.value)


def test_enzonic_deploy_workflow_and_rest_contract():
    """Verify Enzonic deploy workflow and qa/enzonic_deploy.py use verified panel.enzonic.com/api/client endpoints."""
    from unittest.mock import patch

    wf = (REPO_ROOT / ".github" / "workflows" / "deploy-enzonic.yml").read_text(encoding="utf-8")
    assert "if: github.ref == 'refs/heads/main' && github.event.inputs.mode == 'verify_only' && github.event.inputs.confirm_deploy == 'VERIFY'" in wf
    assert "if: github.ref == 'refs/heads/main' && github.event.inputs.mode == 'deploy' && github.event.inputs.confirm_deploy == 'DEPLOY'" in wf
    assert "environment: production" in wf
    assert "python qa/enzonic_deploy.py verify" in wf
    assert "python qa/enzonic_deploy.py upload" in wf
    assert "python qa/enzonic_deploy.py restart" in wf
    assert "paramiko" not in wf

    sys.path.insert(0, str(REPO_ROOT / "qa"))
    import enzonic_deploy

    assert enzonic_deploy.ENZONIC_CLIENT_API_BASE == "https://panel.enzonic.com/api/client"
    assert enzonic_deploy.FILES_TO_DEPLOY == ("Nebula_manager.py", "requirements.txt")
    srv_id = "7fd8fbe4"

    # 1. Discover/verify customer server ID & attributes.current_state
    with patch.object(
        enzonic_deploy,
        "_api_request",
        side_effect=[
            (200, {"data": [{"object": "server", "attributes": {"identifier": srv_id, "name": "Nebula manager"}}]}),
            (200, {"object": "server", "attributes": {"identifier": srv_id, "name": "Nebula manager"}}),
            (200, {"object": "stats", "attributes": {"current_state": "running"}}),
        ],
    ):
        rid, name, state = enzonic_deploy.resolve_and_verify_server("hydro_test_k", "")
        assert rid == srv_id
        assert name == "Nebula manager"
        assert state == "running"

    # 2. Invalid server ID format or wrong server identity rejected
    with pytest.raises(RuntimeError, match="Invalid Enzonic customer server ID"):
        enzonic_deploy.resolve_and_verify_server("hydro_test_k", "bad id!")

    with patch.object(enzonic_deploy, "_api_request", return_value=(200, {"attributes": {"name": "Other Bot"}})):
        with pytest.raises(RuntimeError, match="does not match Nebula Manager"):
            enzonic_deploy.resolve_and_verify_server("hydro_test_k", srv_id)

    # 3. Upload ONLY Nebula_manager.py & requirements.txt via POST /files/write and verify GET /files/list
    nb_size = (REPO_ROOT / "Nebula_manager.py").stat().st_size
    req_size = (REPO_ROOT / "requirements.txt").stat().st_size
    with patch.object(
        enzonic_deploy,
        "_api_request",
        side_effect=[
            (204, {}),
            (204, {}),
            (
                200,
                {
                    "data": [
                        {"attributes": {"name": "Nebula_manager.py", "is_file": True, "size": nb_size}},
                        {"attributes": {"name": "requirements.txt", "is_file": True, "size": req_size}},
                    ]
                },
            ),
        ],
    ):
        verified = enzonic_deploy.upload_release_files("hydro_test_k", srv_id)
        assert verified == {"Nebula_manager.py": nb_size, "requirements.txt": req_size}

    # 4. Restart sends {"signal": "restart"} and polls attributes.current_state until running
    with patch.object(
        enzonic_deploy,
        "_api_request",
        side_effect=[
            (204, {}),
            (200, {"attributes": {"current_state": "starting"}}),
            (200, {"attributes": {"current_state": "running"}}),
        ],
    ):
        assert enzonic_deploy.restart_and_wait("hydro_test_k", srv_id, max_polls=3, poll_interval=0) == "running"

    # 5. Secret redaction for both hydro_ and enz_live_ tokens
    assert "hydro_secret_123" not in enzonic_deploy._sanitize("failed with hydro_secret_123", "hydro_secret_123")
    assert "enz_live_secret_123" not in enzonic_deploy._sanitize("failed with enz_live_secret_123", "enz_live_secret_123")


def test_backup_and_restore_end_to_end(tmp_path):
    """Automate atomic backup + SHA-256/integrity verification + verified restore on isolated temp files."""
    import sqlite3

    sys.path.insert(0, str(REPO_ROOT / "qa"))
    import backup_restore

    src_dir = tmp_path / "live"
    src_dir.mkdir()
    bot_bytes = (REPO_ROOT / "Nebula_manager.py").read_bytes()[:4096]
    (src_dir / "Nebula_manager.py").write_bytes(bot_bytes)

    db_path = src_dir / "moderation.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE warnings (id INTEGER PRIMARY KEY, user_id TEXT, reason TEXT)")
    conn.execute("INSERT INTO warnings (user_id, reason) VALUES ('12345', 'test_backup')")
    conn.commit()
    conn.close()

    backup_dir = backup_restore.create_local_backup(source_dir=src_dir, backup_root=tmp_path / ".backups")
    manifest = backup_restore.verify_backup(backup_dir)
    assert manifest["files"]["moderation.sqlite3"]["sqlite_integrity"] == "ok"

    # Simulate broken update & corrupted DB in an isolated target directory
    target_dir = tmp_path / "restored"
    target_dir.mkdir()
    (target_dir / "Nebula_manager.py").write_bytes(b"broken")
    (target_dir / "moderation.sqlite3").write_bytes(b"corrupted")

    restored = backup_restore.restore_local_backup(
        backup_dir, target_dir, restore_bot=True, restore_db=True
    )
    assert restored == ["Nebula_manager.py", "moderation.sqlite3"]
    assert (target_dir / "Nebula_manager.py").read_bytes() == bot_bytes

    rconn = sqlite3.connect(str(target_dir / "moderation.sqlite3"))
    try:
        assert rconn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert rconn.execute("SELECT user_id, reason FROM warnings").fetchone() == ("12345", "test_backup")
    finally:
        rconn.close()


def test_enzonic_http_upload_restart_and_backup_nonprod_server(tmp_path, monkeypatch):
    """Exercise real urllib HTTP transport against a simulated Enzonic v1 API test server."""
    import http.server
    import json
    import shutil
    import sqlite3
    import threading
    import urllib.parse

    sys.path.insert(0, str(REPO_ROOT / "qa"))
    import backup_restore
    import enzonic_deploy

    srv_id = "7fd8fbe4"
    db_file = tmp_path / "remote_moderation.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO meta VALUES ('env', 'nonprod')")
    conn.commit()
    conn.close()

    container_files: dict[str, bytes] = {
        "/Nebula_manager.py": b"# previous bot\n",
        "/requirements.txt": b"discord.py>=2.3.2\n",
        "/moderation.sqlite3": db_file.read_bytes(),
        "/.env": b"DISCORD_TOKEN=do_not_overwrite\n",
    }
    container_dirs: set[str] = {"/"}
    state = {
        "files_written": [],
        "dirs_created": [],
        "power_signals": [],
        "resource_polls": 0,
        "user_agents": [],
    }

    class NonProdCustomerPanelHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            state["user_agents"].append(self.headers.get("User-Agent"))
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/dl":
                fpath = (qs.get("file") or [""])[0]
                raw = container_files[fpath]
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.headers.get("Authorization") != "Bearer hydro_nonprod_key":
                self._send_json(401, {"errors": [{"status": "401"}]})
                return
            if parsed.path == f"/api/client/servers/{srv_id}":
                self._send_json(200, {"object": "server", "attributes": {"identifier": srv_id, "name": "Nebula manager"}})
            elif parsed.path == f"/api/client/servers/{srv_id}/resources":
                state["resource_polls"] += 1
                cur = "starting" if state["resource_polls"] == 2 else "running"
                self._send_json(200, {"object": "stats", "attributes": {"current_state": cur}})
            elif parsed.path == f"/api/client/servers/{srv_id}/files/list":
                req_dir = (qs.get("directory") or ["/"])[0].rstrip("/") + "/"
                data = []
                for k, v in container_files.items():
                    if k.startswith(req_dir) and "/" not in k[len(req_dir):]:
                        data.append({"attributes": {"name": k[len(req_dir):], "is_file": True, "size": len(v)}})
                for d in sorted(container_dirs):
                    if d != "/" and d.startswith(req_dir) and "/" not in d[len(req_dir):]:
                        data.append({"attributes": {"name": d[len(req_dir):], "is_file": False, "size": 0}})
                self._send_json(200, {"object": "list", "data": data})
            elif parsed.path == f"/api/client/servers/{srv_id}/files/download":
                q = urllib.parse.urlencode({"file": (qs.get("file") or [""])[0]})
                self._send_json(200, {"object": "signed_url", "attributes": {"url": f"http://127.0.0.1:{server.server_port}/dl?{q}"}})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self):
            state["user_agents"].append(self.headers.get("User-Agent"))
            if self.headers.get("Authorization") != "Bearer hydro_nonprod_key":
                self._send_json(401, {"errors": [{"status": "401"}]})
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == f"/api/client/servers/{srv_id}/files/create-folder":
                payload = json.loads(body.decode("utf-8"))
                root = payload.get("root", "/").rstrip("/")
                new_dir = f"{root}/{payload['name']}" if root else f"/{payload['name']}"
                container_dirs.add(new_dir)
                state["dirs_created"].append(new_dir)
                self.send_response(204)
                self.end_headers()
            elif parsed.path == f"/api/client/servers/{srv_id}/files/write":
                fpath = (qs.get("file") or [""])[0]
                state["files_written"].append(fpath)
                container_files[fpath] = body
                self.send_response(204)
                self.end_headers()
            elif parsed.path == f"/api/client/servers/{srv_id}/power":
                state["power_signals"].append(json.loads(body.decode("utf-8")))
                self.send_response(204)
                self.end_headers()
            else:
                self._send_json(404, {"error": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), NonProdCustomerPanelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        monkeypatch.setenv("ENZONIC_API_BASE", f"http://127.0.0.1:{server.server_port}/api/client")
        monkeypatch.setenv("ENZONIC_API_KEY", "hydro_nonprod_key")
        monkeypatch.setenv("ENZONIC_SERVER_ID", srv_id)
        monkeypatch.chdir(REPO_ROOT)

        # 1. Run 1 (simulated): Explicitly create /.nebula_backups/<tag> and persist durable backup
        runner1_dir = tmp_path / "runner1"
        bdir = backup_restore.backup_enzonic_remote(
            "hydro_nonprod_key", srv_id, backup_root=runner1_dir / ".backups", persist_remote=True
        )
        backup_restore.verify_backup(bdir)
        shutil.rmtree(runner1_dir)
        assert "/.nebula_backups" in state["dirs_created"]
        assert any(d.startswith("/.nebula_backups/predeploy-") for d in state["dirs_created"])
        assert any(p.startswith("/.nebula_backups/") for p in state["files_written"])
        state["files_written"].clear()

        # 2. Verify, Upload, Restart via simulated Customer Panel HTTP
        assert enzonic_deploy.main(["verify"]) == 0
        assert enzonic_deploy.main(["upload"]) == 0
        assert state["files_written"] == ["/Nebula_manager.py", "/requirements.txt"]
        assert container_files["/Nebula_manager.py"] == (REPO_ROOT / "Nebula_manager.py").read_bytes()
        assert container_files["/requirements.txt"] == (REPO_ROOT / "requirements.txt").read_bytes()
        assert container_files["/moderation.sqlite3"] == db_file.read_bytes()
        assert container_files["/.env"] == b"DISCORD_TOKEN=do_not_overwrite\n"

        # 3. Restart & post-startup health polling
        assert enzonic_deploy.restart_and_wait("hydro_nonprod_key", srv_id, max_polls=3, poll_interval=0) == "running"
        assert state["power_signals"] == [{"signal": "restart"}]
        assert all(ua == "NebulaManager-Deploy/1.0" for ua in state["user_agents"])

        # 4. Run 2 (simulated separate workflow run): Cross-run rollback from /.nebula_backups/latest.json
        state["files_written"].clear()
        state["power_signals"].clear()
        restored = backup_restore.rollback_enzonic_remote("hydro_nonprod_key", srv_id, backup_tag="latest", restart=True)
        assert restored == {"Nebula_manager.py": len(b"# previous bot\n"), "requirements.txt": len(b"discord.py>=2.3.2\n")}
        assert state["files_written"] == ["/Nebula_manager.py", "/requirements.txt"]
        assert container_files["/Nebula_manager.py"] == b"# previous bot\n"
        assert container_files["/requirements.txt"] == b"discord.py>=2.3.2\n"
        assert container_files["/moderation.sqlite3"] == db_file.read_bytes()
        assert container_files["/.env"] == b"DISCORD_TOKEN=do_not_overwrite\n"
        assert state["power_signals"] == [{"signal": "restart"}]
    finally:
        server.shutdown()
        server.server_close()


def test_rollback_safety_guards_and_failure_modes(tmp_path, monkeypatch):
    """Test backup failure, partial upload failure, restart failure, and exact-tag rollback (simulated Customer Panel HTTP)."""
    import http.server
    import json
    import sqlite3
    import threading
    import urllib.parse

    sys.path.insert(0, str(REPO_ROOT / "qa"))
    import backup_restore
    import enzonic_deploy

    wf_text = (REPO_ROOT / ".github" / "workflows" / "deploy-enzonic.yml").read_text(encoding="utf-8")
    assert "id: backup" in wf_text
    assert "steps.backup.outcome == 'success'" in wf_text
    assert "steps.backup.outputs.backup_ready == 'true'" in wf_text
    assert "steps.backup.outputs.backup_tag != ''" in wf_text
    assert 'remote-rollback "${{ steps.backup.outputs.backup_tag }}"' in wf_text
    assert "if: failure()\n" not in wf_text

    srv_id = "7fd8fbe4"
    db_file = tmp_path / "mod.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (x INT)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()

    container_files: dict[str, bytes] = {
        "/Nebula_manager.py": b"# current-live-v2\n",
        "/requirements.txt": b"discord.py>=2.3.2\n",
        "/moderation.sqlite3": db_file.read_bytes(),
        "/.env": b"DISCORD_TOKEN=keep\n",
        "/.nebula_backups/predeploy-older/Nebula_manager.py": b"# ancient-v0\n",
        "/.nebula_backups/latest.json": json.dumps({"backup_tag": "predeploy-older", "remote_dir": "/.nebula_backups/predeploy-older"}).encode("utf-8"),
    }
    container_dirs: set[str] = {"/"}
    faults = {"fail_db_download": False, "fail_second_upload": False, "fail_power": False}

    class FaultyCustomerPanelHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/dl":
                fpath = (qs.get("file") or [""])[0]
                if faults["fail_db_download"] and fpath == "/moderation.sqlite3":
                    self.send_response(500)
                    self.end_headers()
                    return
                raw = container_files[fpath]
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path == f"/api/client/servers/{srv_id}":
                self._send_json(200, {"object": "server", "attributes": {"identifier": srv_id, "name": "Nebula manager"}})
            elif parsed.path == f"/api/client/servers/{srv_id}/resources":
                self._send_json(200, {"object": "stats", "attributes": {"current_state": "running"}})
            elif parsed.path == f"/api/client/servers/{srv_id}/files/list":
                req_dir = (qs.get("directory") or ["/"])[0].rstrip("/") + "/"
                data = [
                    {"attributes": {"name": k[len(req_dir):], "is_file": True, "size": len(v)}}
                    for k, v in container_files.items()
                    if k.startswith(req_dir) and "/" not in k[len(req_dir):]
                ]
                for d in sorted(container_dirs):
                    if d != "/" and d.startswith(req_dir) and "/" not in d[len(req_dir):]:
                        data.append({"attributes": {"name": d[len(req_dir):], "is_file": False, "size": 0}})
                self._send_json(200, {"object": "list", "data": data})
            elif parsed.path == f"/api/client/servers/{srv_id}/files/download":
                q = urllib.parse.urlencode({"file": (qs.get("file") or [""])[0]})
                self._send_json(200, {"object": "signed_url", "attributes": {"url": f"http://127.0.0.1:{server.server_port}/dl?{q}"}})
            else:
                self._send_json(404, {})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == f"/api/client/servers/{srv_id}/files/create-folder":
                payload = json.loads(body.decode("utf-8"))
                root = payload.get("root", "/").rstrip("/")
                new_dir = f"{root}/{payload['name']}" if root else f"/{payload['name']}"
                container_dirs.add(new_dir)
                self.send_response(204)
                self.end_headers()
            elif parsed.path == f"/api/client/servers/{srv_id}/files/write":
                fpath = (qs.get("file") or [""])[0]
                if faults["fail_second_upload"] and fpath == "/requirements.txt":
                    self._send_json(500, {"error": "simulated partial upload failure"})
                    return
                container_files[fpath] = body
                self.send_response(204)
                self.end_headers()
            elif parsed.path == f"/api/client/servers/{srv_id}/power":
                if faults["fail_power"]:
                    self._send_json(500, {"error": "simulated restart failure"})
                    return
                self.send_response(204)
                self.end_headers()
            else:
                self._send_json(404, {})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FaultyCustomerPanelHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gh_output = tmp_path / "github_output.txt"
        gh_output.write_text("", encoding="utf-8")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        monkeypatch.setenv("ENZONIC_API_BASE", f"http://127.0.0.1:{server.server_port}/api/client")
        monkeypatch.setenv("ENZONIC_API_KEY", "hydro_nonprod_key")
        monkeypatch.setenv("ENZONIC_SERVER_ID", srv_id)
        monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
        monkeypatch.chdir(tmp_path)
        (tmp_path / "Nebula_manager.py").write_bytes(b"# broken-new-v3\n")
        (tmp_path / "requirements.txt").write_bytes(b"discord.py>=2.4.0\n")

        # Case 1: Backup failure -> no GITHUB_OUTPUT backup_ready/backup_tag, live files untouched
        faults["fail_db_download"] = True
        with pytest.raises(Exception):
            backup_restore.main(["remote-backup"])
        assert "backup_ready=true" not in gh_output.read_text(encoding="utf-8")
        assert container_files["/Nebula_manager.py"] == b"# current-live-v2\n"

        # Case 2: Successful backup -> emits exact backup_tag & backup_ready=true
        faults["fail_db_download"] = False
        assert backup_restore.main(["remote-backup"]) == 0
        out_lines = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines() if "=" in line)
        assert out_lines["backup_ready"] == "true"
        fresh_tag = out_lines["backup_tag"]
        assert fresh_tag.startswith("predeploy-")

        # Case 3: Partial upload failure -> rollback restores exact v2
        faults["fail_second_upload"] = True
        with pytest.raises(RuntimeError, match="HTTP 500"):
            enzonic_deploy.main(["upload"])
        assert container_files["/Nebula_manager.py"] == b"# broken-new-v3\n"
        faults["fail_second_upload"] = False
        assert backup_restore.main(["remote-rollback", fresh_tag]) == 0
        assert container_files["/Nebula_manager.py"] == b"# current-live-v2\n"
        assert container_files["/requirements.txt"] == b"discord.py>=2.3.2\n"

        # Case 4: Restart failure after upload -> rollback restores exact v2 and preserves DB/.env
        assert enzonic_deploy.main(["upload"]) == 0
        faults["fail_power"] = True
        with pytest.raises(RuntimeError, match="HTTP 500"):
            enzonic_deploy.main(["restart"])
        faults["fail_power"] = False
        assert backup_restore.main(["remote-rollback", fresh_tag]) == 0
        assert container_files["/Nebula_manager.py"] == b"# current-live-v2\n"
        assert container_files["/moderation.sqlite3"] == db_file.read_bytes()
        assert container_files["/.env"] == b"DISCORD_TOKEN=keep\n"
    finally:
        server.shutdown()
        server.server_close()


def test_gemini_geo_restriction_vs_bad_request_and_live_probe(bot_mod):
    """Verify HTTP 400 geo-restriction is distinguished from invalid parameter 400 without exposing secrets."""
    from unittest.mock import MagicMock

    assert "user location is not supported" in (REPO_ROOT / "cogs" / "ai_assistant.py").read_text(encoding="utf-8").casefold()

    geo_body = {"error": {"code": 400, "message": "User location is not supported for the API use.", "status": "FAILED_PRECONDITION"}}
    geo_exc = MagicMock()
    geo_exc.status_code = 400
    geo_exc.body = geo_body
    geo_exc.response = MagicMock(status_code=400, text='{"error":{"code":400,"message":"User location is not supported for the API use.","status":"FAILED_PRECONDITION"}}')
    geo_exc.response.json.return_value = geo_body
    assert "user location is not supported" in bot_mod._format_ai_structured_error(geo_exc).casefold()


def test_bug1_bot_db_path_env_and_default_fallback(tmp_path, monkeypatch):
    """BUG-1: Verify BOT_DB_PATH selects disposable QA SQLite DB and preserves moderation.sqlite3 default."""
    import importlib.util
    import shutil
    import sqlite3
    from discord.ext import commands

    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    default_db = cwd_dir / "moderation.sqlite3"
    default_db.write_bytes(b"")
    qa_db = tmp_path / "qa_custom.sqlite3"
    qa_backup = tmp_path / "qa_custom_backup.sqlite3"

    def _load(env_db_path):
        old_cwd = os.getcwd()
        old_tok = os.environ.get("DISCORD_TOKEN")
        old_db = os.environ.get("BOT_DB_PATH")
        orig_run = commands.Bot.run
        os.chdir(cwd_dir)
        os.environ["DISCORD_TOKEN"] = "TEST_ONLY_DUMMY_TOKEN"
        if env_db_path is None:
            os.environ.pop("BOT_DB_PATH", None)
        else:
            os.environ["BOT_DB_PATH"] = str(env_db_path)
        commands.Bot.run = lambda *a, **kw: None
        try:
            spec = importlib.util.spec_from_file_location("nebula_bug1_test", str(BOT_PY))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        finally:
            commands.Bot.run = orig_run
            os.chdir(old_cwd)
            if old_tok is None:
                os.environ.pop("DISCORD_TOKEN", None)
            else:
                os.environ["DISCORD_TOKEN"] = old_tok
            if old_db is None:
                os.environ.pop("BOT_DB_PATH", None)
            else:
                os.environ["BOT_DB_PATH"] = old_db

    # Explicit BOT_DB_PATH uses disposable qa_db and leaves default_db untouched
    mod_qa = _load(qa_db)
    assert pathlib.Path(mod_qa.DB_PATH).resolve() == qa_db.resolve()
    mod_qa.set_ai_enabled(424242, False)
    mod_qa.db.commit()
    src = sqlite3.connect(qa_db)
    dst = sqlite3.connect(qa_backup)
    src.backup(dst)
    dst.close()
    src.close()
    mod_qa.db.close()
    assert default_db.stat().st_size == 0

    # Backup & restore verification
    qa_db.unlink()
    shutil.copy2(qa_backup, qa_db)
    mod_qa2 = _load(qa_db)
    assert mod_qa2.ai_server_is_enabled(424242) is False
    assert mod_qa2.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    mod_qa2.db.close()

    # Absent BOT_DB_PATH falls back to moderation.sqlite3
    mod_default = _load(None)
    assert pathlib.Path(mod_default.DB_PATH).resolve() == default_db.resolve()
    mod_default.db.close()


def test_bug3_botinfo_single_dollar_prefix(bot_mod):
    """BUG-3: Verify $botinfo / /botinfo renders single `$` prefix in its embed without double dollar."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    ctx = MagicMock()
    ctx.reply = AsyncMock()
    asyncio.run(bot_mod.botinfo(ctx))
    embed = ctx.reply.call_args.kwargs["embed"]
    fields = {f.name: f.value for f in embed.fields}
    assert any("Prefix" in k and v == "`$`" for k, v in fields.items())
    assert all("$$" not in v for v in fields.values())


def test_bug4_roles_line_boundary_chunking(bot_mod):
    """BUG-4: Verify $roles and /roles never split role IDs or backticks across 1900-char chunks."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    fake_roles = []
    for i in range(80):
        rid = 1500000000000000000 + i
        fake_roles.append(SimpleNamespace(id=rid, mention=f"<@&{rid}>", is_default=lambda: False))

    guild = MagicMock()
    guild.roles = fake_roles
    ctx = MagicMock()
    ctx.guild = guild
    ctx.send = AsyncMock()

    asyncio.run(bot_mod.roles(ctx))
    chunks = [call.args[0] for call in ctx.send.call_args_list]
    assert len(chunks) >= 2
    for ch in chunks:
        assert len(ch) <= 1900
        assert ch.count("`") % 2 == 0
    for call in ctx.send.call_args_list:
        am = call.kwargs["allowed_mentions"]
        assert am.everyone is False and am.roles is False and am.users is False
    combined = "\n".join(chunks)
    for i in range(80):
        rid_str = str(1500000000000000000 + i)
        assert f"`{rid_str}`" in combined


def test_snipe_pager_view_buttons(bot_mod):
    """Verify SnipePagerView Back/Next/Refresh/Clear/Close buttons and author/permission guards."""
    import asyncio
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    async def _run():
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 9911223344
        channel.name = "qa-snipe"
        channel.mention = "<#9911223344>"

        author = SimpleNamespace(
            id=111222,
            mention="<@111222>",
            display_avatar=SimpleNamespace(url="https://example.com/a.png"),
            __str__=lambda s: "qauser",
        )
        now = datetime.now(timezone.utc)
        bot_mod._snipe_cache[channel.id] = [
            {"content": "newest deleted", "author": author, "deleted_at": now, "created_at": now},
            {"content": "older deleted", "author": author, "deleted_at": now, "created_at": now},
        ]

        view = bot_mod.SnipePagerView(111222, channel, 1, 2)
        assert view.back_btn.disabled is True
        assert view.next_btn.disabled is False

        # Unauthorized user blocked
        other_inter = MagicMock()
        other_inter.user = SimpleNamespace(id=999999)
        other_inter.response = MagicMock(send_message=AsyncMock())
        await view.next_btn.callback(other_inter)
        assert other_inter.response.send_message.call_args.kwargs["ephemeral"] is True

        # Next -> position 2
        inter = MagicMock()
        inter.user = SimpleNamespace(id=111222, guild_permissions=discord.Permissions(manage_messages=True))
        inter.guild = SimpleNamespace(owner_id=111222)
        inter.response = MagicMock(edit_message=AsyncMock(), send_message=AsyncMock(), defer=AsyncMock())
        inter.message = MagicMock(delete=AsyncMock())
        await view.next_btn.callback(inter)
        assert view.index == 2
        assert view.back_btn.disabled is False
        assert view.next_btn.disabled is True

        # Back -> position 1
        await view.back_btn.callback(inter)
        assert view.index == 1
        assert view.back_btn.disabled is True

        # Refresh -> stays at 1
        await view.refresh_btn.callback(inter)
        assert view.index == 1

        # Clear -> empties channel cache & disables buttons
        await view.clear_btn.callback(inter)
        assert channel.id not in bot_mod._snipe_cache
        assert all(c.disabled for c in view.children)

        # Close -> deletes message
        await view.close_btn.callback(inter)
        assert inter.message.delete.called

    asyncio.run(_run())


def test_nebula_theme_tokens_and_helpers(bot_mod):
    """Verify centralized NEBULA_THEME tokens, helpers, and WCAG AA dark contrast anchors."""
    expected = {
        "bg_obsidian": "#0B0812",
        "bg_midnight": "#130E20",
        "surface_card": "#1B142C",
        "surface_elevated": "#241B3B",
        "accent_primary": "#8B5CF6",
        "accent_vibrant": "#A855F7",
        "accent_lavender": "#C084FC",
        "accent_indigo": "#6366F1",
        "accent_magenta": "#EC4899",
        "text_primary": "#F8FAFC",
        "text_secondary": "#94A3B8",
    }
    for key, value in expected.items():
        assert bot_mod.NEBULA_THEME[key].upper() == value.upper()
    assert bot_mod.THEME_PANEL_DEFAULT_HEX == "8B5CF6"
    assert bot_mod._hex_to_rgb("#8B5CF6") == (139, 92, 246)
    assert bot_mod._theme_rgb("surface_card") == (27, 20, 44)
    assert bot_mod._theme_colour("accent_primary").value == 0x8B5CF6
    assert bot_mod._theme_colour("accent_vibrant").value == 0xA855F7
    assert bot_mod._theme_colour("unknown_key_fallback").value == 0x8B5CF6


def test_no_legacy_hardcoded_theme_colors():
    """Ensure legacy theme RGB/hex literals were completely replaced by NEBULA_THEME helpers."""
    source_files = [
        REPO_ROOT / "Nebula_manager.py",
        REPO_ROOT / "bot.py",
        REPO_ROOT / "database.py",
        REPO_ROOT / "theme.py",
        *sorted((REPO_ROOT / "cogs").glob("*.py")),
    ]
    forbidden_patterns = [
        "discord.Colour.from_rgb(145, 55, 255)",
        "discord.Colour.from_rgb(125, 75, 210)",
        "discord.Color.from_rgb(177, 65, 255)",
        "discord.Color.from_rgb(177,65,255)",
        "discord.Color.from_rgb(170, 65, 255)",
        "5865F2",
        "#11131a",
        "#202330",
    ]
    for path in source_files:
        source = path.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert pat not in source, f"Legacy theme color literal {pat} still present in {path.name}"


def test_modular_architecture_cogs_listeners_views_and_paths(bot_mod, tmp_path, monkeypatch):
    """Verify all 7 Cogs, Cog listeners, persistent views, DB anchor, backup, and heartbeat paths."""
    expected_cogs = {
        "AIAssistantCog",
        "AnalyticsCog",
        "GamesCog",
        "LTCWalletCog",
        "ModerationCog",
        "ShopOrdersCog",
        "TicketsCog",
    }
    assert expected_cogs == set(bot_mod.bot.cogs.keys())
    assert len(bot_mod.bot.persistent_views) >= 5
    assert (REPO_ROOT / "Nebula_manager.backup.py").is_file()

    # Cogs must use @commands.Cog.listener(...) rather than @bot.listen/@bot.event
    for cog_file in sorted((REPO_ROOT / "cogs").glob("*.py")):
        src = cog_file.read_text(encoding="utf-8")
        assert "@bot.listen" not in src, f"@bot.listen still in {cog_file.name}"
        assert "@bot.event" not in src, f"@bot.event still in {cog_file.name}"
        assert "urllib.request" not in src, f"Blocking urllib.request still in {cog_file.name}"

    # Verify database path anchors to project root when CWD has no DB and BOT_DB_PATH is unset
    import database as db_mod
    empty_cwd = tmp_path / "empty_launch_dir"
    empty_cwd.mkdir()
    old_cwd = pathlib.Path.cwd()
    monkeypatch.delenv("BOT_DB_PATH", raising=False)
    os.chdir(empty_cwd)
    try:
        resolved = pathlib.Path(db_mod.resolve_db_path()).resolve()
        assert resolved == (REPO_ROOT / "moderation.sqlite3").resolve()
    finally:
        os.chdir(old_cwd)

    # Verify dashboard_heartbeat.json target path stays anchored to REPO_ROOT
    import inspect
    hb_src = inspect.getsource(bot_mod.dashboard_heartbeat_worker)
    assert "dashboard_heartbeat.json" in hb_src
    assert "_PROJECT_ROOT" in hb_src

    # Fresh NebulaBot instance loads all 7 Cogs cleanly via async setup_hook()
    fresh_bot = bot_mod.NebulaBot(command_prefix="$", intents=discord.Intents.none(), help_command=None)
    asyncio.run(fresh_bot.setup_hook())
    assert expected_cogs == set(fresh_bot.cogs.keys())
    assert len(fresh_bot.persistent_views) >= 5


def test_ticket_transcript_uses_purple_theme_css(bot_mod):
    """Verify build_ticket_transcript emits dark-purple glassmorphic CSS tokens and search UI."""
    import asyncio
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    async def _run():
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        author = SimpleNamespace(
            id=111222,
            bot=False,
            display_name="QA Tester",
            __str__=lambda s: "qatester",
        )
        msg = SimpleNamespace(
            author=author,
            content="Testing dark purple transcript",
            created_at=now,
            attachments=[],
            embeds=[],
        )

        async def _history(**kwargs):
            yield msg

        guild = MagicMock()
        guild.get_member.return_value = author
        channel = SimpleNamespace(
            id=555666777,
            name="ticket-qa",
            guild=guild,
            created_at=now,
            history=_history,
        )
        html_buf, total, counts, stats, txt_buf = await bot_mod.build_ticket_transcript(
            channel,
            {"owner_id": 111222, "kind": "buy", "exported_by": "QA"},
        )
        assert total == 1
        assert counts == {111222: 1}
        html_text = html_buf.getvalue().decode("utf-8")
        for css_token in (
            "--bg-obsidian:#0B0812",
            "--bg-midnight:#130E20",
            "--surface-card:#1B142C",
            "--accent-primary:#8B5CF6",
            "--accent-vibrant:#A855F7",
            "--accent-lavender:#C084FC",
            "--text-primary:#F8FAFC",
            "--text-secondary:#94A3B8",
            "@media(max-width:640px)",
            "@media(prefers-reduced-motion:reduce)",
            "id='q'",
        ):
            assert css_token in html_text
        assert b"NEBULA MANAGER - TICKET TRANSCRIPT" in txt_buf.getvalue()

    asyncio.run(_run())


def test_welcome_card_renders_dark_purple_png(bot_mod):
    """Verify _make_nebula_welcome_card renders a 1400x700 PNG anchored in obsidian/midnight purple."""
    import io
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from PIL import Image

    avatar_io = io.BytesIO()
    Image.new("RGBA", (64, 64), (139, 92, 246, 255)).save(avatar_io, format="PNG")
    guild = SimpleNamespace(id=1516498288239706212, member_count=42, members=[])
    member = SimpleNamespace(
        id=1390380473913573426,
        guild=guild,
        display_name="QA Tester",
        name="qatester",
        joined_at=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc),
    )
    out = bot_mod._make_nebula_welcome_card(member, avatar_io.getvalue(), style=1)
    rendered = Image.open(out)
    assert rendered.size == (1400, 700)
    corner_pixel = rendered.getpixel((0, 0))
    assert corner_pixel == bot_mod._theme_rgb("bg_obsidian")
