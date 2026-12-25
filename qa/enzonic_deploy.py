"""Verified Enzonic File Upload & Power REST API helper for Nebula Manager deployment.

Official docs: https://reseller.enzonic.com/docs
Required scopes: servers:read, servers:files, servers:power
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
import uuid

ENZONIC_API_BASE = "https://reseller.enzonic.com/api/v1"
REQUIRED_SCOPES = {"servers:read", "servers:files", "servers:power"}
FILES_TO_DEPLOY = ("Nebula_manager.py", "requirements.txt")


def _sanitize(text: str, api_key: str = "") -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = re.sub(r"enz_live_[0-9A-Za-z_\-]+", "[REDACTED_ENZONIC_KEY]", cleaned)
    return cleaned


def _api_request(method: str, path: str, api_key: str, body: dict | None = None, timeout: float = 20.0) -> dict:
    base = (os.getenv("ENZONIC_API_BASE") or ENZONIC_API_BASE).strip().rstrip("/")
    url = f"{base}{path}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    raw_body = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_body = json.dumps(body).encode("utf-8")

    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload_text = resp.read().decode("utf-8")
            return json.loads(payload_text) if payload_text.strip() else {}
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Enzonic API HTTP {exc.code} on {method} {path}: {_sanitize(exc.reason, api_key)}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Enzonic API error on {method} {path}: {_sanitize(str(exc), api_key)}") from exc


def _upload_multipart_files(upload_url: str, file_paths: tuple[str, ...] = FILES_TO_DEPLOY, timeout: float = 30.0) -> int:
    boundary = f"----NebulaBoundary{uuid.uuid4().hex}"
    body_parts: list[bytes] = []
    for fname in file_paths:
        p = pathlib.Path(fname)
        if not p.is_file():
            raise RuntimeError(f"Missing deployment file: {fname}")
        content = p.read_bytes()
        body_parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files"; filename="{p.name}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8")
            + content
            + b"\r\n"
        )
    body_parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    payload = b"".join(body_parts)

    req = urllib.request.Request(
        upload_url,
        data=payload,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(payload)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 201, 204):
                raise RuntimeError(f"Unexpected upload HTTP status: {resp.status}")
            return resp.status
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Enzonic file upload HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Enzonic file upload error: {exc}") from exc


def verify_key_and_scopes(api_key: str) -> list[str]:
    """Verify key via GET /api/v1/me and confirm servers:read, servers:files, servers:power are active."""
    me = _api_request("GET", "/me", api_key)
    key_obj = (me.get("data") or {}).get("key") if isinstance(me, dict) else None
    if not isinstance(key_obj, dict):
        raise RuntimeError("Enzonic GET /me response missing 'data.key'.")
    active = [str(s) for s in (key_obj.get("active_scopes") or key_obj.get("scopes") or [])]
    missing = sorted(REQUIRED_SCOPES - set(active))
    if missing:
        raise RuntimeError(f"Enzonic API key missing required scopes: {', '.join(missing)}")
    return active


def resolve_and_verify_server(api_key: str, configured_server_id: str = "") -> tuple[str, str, str]:
    """Discover or verify srv_* ID via GET /servers and GET /servers/{id}, plus initial data.state."""
    target_id = configured_server_id.strip()
    if not target_id:
        listing = _api_request("GET", "/servers", api_key)
        servers = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(servers, list):
            raise RuntimeError("Enzonic GET /servers response missing 'data' list.")
        matches = [s for s in servers if "nebula" in str((s or {}).get("name") or "").casefold()]
        if len(matches) != 1:
            raise RuntimeError(f"Expected 1 Nebula Manager server from GET /servers, found {len(matches)}.")
        target_id = str(matches[0].get("id") or "").strip()

    if not re.fullmatch(r"srv_[0-9a-z]{16}", target_id):
        raise RuntimeError(f"Invalid API server ID format: {target_id!r} (expected srv_[0-9a-z]{{16}}).")

    info = _api_request("GET", f"/servers/{target_id}", api_key)
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Refusing deploy: Enzonic GET /servers/{id} response missing 'data' object.")

    srv_name = str(data.get("name") or "").strip()
    if not srv_name or "nebula" not in srv_name.casefold():
        raise RuntimeError(f"Refusing deploy: Enzonic server '{srv_name}' does not match Nebula Manager.")

    resources = _api_request("GET", f"/servers/{target_id}/resources", api_key)
    res_data = resources.get("data") if isinstance(resources, dict) else None
    if not isinstance(res_data, dict) or "state" not in res_data:
        raise RuntimeError("Enzonic GET /servers/{id}/resources response missing 'data.state'.")

    state = str(res_data.get("state") or "").strip().lower()
    return target_id, srv_name, state


def upload_release_files(api_key: str, server_id: str, directory: str = "/") -> list[str]:
    """Request single-purpose upload URL and upload ONLY Nebula_manager.py and requirements.txt."""
    url_resp = _api_request("POST", f"/servers/{server_id}/files/upload-url", api_key, body={"directory": directory})
    url_data = url_resp.get("data") if isinstance(url_resp, dict) else None
    upload_url = str((url_data or {}).get("url") or "").strip()
    if not upload_url.startswith("https://"):
        raise RuntimeError("Enzonic POST /files/upload-url did not return a valid HTTPS upload URL.")

    _upload_multipart_files(upload_url, FILES_TO_DEPLOY)
    return list(FILES_TO_DEPLOY)


def restart_and_wait(api_key: str, server_id: str, max_polls: int = 12, poll_interval: float = 5.0) -> str:
    """Send restart signal, verify data.accepted == true, and poll data.state until running."""
    power_resp = _api_request("POST", f"/servers/{server_id}/power", api_key, body={"signal": "restart"})
    power_data = power_resp.get("data") if isinstance(power_resp, dict) else None
    if not isinstance(power_data, dict) or power_data.get("accepted") is not True:
        raise RuntimeError("Enzonic POST /servers/{id}/power did not return data.accepted = true.")

    for attempt in range(1, max_polls + 1):
        if poll_interval > 0:
            time.sleep(poll_interval)
        res = _api_request("GET", f"/servers/{server_id}/resources", api_key)
        res_data = res.get("data") if isinstance(res, dict) else None
        state = str((res_data or {}).get("state") or "").strip().lower()
        print(f"Poll {attempt}/{max_polls}: data.state={state}")
        if state == "running":
            return state

    raise RuntimeError(f"Bot process did not reach 'running' state within {max_polls} polls.")


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in {"verify", "upload", "restart"}:
        print("Usage: python qa/enzonic_deploy.py [verify|upload|restart]")
        return 2

    api_key = (os.getenv("ENZONIC_API_KEY") or "").strip()
    server_id = (os.getenv("ENZONIC_SERVER_ID") or "").strip()
    if not api_key:
        print("Missing ENZONIC_API_KEY.")
        return 1

    scopes = verify_key_and_scopes(api_key)
    resolved_id, name, state = resolve_and_verify_server(api_key, server_id)
    if args[0] == "verify":
        print(f"Verified key scopes={scopes} server={resolved_id} (data.name={name!r}, data.state={state!r})")
        return 0
    if args[0] == "upload":
        uploaded = upload_release_files(api_key, resolved_id, directory="/")
        print(f"Uploaded via Enzonic File Upload API: {uploaded}")
        return 0

    final_state = restart_and_wait(api_key, resolved_id)
    print(f"Enzonic bot process verified running (data.state={final_state!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
