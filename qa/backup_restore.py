"""Automated pre-deploy backup & verified rollback/restore for Nebula Manager.

Supports:
1. Local atomic backup of Nebula_manager.py + moderation.sqlite3 (via sqlite3.Connection.backup).
2. Durable, private pre-deploy backup stored on Enzonic's persistent container disk
   (/.nebula_backups/<stamp>/) so backups survive ephemeral GitHub Actions runners
   without ever uploading an unencrypted SQLite DB to a public repo or public artifacts.
3. Verified cross-run rollback that restores ONLY Nebula_manager.py and requirements.txt
   from /.nebula_backups/<stamp>/, verifies SHA-256 & SQLite integrity, and never
   overwrites the active /moderation.sqlite3 or /.env.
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
import tempfile
import urllib.parse
import urllib.request

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(pathlib.Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import enzonic_deploy  # noqa: E402

REMOTE_BACKUP_ROOT = "/.nebula_backups"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
    """Create a timestamped, integrity-verified local backup of Nebula_manager.py and moderation.sqlite3."""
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


def _download_remote_bytes(api_key: str, server_id: str, remote_path: str) -> bytes:
    query = urllib.parse.urlencode({"file": remote_path})
    _, dl = enzonic_deploy._api_request("GET", f"/servers/{server_id}/files/download?{query}", api_key)
    url = str(((dl or {}).get("attributes") or {}).get("url") or "").strip()
    if not url:
        raise RuntimeError(f"Enzonic download response missing attributes.url for {remote_path}")
    req = urllib.request.Request(url, headers={"User-Agent": "NebulaManager-Deploy/1.0"})
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        return resp.read()


def _write_remote_bytes(api_key: str, server_id: str, remote_path: str, data: bytes) -> None:
    query = urllib.parse.urlencode({"file": remote_path})
    status, _ = enzonic_deploy._api_request(
        "POST",
        f"/servers/{server_id}/files/write?{query}",
        api_key,
        raw_bytes=data,
        content_type="text/plain",
    )
    if status not in (200, 204):
        raise RuntimeError(f"Unexpected HTTP {status} writing {remote_path}")


def backup_enzonic_remote(
    api_key: str,
    server_id: str,
    backup_root: pathlib.Path | None = None,
    files: tuple[str, ...] = ("Nebula_manager.py", "requirements.txt", "moderation.sqlite3"),
    persist_remote: bool = True,
) -> pathlib.Path:
    """Download pre-deploy snapshot, verify SQLite integrity, and persist privately on Enzonic (/.nebula_backups/)."""
    resolved_id, _, _ = enzonic_deploy.resolve_and_verify_server(api_key, server_id)
    backup_base = backup_root or (ROOT_DIR / ".backups")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = backup_base / f"enzonic-{resolved_id}-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    manifest_files: dict[str, dict] = {}
    verified_payloads: dict[str, bytes] = {}
    for fname in files:
        raw = _download_remote_bytes(api_key, resolved_id, f"/{fname}")
        out_path = backup_dir / fname
        out_path.write_bytes(raw)

        if fname.endswith(".sqlite3"):
            # Produce an atomic, self-contained SQLite snapshot and verify integrity.
            clean_path = backup_dir / f".clean_{fname}"
            _atomic_sqlite_copy(out_path, clean_path)
            os.replace(clean_path, out_path)
            if not _sqlite_integrity_ok(out_path):
                raise RuntimeError(f"Downloaded {fname} failed SQLite PRAGMA integrity_check.")
            raw = out_path.read_bytes()
            entry: dict[str, object] = {"size": len(raw), "sha256": _sha256_bytes(raw), "sqlite_integrity": "ok"}
        else:
            entry = {"size": len(raw), "sha256": _sha256_bytes(raw)}
        manifest_files[fname] = entry
        verified_payloads[fname] = raw

    remote_tag = f"predeploy-{stamp}"
    manifest = {
        "created_utc": stamp,
        "backup_tag": remote_tag,
        "source": f"enzonic:{resolved_id}",
        "remote_dir": f"{REMOTE_BACKUP_ROOT}/{remote_tag}",
        "files": manifest_files,
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
    (backup_dir / "manifest.json").write_bytes(manifest_bytes)

    if persist_remote:
        remote_dir = f"{REMOTE_BACKUP_ROOT}/{remote_tag}"
        for fname, payload in verified_payloads.items():
            _write_remote_bytes(api_key, resolved_id, f"{remote_dir}/{fname}", payload)
        _write_remote_bytes(api_key, resolved_id, f"{remote_dir}/manifest.json", manifest_bytes)
        latest_ptr = json.dumps({"backup_tag": remote_tag, "remote_dir": remote_dir, "created_utc": stamp}).encode("utf-8")
        _write_remote_bytes(api_key, resolved_id, f"{REMOTE_BACKUP_ROOT}/latest.json", latest_ptr)

        dir_query = urllib.parse.urlencode({"directory": remote_dir})
        _, listing = enzonic_deploy._api_request("GET", f"/servers/{resolved_id}/files/list?{dir_query}", api_key)
        remote_sizes = {
            str(((item or {}).get("attributes") or {}).get("name") or ""): int(
                ((item or {}).get("attributes") or {}).get("size") or 0
            )
            for item in (listing.get("data") or [])
            if ((item or {}).get("attributes") or {}).get("is_file")
        }
        for fname, payload in verified_payloads.items():
            if remote_sizes.get(fname) != len(payload):
                raise RuntimeError(f"Durable remote backup size mismatch for {fname}")

    return backup_dir


def rollback_enzonic_remote(
    api_key: str,
    server_id: str,
    backup_tag: str = "latest",
    restart: bool = True,
) -> dict[str, int]:
    """Restore ONLY Nebula_manager.py & requirements.txt from durable /.nebula_backups/<tag>/ without touching moderation.sqlite3."""
    resolved_id, _, _ = enzonic_deploy.resolve_and_verify_server(api_key, server_id)
    if backup_tag == "latest":
        latest_raw = _download_remote_bytes(api_key, resolved_id, f"{REMOTE_BACKUP_ROOT}/latest.json")
        latest = json.loads(latest_raw.decode("utf-8"))
        remote_dir = str(latest.get("remote_dir") or "").strip()
        if not remote_dir.startswith(f"{REMOTE_BACKUP_ROOT}/"):
            raise RuntimeError(f"Invalid latest backup pointer: {remote_dir!r}")
    else:
        remote_dir = f"{REMOTE_BACKUP_ROOT}/{backup_tag.strip('/')}"

    manifest_raw = _download_remote_bytes(api_key, resolved_id, f"{remote_dir}/manifest.json")
    manifest = json.loads(manifest_raw.decode("utf-8"))
    files_meta = manifest.get("files") or {}

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = pathlib.Path(tmpdir)
        # Verify backed-up SQLite integrity read-only without ever writing it back to /moderation.sqlite3.
        if "moderation.sqlite3" in files_meta:
            db_bytes = _download_remote_bytes(api_key, resolved_id, f"{remote_dir}/moderation.sqlite3")
            if _sha256_bytes(db_bytes) != files_meta["moderation.sqlite3"].get("sha256"):
                raise RuntimeError("Rollback aborted: backed-up moderation.sqlite3 SHA-256 mismatch.")
            tmp_db = tmp_path / "moderation.sqlite3"
            tmp_db.write_bytes(db_bytes)
            if not _sqlite_integrity_ok(tmp_db):
                raise RuntimeError("Rollback aborted: backed-up moderation.sqlite3 failed integrity_check.")

        restored_sizes: dict[str, int] = {}
        for fname in enzonic_deploy.FILES_TO_DEPLOY:
            if fname not in files_meta:
                raise RuntimeError(f"Rollback aborted: {fname} missing from backup manifest.")
            raw = _download_remote_bytes(api_key, resolved_id, f"{remote_dir}/{fname}")
            if _sha256_bytes(raw) != files_meta[fname].get("sha256"):
                raise RuntimeError(f"Rollback aborted: SHA-256 mismatch for {fname}.")
            _write_remote_bytes(api_key, resolved_id, f"/{fname}", raw)
            restored_sizes[fname] = len(raw)

    dir_query = urllib.parse.urlencode({"directory": "/"})
    _, listing = enzonic_deploy._api_request("GET", f"/servers/{resolved_id}/files/list?{dir_query}", api_key)
    remote_sizes = {
        str(((item or {}).get("attributes") or {}).get("name") or ""): int(
            ((item or {}).get("attributes") or {}).get("size") or 0
        )
        for item in (listing.get("data") or [])
        if ((item or {}).get("attributes") or {}).get("is_file")
    }
    for fname, expected_size in restored_sizes.items():
        if remote_sizes.get(fname) != expected_size:
            raise RuntimeError(f"Rollback verification failed for {fname}: remote={remote_sizes.get(fname)} expected={expected_size}")

    if restart:
        enzonic_deploy.restart_and_wait(api_key, resolved_id)

    return restored_sizes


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
    if cmd in {"remote-backup", "remote-rollback"}:
        api_key = (os.getenv("ENZONIC_API_KEY") or "").strip()
        server_id = (os.getenv("ENZONIC_SERVER_ID") or "").strip()
        if not api_key:
            print("Missing ENZONIC_API_KEY.")
            return 1
        if cmd == "remote-backup":
            bdir = backup_enzonic_remote(api_key, server_id, persist_remote=True)
            manifest = verify_backup(bdir)
            tag = str(manifest.get("backup_tag") or "").strip()
            gh_out = os.getenv("GITHUB_OUTPUT")
            if gh_out and tag:
                with open(gh_out, "a", encoding="utf-8") as f:
                    f.write(f"backup_tag={tag}\n")
                    f.write("backup_ready=true\n")
            print(f"REMOTE_BACKUP_OK: {bdir} (tag={tag})")
            return 0
        tag = args[1] if len(args) > 1 else "latest"
        restored = rollback_enzonic_remote(api_key, server_id, backup_tag=tag, restart=True)
        print(f"REMOTE_ROLLBACK_OK: {restored}")
        return 0
    print("Usage: python qa/backup_restore.py [local-backup|verify <dir>|remote-backup|remote-rollback [tag]]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
