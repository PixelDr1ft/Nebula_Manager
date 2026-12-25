"""Verified Enzonic REST API helper for Nebula Manager deployment.

Uses only `servers:read` and `servers:power` scopes against:
- GET  https://reseller.enzonic.com/api/v1/servers/{server_id}
- GET  https://reseller.enzonic.com/api/v1/servers/{server_id}/resources
- POST https://reseller.enzonic.com/api/v1/servers/{server_id}/power
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

ENZONIC_API_BASE = "https://reseller.enzonic.com/api/v1"


def _sanitize(text: str, api_key: str = "") -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return cleaned


def _api_request(method: str, path: str, api_key: str, body: dict | None = None, timeout: float = 20.0) -> dict:
    url = f"{ENZONIC_API_BASE}{path}"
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


def verify_server_identity(api_key: str, server_id: str) -> tuple[str, str]:
    """Verify server exists, data.name identifies Nebula Manager, and read initial data.state."""
    info = _api_request("GET", f"/servers/{server_id}", api_key)
    data = info.get("data") if isinstance(info, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Refusing deploy: Enzonic GET /servers/{id} response missing 'data' object.")

    srv_name = str(data.get("name") or "").strip()
    if not srv_name:
        raise RuntimeError("Refusing deploy: Enzonic server 'data.name' is missing or empty.")
    if "nebula" not in srv_name.casefold():
        raise RuntimeError(f"Refusing deploy: Enzonic server '{srv_name}' does not match Nebula Manager.")

    resources = _api_request("GET", f"/servers/{server_id}/resources", api_key)
    res_data = resources.get("data") if isinstance(resources, dict) else None
    if not isinstance(res_data, dict) or "state" not in res_data:
        raise RuntimeError("Enzonic GET /servers/{id}/resources response missing 'data.state'.")

    state = str(res_data.get("state") or "").strip().lower()
    return srv_name, state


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
    if not args or args[0] not in {"verify", "restart"}:
        print("Usage: python qa/enzonic_deploy.py [verify|restart]")
        return 2

    api_key = (os.getenv("ENZONIC_API_KEY") or "").strip()
    server_id = (os.getenv("ENZONIC_SERVER_ID") or "").strip()
    if not api_key or not server_id:
        print("Missing ENZONIC_API_KEY or ENZONIC_SERVER_ID.")
        return 1

    if args[0] == "verify":
        name, state = verify_server_identity(api_key, server_id)
        print(f"Verified Enzonic server {server_id} (data.name={name!r}, data.state={state!r})")
        return 0

    final_state = restart_and_wait(api_key, server_id)
    print(f"Enzonic bot process verified running (data.state={final_state!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
