"""Automated pre-deploy backup & verified restore for Nebula Manager.

Supports:
1. Local atomic backup of Nebula_manager.py + moderation.sqlite3 (via sqlite3.Connection.backup).
2. Read-only remote pre-deploy backup from Enzonic Customer API (GET .../files/download).
3. Cryptographic SHA-256 + SQLite PRAGMA integrity_check verification and verified restore.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import urllib.parse
import urllib.request

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(pathlib.Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import enzonic_deploy  # noqa: E402


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_integrity_ok(db_path: pathlib.Path) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        return bool(row and row[0] == "ok")
    finally:
        conn.close()


def _atomic_sqlite_copy(src_db: pathlib.Path, dst_db: pathlib.Path) -> None:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = dst_db.with_name(f".{dst_db.name}.tmp")
    if tmp_db.exists():
        tmp_db.unlink()
    src_conn = sqlite3.connect(str(src_db))
    dst_conn = sqlite3.connect(str(tmp_db))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    os.replace(tmp_db, dst_db)


def create_local_backup(
    source_dir: pathlib.Path = ROOT_DIR,
    backup_root: pathlib.Path | None = None,
    bot_filename: str = "Nebula_manager.py",
    db_filename: str = "moderation.sqlite3",
) -> pathlib.Path:
    """Create a timestamped, integrity-verified backup of Nebula_manager.py and moderation.sqlite3."""
    backup_base = backup_root or (source_dir / ".backups")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = backup_base / f"backup-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    src_bot = source_dir / bot_filename
    src_db = source_dir / db_filename
    if not src_bot.is_file():
        raise FileNotFoundError(f"Missing bot source file: {src_bot}")
    if not src_db.is_file():
        raise FileNotFoundError(f"Missing SQLite database: {src_db}")

    dst_bot = backup_dir / bot_filename
    dst_db = backup_dir / db_filename
    shutil.copy2(src_bot, dst_bot)
    _atomic_sqlite_copy(src_db, dst_db)

    if not _sqlite_integrity_ok(dst_db):
        raise RuntimeError(f"Backed-up SQLite failed integrity_check: {dst_db}")

    manifest = {
        "created_utc": stamp,
        "source": "local",
        "files": {
            bot_filename: {"size": dst_bot.stat().st_size, "sha256": _sha256(dst_bot)},
            db_filename: {
                "size": dst_db.stat().st_size,
                "sha256": _sha256(dst_db),
                "sqlite_integrity": "ok",
            },
        },
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return backup_dir


def verify_backup(backup_dir: pathlib.Path) -> dict:
    """Verify SHA-256 checksums and SQLite integrity of an existing backup directory."""
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {backup_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files") or {}
    if not files:
        raise RuntimeError("Backup manifest contains no files.")

    for fname, meta in files.items():
        fpath = backup_dir / fname
        if not fpath.is_file():
            raise FileNotFoundError(f"Backup missing file: {fpath}")
        actual_hash = _sha256(fpath)
        if actual_hash != meta.get("sha256"):
            raise RuntimeError(f"Checksum mismatch for {fname}: expected={meta.get('sha256')} actual={actual_hash}")
        if fname.endswith(".sqlite3") and not _sqlite_integrity_ok(fpath):
            raise RuntimeError(f"SQLite integrity check failed for {fpath}")
    return manifest


def restore_local_backup(
    backup_dir: pathlib.Path,
    target_dir: pathlib.Path,
    restore_bot: bool = True,
    restore_db: bool = False,
    bot_filename: str = "Nebula_manager.py",
    db_filename: str = "moderation.sqlite3",
) -> list[str]:
    """Verify backup and restore selected files into target_dir."""
    manifest = verify_backup(backup_dir)
    restored: list[str] = []
    target_dir.mkdir(parents=True, exist_ok=True)

    if restore_bot and bot_filename in manifest["files"]:
        src = backup_dir / bot_filename
        dst = target_dir / bot_filename
        shutil.copy2(src, dst)
        if _sha256(dst) != manifest["files"][bot_filename]["sha256"]:
            raise RuntimeError(f"Restored {bot_filename} failed SHA-256 verification.")
        restored.append(bot_filename)

    if restore_db and db_filename in manifest["files"]:
        src = backup_dir / db_filename
        dst = target_dir / db_filename
        _atomic_sqlite_copy(src, dst)
        if not _sqlite_integrity_ok(dst):
            raise RuntimeError(f"Restored {db_filename} failed SQLite integrity verification.")
        restored.append(db_filename)

    return restored


def backup_enzonic_remote(
    api_key: str,
    server_id: str,
    backup_root: pathlib.Path | None = None,
    files: tuple[str, ...] = ("Nebula_manager.py", "moderation.sqlite3"),
) -> pathlib.Path:
    """Download read-only pre-deploy snapshot from Enzonic Customer API via signed download URLs."""
    resolved_id, _, _ = enzonic_deploy.resolve_and_verify_server(api_key, server_id)
    backup_base = backup_root or (ROOT_DIR / ".backups")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = backup_base / f"enzonic-{resolved_id}-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    manifest_files: dict[str, dict] = {}
    for fname in files:
        query = urllib.parse.urlencode({"file": f"/{fname}"})
        _, dl = enzonic_deploy._api_request("GET", f"/servers/{resolved_id}/files/download?{query}", api_key)
        url = str(((dl or {}).get("attributes") or {}).get("url") or "").strip()
        if not url:
            raise RuntimeError(f"Enzonic download response missing attributes.url for {fname}")

        req = urllib.request.Request(url, headers={"User-Agent": "NebulaManager-Deploy/1.0"})
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            data = resp.read()
        out_path = backup_dir / fname
        out_path.write_bytes(data)

        entry: dict[str, object] = {"size": len(data), "sha256": _sha256(out_path)}
        if fname.endswith(".sqlite3"):
            if not _sqlite_integrity_ok(out_path):
                raise RuntimeError(f"Downloaded {fname} failed SQLite PRAGMA integrity_check.")
            entry["sqlite_integrity"] = "ok"
        manifest_files[fname] = entry

    manifest = {"created_utc": stamp, "source": f"enzonic:{resolved_id}", "files": manifest_files}
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return backup_dir


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "local-backup":
        bdir = create_local_backup()
        verify_backup(bdir)
        print(f"LOCAL_BACKUP_OK: {bdir}")
        return 0
    if cmd == "verify":
        if len(args) < 2:
            print("Usage: python qa/backup_restore.py verify <backup_dir>")
            return 2
        verify_backup(pathlib.Path(args[1]))
        print(f"BACKUP_VERIFY_OK: {args[1]}")
        return 0
    if cmd == "remote-backup":
        api_key = (os.getenv("ENZONIC_API_KEY") or "").strip()
        server_id = (os.getenv("ENZONIC_SERVER_ID") or "").strip()
        if not api_key:
            print("Missing ENZONIC_API_KEY.")
            return 1
        bdir = backup_enzonic_remote(api_key, server_id)
        verify_backup(bdir)
        print(f"REMOTE_BACKUP_OK: {bdir}")
        return 0
    print("Usage: python qa/backup_restore.py [local-backup|verify <dir>|remote-backup]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
