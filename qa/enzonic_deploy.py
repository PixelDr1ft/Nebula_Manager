"""Official Enzonic Customer Hosting Panel API helper for Nebula Manager deployment.

Official customer docs: https://panel.enzonic.com/account/developers
Base URL: https://panel.enzonic.com/api/client
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ENZONIC_CLIENT_API_BASE = "https://panel.enzonic.com/api/client"
FILES_TO_DEPLOY = ("Nebula_manager.py", "requirements.txt")
SERVER_ID_RE = re.compile(
    r"^(?:[0-9a-f]{8}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.I,
)


def _sanitize(text: str, api_key: str = "") -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = re.sub(r"hydro_[0-9A-Za-z_\-]+", "[REDACTED_HYDRO_KEY]", cleaned)
    cleaned = re.sub(r"enz_live_[0-9A-Za-z_\-]+", "[REDACTED_ENZONIC_KEY]", cleaned)
    return cleaned


def _key_kind_label(api_key: str) -> str:
    if api_key.startswith("hydro_"):
        return "hydro_*"
    if api_key.startswith("enz_live_"):
        return "enz_live_*"
    return "unknown_prefix"


def _api_request(
    method: str,
    path: str,
    api_key: str,
    json_body: dict | None = None,
    raw_bytes: bytes | None = None,
    content_type: str = "application/json",
    timeout: float = 30.0,
) -> tuple[int, dict]:
    base = (os.getenv("ENZONIC_API_BASE") or ENZONIC_CLIENT_API_BASE).strip().rstrip("/")
    url = f"{base}{path}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "NebulaManager-Deploy/1.0",
    }
    data = None
    if json_body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(json_body).encode("utf-8")
    elif raw_bytes is not None:
        headers["Content-Type"] = content_type
        data = raw_bytes

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload_text = resp.read().decode("utf-8")
            parsed = json.loads(payload_text) if payload_text.strip() else {}
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Enzonic API HTTP {exc.code} on {method} {path}: {_sanitize(exc.reason, api_key)}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Enzonic API error on {method} {path}: {_sanitize(str(exc), api_key)}") from exc


def resolve_and_verify_server(api_key: str, configured_server_id: str = "") -> tuple[str, str, str]:
    """Verify server via GET /api/client (if ID omitted), GET /servers/{server}, and GET /servers/{server}/resources."""
    target_id = configured_server_id.strip()
    if not target_id:
        _, listing = _api_request("GET", "", api_key)
        items = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("Enzonic GET /api/client response missing 'data' list.")
        matches = []
        for item in items:
            attrs = (item or {}).get("attributes") or {}
            if "nebula" in str(attrs.get("name") or "").casefold():
                matches.append(attrs)
        if len(matches) != 1:
            raise RuntimeError(f"Expected 1 Nebula Manager server from GET /api/client, found {len(matches)}.")
        target_id = str(matches[0].get("identifier") or "").strip()

    if not SERVER_ID_RE.fullmatch(target_id):
        raise RuntimeError(f"Invalid Enzonic customer server ID format: {target_id!r}.")

    _, info = _api_request("GET", f"/servers/{target_id}", api_key)
    attrs = info.get("attributes") if isinstance(info, dict) else None
    if not isinstance(attrs, dict):
        raise RuntimeError("Refusing deploy: Enzonic GET /servers/{server} response missing 'attributes'.")

    srv_name = str(attrs.get("name") or "").strip()
    if not srv_name or "nebula" not in srv_name.casefold():
        raise RuntimeError(f"Refusing deploy: Enzonic server '{srv_name}' does not match Nebula Manager.")

    _, res = _api_request("GET", f"/servers/{target_id}/resources", api_key)
    res_attrs = res.get("attributes") if isinstance(res, dict) else None
    if not isinstance(res_attrs, dict) or "current_state" not in res_attrs:
        raise RuntimeError("Enzonic GET /servers/{server}/resources response missing 'attributes.current_state'.")

    state = str(res_attrs.get("current_state") or "").strip().lower()
    return target_id, srv_name, state


def list_directory(api_key: str, server_id: str, directory: str = "/") -> dict[str, dict]:
    """List files and folders via GET /servers/{server}/files/list?directory=..."""
    dir_query = urllib.parse.urlencode({"directory": directory})
    _, listing = _api_request("GET", f"/servers/{server_id}/files/list?{dir_query}", api_key)
    items = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("Enzonic GET /files/list response missing 'data' list.")
    result: dict[str, dict] = {}
    for item in items:
        attrs = (item or {}).get("attributes") or {}
        name = str(attrs.get("name") or "")
        if name:
            result[name] = attrs
    return result


def create_directory(api_key: str, server_id: str, root: str, name: str) -> str:
    """Create a folder via POST /servers/{server}/files/create-folder."""
    status, _ = _api_request(
        "POST",
        f"/servers/{server_id}/files/create-folder",
        api_key,
        json_body={"root": root, "name": name},
    )
    if status not in (200, 201, 204):
        raise RuntimeError(f"Unexpected HTTP {status} creating directory {root}/{name}")
    return f"{root.rstrip('/')}/{name}" if root != "/" else f"/{name}"


def write_raw_file(api_key: str, server_id: str, remote_path: str, raw_bytes: bytes) -> None:
    """Write raw file bytes via POST /servers/{server}/files/write?file=..."""
    query = urllib.parse.urlencode({"file": remote_path})
    status, _ = _api_request(
        "POST",
        f"/servers/{server_id}/files/write?{query}",
        api_key,
        raw_bytes=raw_bytes,
        content_type="text/plain",
    )
    if status not in (200, 204):
        raise RuntimeError(f"Unexpected HTTP {status} writing {remote_path}")


def upload_release_files(api_key: str, server_id: str, directory: str = "/") -> dict[str, int]:
    """Upload ONLY Nebula_manager.py and requirements.txt via POST .../files/write and verify sizes via .../files/list."""
    expected_sizes: dict[str, int] = {}
    for fname in FILES_TO_DEPLOY:
        p = pathlib.Path(fname)
        if not p.is_file():
            raise RuntimeError(f"Missing deployment file: {fname}")
        content = p.read_bytes()
        expected_sizes[fname] = len(content)
        remote_path = f"{directory.rstrip('/')}/{fname}" if directory != "/" else f"/{fname}"
        write_raw_file(api_key, server_id, remote_path, content)

    entries = list_directory(api_key, server_id, directory=directory)
    for fname, local_size in expected_sizes.items():
        attrs = entries.get(fname)
        if not attrs or not attrs.get("is_file"):
            raise RuntimeError(f"Uploaded file {fname} missing from remote files/list.")
        remote_size = int(attrs.get("size") or 0)
        if remote_size != local_size:
            raise RuntimeError(f"Size mismatch for {fname}: local={local_size} remote={remote_size}")
    return expected_sizes


def restart_and_wait(api_key: str, server_id: str, max_polls: int = 12, poll_interval: float = 5.0) -> str:
    """Send restart signal via POST .../power and poll GET .../resources until current_state == running."""
    status, _ = _api_request("POST", f"/servers/{server_id}/power", api_key, json_body={"signal": "restart"})
    if status not in (200, 202, 204):
        raise RuntimeError(f"Unexpected HTTP {status} from POST /servers/{{server}}/power")

    for attempt in range(1, max_polls + 1):
        if poll_interval > 0:
            time.sleep(poll_interval)
        _, res = _api_request("GET", f"/servers/{server_id}/resources", api_key)
        res_attrs = res.get("attributes") if isinstance(res, dict) else None
        state = str((res_attrs or {}).get("current_state") or "").strip().lower()
        print(f"Poll {attempt}/{max_polls}: attributes.current_state={state}")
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

    if args[0] == "verify":
        key_label = _key_kind_label(api_key)
        id_valid = bool(SERVER_ID_RE.fullmatch(server_id)) if server_id else False
        print(f"Enzonic Customer API check: key_prefix={key_label}, configured_server_id_valid={id_valid}")
        resolved_id, name, state = resolve_and_verify_server(api_key, server_id)
        print(f"Verified Enzonic customer server {resolved_id} (name={name!r}, current_state={state!r})")
        return 0

    resolved_id, name, state = resolve_and_verify_server(api_key, server_id)
    if args[0] == "upload":
        verified = upload_release_files(api_key, resolved_id, directory="/")
        print(f"Uploaded & verified via Enzonic Customer API: {verified}")
        return 0

    final_state = restart_and_wait(api_key, resolved_id)
    print(f"Enzonic bot process verified running (current_state={final_state!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
