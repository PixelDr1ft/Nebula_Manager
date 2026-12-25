"""Official Enzonic v1 API helper for Nebula Manager deployment.

Official documentation: https://reseller.enzonic.com/docs
OpenAPI specification: https://reseller.enzonic.com/api/v1/openapi.json
Default Base URL: https://reseller.enzonic.com/api/v1 (override via ENZONIC_API_BASE for custom store host)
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
import uuid

ENZONIC_API_BASE = "https://reseller.enzonic.com/api/v1"
FILES_TO_DEPLOY = ("Nebula_manager.py", "requirements.txt")
MAX_TEXT_CONTENT_BYTES = 4_194_304  # 4 MiB limit on PUT /servers/{server_id}/files/contents
SERVER_ID_RE = re.compile(r"^srv_[0-9a-z]{16}$")


def _sanitize(text: str, api_key: str = "") -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = re.sub(r"enz_live_[0-9A-Za-z_\-]+", "[REDACTED_ENZONIC_KEY]", cleaned)
    cleaned = re.sub(r"hydro_[0-9A-Za-z_\-]+", "[REDACTED_HYDRO_KEY]", cleaned)
    return cleaned


def _api_request(
    method: str,
    path: str,
    api_key: str,
    json_body: dict | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    base = (os.getenv("ENZONIC_API_BASE") or ENZONIC_API_BASE).strip().rstrip("/")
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
    """Verify server via GET /servers (if ID omitted), GET /servers/{server_id}, and GET /servers/{server_id}/resources."""
    target_id = configured_server_id.strip()
    if not target_id:
        _, listing = _api_request("GET", "/servers", api_key)
        items = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("Enzonic GET /servers response missing 'data' list.")
        matches = [
            item for item in items
            if isinstance(item, dict) and "nebula" in str(item.get("name") or "").casefold()
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Expected 1 Nebula Manager server from GET /servers, found {len(matches)}.")
        target_id = str(matches[0].get("id") or "").strip()

    if not SERVER_ID_RE.fullmatch(target_id):
        raise RuntimeError(f"Invalid Enzonic v1 server ID format (expected srv_<16 lowercase alnum>): {target_id!r}.")

    _, info = _api_request("GET", f"/servers/{target_id}", api_key)
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Refusing deploy: Enzonic GET /servers/{server_id} response missing 'data'.")

    srv_name = str(data.get("name") or "").strip()
    if not srv_name or "nebula" not in srv_name.casefold():
        raise RuntimeError(f"Refusing deploy: Enzonic server '{srv_name}' does not match Nebula Manager.")

    _, res = _api_request("GET", f"/servers/{target_id}/resources", api_key)
    res_data = res.get("data") if isinstance(res, dict) else None
    if not isinstance(res_data, dict) or "state" not in res_data:
        raise RuntimeError("Enzonic GET /servers/{server_id}/resources response missing 'data.state'.")

    state = str(res_data.get("state") or "").strip().lower()
    return target_id, srv_name, state


def list_directory(api_key: str, server_id: str, directory: str = "/") -> dict[str, dict]:
    """List files in a directory via GET /servers/{server_id}/files?directory=..."""
    query = urllib.parse.urlencode({"directory": directory})
    _, listing = _api_request("GET", f"/servers/{server_id}/files?{query}", api_key)
    data = listing.get("data") if isinstance(listing, dict) else None
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError("Enzonic GET /servers/{server_id}/files response missing 'data.entries'.")
    return {
        str(entry.get("name") or ""): entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("name")
    }


def create_directory(api_key: str, server_id: str, root: str, name: str) -> str:
    """Create a folder via POST /servers/{server_id}/files/directories."""
    status, resp = _api_request(
        "POST",
        f"/servers/{server_id}/files/directories",
        api_key,
        json_body={"root": root, "name": name},
    )
    if status not in (200, 201, 204):
        raise RuntimeError(f"Unexpected HTTP {status} creating directory {root}/{name}")
    data = resp.get("data") if isinstance(resp, dict) else None
    if isinstance(data, dict) and data.get("path"):
        return str(data["path"])
    return f"{root.rstrip('/')}/{name}" if root != "/" else f"/{name}"


def upload_binary_via_url(api_key: str, server_id: str, directory: str, filename: str, raw_bytes: bytes) -> None:
    """Upload a file using POST /servers/{server_id}/files/upload-url (multipart form field 'files')."""
    _, resp = _api_request(
        "POST",
        f"/servers/{server_id}/files/upload-url",
        api_key,
        json_body={"directory": directory},
    )
    data = resp.get("data") if isinstance(resp, dict) else None
    url = str((data or {}).get("url") or "").strip()
    method = str((data or {}).get("method") or "POST").strip().upper()
    if not url:
        raise RuntimeError(f"Enzonic POST /files/upload-url response missing 'data.url' for {filename}")

    boundary = f"----NebulaBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "NebulaManager-Deploy/1.0",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=60.0) as up_resp:
        if up_resp.status not in (200, 201, 204):
            raise RuntimeError(f"Unexpected HTTP {up_resp.status} uploading {filename} via upload-url")


def write_text_file(api_key: str, server_id: str, remote_path: str, text_content: str) -> None:
    """Write a UTF-8 text file (<= 4 MiB) via PUT /servers/{server_id}/files/contents."""
    encoded_len = len(text_content.encode("utf-8"))
    if encoded_len > MAX_TEXT_CONTENT_BYTES:
        raise RuntimeError(
            f"Text file {remote_path} exceeds 4 MiB PUT /files/contents limit ({encoded_len} bytes); use upload-url."
        )
    status, resp = _api_request(
        "PUT",
        f"/servers/{server_id}/files/contents",
        api_key,
        json_body={"file": remote_path, "content": text_content},
    )
    if status not in (200, 204):
        raise RuntimeError(f"Unexpected HTTP {status} writing {remote_path}")
    data = resp.get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict) or str(data.get("file") or "") != remote_path:
        raise RuntimeError(f"Enzonic PUT /files/contents response missing matching data.file for {remote_path}")


def upload_release_files(api_key: str, server_id: str, directory: str = "/") -> dict[str, int]:
    """Upload ONLY Nebula_manager.py and requirements.txt and verify sizes via GET /servers/{server_id}/files."""
    expected_sizes: dict[str, int] = {}
    for fname in FILES_TO_DEPLOY:
        p = pathlib.Path(fname)
        if not p.is_file():
            raise RuntimeError(f"Missing deployment file: {fname}")
        raw = p.read_bytes()
        expected_sizes[fname] = len(raw)
        remote_path = f"{directory.rstrip('/')}/{fname}" if directory != "/" else f"/{fname}"
        if len(raw) <= MAX_TEXT_CONTENT_BYTES:
            write_text_file(api_key, server_id, remote_path, raw.decode("utf-8"))
        else:
            upload_binary_via_url(api_key, server_id, directory, fname, raw)

    entries = list_directory(api_key, server_id, directory=directory)
    for fname, local_size in expected_sizes.items():
        entry = entries.get(fname)
        if not entry or entry.get("directory") is True:
            raise RuntimeError(f"Uploaded file {fname} missing from remote GET /files listing.")
        remote_size = int(entry.get("size") or 0)
        if remote_size != local_size:
            raise RuntimeError(f"Size mismatch for {fname}: local={local_size} remote={remote_size}")
    return expected_sizes


def restart_and_wait(api_key: str, server_id: str, max_polls: int = 12, poll_interval: float = 5.0) -> str:
    """Send restart signal via POST /servers/{server_id}/power and poll GET .../resources until data.state == running."""
    status, resp = _api_request("POST", f"/servers/{server_id}/power", api_key, json_body={"signal": "restart"})
    if status not in (200, 202, 204):
        raise RuntimeError(f"Unexpected HTTP {status} from POST /servers/{{server_id}}/power")
    data = resp.get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict) or data.get("accepted") is not True:
        raise RuntimeError("Enzonic POST /power did not return data.accepted = true.")

    for attempt in range(1, max_polls + 1):
        if poll_interval > 0:
            time.sleep(poll_interval)
        _, res = _api_request("GET", f"/servers/{server_id}/resources", api_key)
        res_data = res.get("data") if isinstance(res, dict) else None
        state = str((res_data or {}).get("state") or "").strip().lower()
        print(f"Poll {attempt}/{max_polls}: data.state={state}")
        if state == "running":
            return state

    raise RuntimeError(f"Bot process did not reach 'running' state within {max_polls} polls.")


def _key_kind_label(api_key: str) -> str:
    if api_key.startswith("enz_live_"):
        return "enz_live_*"
    if api_key.startswith("hydro_"):
        return "hydro_*"
    return "unknown_prefix"


def diagnose_verify(api_key: str, configured_server_id: str = "") -> tuple[str, str, str]:
    """Read-only v1 diagnostic: checks /me, /servers, and compares against configured ENZONIC_SERVER_ID without revealing secrets."""
    key_label = _key_kind_label(api_key)
    id_valid_v1 = bool(SERVER_ID_RE.fullmatch(configured_server_id.strip())) if configured_server_id.strip() else False
    print(f"Enzonic diagnostic: key_prefix={key_label}, configured_server_id_valid_v1_format={id_valid_v1}")

    try:
        _, me = _api_request("GET", "/me", api_key)
        me_key = ((me or {}).get("data") or {}).get("key") or {}
        print(f"Enzonic v1 /me ok: kind={me_key.get('kind')!r}, scopes={me_key.get('scopes')!r}")
    except RuntimeError as exc:
        print(f"Enzonic v1 /me failed: {exc}")

    try:
        _, listing = _api_request("GET", "/servers", api_key)
        items = listing.get("data") if isinstance(listing, dict) else None
        if isinstance(items, list):
            matches = [
                item for item in items
                if isinstance(item, dict) and "nebula" in str(item.get("name") or "").casefold()
            ]
            if len(matches) == 1:
                discovered_id = str(matches[0].get("id") or "").strip()
                exact_match = bool(configured_server_id.strip()) and (discovered_id == configured_server_id.strip())
                print(
                    f"Enzonic v1 /servers discovered Nebula server id={discovered_id!r}, "
                    f"matches_configured_secret={exact_match}"
                )
            else:
                print(f"Enzonic v1 /servers returned {len(items)} servers, {len(matches)} matching 'nebula'.")
    except RuntimeError as exc:
        print(f"Enzonic v1 /servers failed: {exc}")
        if key_label == "hydro_*":
            print("Hint: ENZONIC_API_KEY uses the Customer Panel 'hydro_*' format (https://panel.enzonic.com/api/client), not 'enz_live_*'.")

    return resolve_and_verify_server(api_key, configured_server_id)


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
        resolved_id, name, state = diagnose_verify(api_key, server_id)
        print(f"Verified Enzonic v1 server {resolved_id} (name={name!r}, state={state!r})")
        return 0

    resolved_id, name, state = resolve_and_verify_server(api_key, server_id)
    if args[0] == "upload":
        verified = upload_release_files(api_key, resolved_id, directory="/")
        print(f"Uploaded & verified via Enzonic v1 API: {verified}")
        return 0

    final_state = restart_and_wait(api_key, resolved_id)
    print(f"Enzonic bot process verified running (state={final_state!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
