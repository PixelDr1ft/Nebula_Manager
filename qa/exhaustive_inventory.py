"""Generate an exhaustive, source-derived master inventory with unique IDs for Nebula Manager."""

from __future__ import annotations

import ast
import json
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
BASELINE_JSON = REPO_ROOT / "qa" / "baseline_inventory.json"
FULL_JSON = REPO_ROOT / "qa_reports" / "full_audit_inventory.json"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def build_master_inventory() -> dict:
    source_files = [
        REPO_ROOT / "Nebula_manager.py",
        REPO_ROOT / "bot.py",
        REPO_ROOT / "database.py",
        REPO_ROOT / "theme.py",
        *sorted((REPO_ROOT / "cogs").glob("*.py")),
    ]
    source_files = [p for p in source_files if p.is_file()]
    src = "\n".join(p.read_text(encoding="utf-8") for p in source_files)
    trees = [ast.parse(p.read_text(encoding="utf-8")) for p in source_files]
    baseline = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))

    commands = []
    aliases_total = 0
    subcommands_total = 0
    for idx, cmd in enumerate(baseline["commands"], 1):
        aliases = cmd.get("aliases") or []
        aliases_total += len(aliases)
        if cmd["name"] in {"add", "remove", "clear", "list"} or cmd.get("callback", "").startswith(("autoresponder_", "autoreact_", "ticket_")):
            subcommands_total += 1
        commands.append({"id": f"CMD-{idx:03d}", **cmd})

    ui_components = []
    ui_counter = 0
    buttons_count = 0
    selects_count = 0
    modals_count = 0
    timeout_handlers = 0

    for tree in trees:
      for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases]
            is_view = any("View" in b for b in bases)
            is_modal = any("Modal" in b for b in bases)
            is_select_cls = any("Select" in b for b in bases)
            if not (is_view or is_modal or is_select_cls):
                continue
            if is_select_cls:
                selects_count += 1
                ui_counter += 1
                ui_components.append(
                    {
                        "id": f"UI-{ui_counter:03d}",
                        "class_name": node.name,
                        "kind": "select",
                        "method": "callback",
                        "label": node.name,
                        "lineno": node.lineno,
                    }
                )
            if is_modal:
                modals_count += 1
                ui_counter += 1
                has_on_submit = any(
                    isinstance(m, (ast.AsyncFunctionDef, ast.FunctionDef)) and m.name == "on_submit"
                    for m in node.body
                )
                ui_components.append(
                    {
                        "id": f"UI-{ui_counter:03d}",
                        "class_name": node.name,
                        "kind": "modal",
                        "method": "on_submit" if has_on_submit else "init",
                        "label": node.name,
                        "lineno": node.lineno,
                    }
                )
            for m in node.body:
                if isinstance(m, (ast.AsyncFunctionDef, ast.FunctionDef)):
                    if m.name == "on_timeout":
                        timeout_handlers += 1
                        ui_counter += 1
                        ui_components.append(
                            {
                                "id": f"UI-{ui_counter:03d}",
                                "class_name": node.name,
                                "kind": "timeout_handler",
                                "method": "on_timeout",
                                "label": f"{node.name}.on_timeout",
                                "lineno": m.lineno,
                            }
                        )
                    for dec in m.decorator_list:
                        dec_s = ast.unparse(dec)
                        if "ui.button" in dec_s:
                            buttons_count += 1
                            ui_counter += 1
                            ui_components.append(
                                {
                                    "id": f"UI-{ui_counter:03d}",
                                    "class_name": node.name,
                                    "kind": "button",
                                    "method": m.name,
                                    "label": dec_s[:120],
                                    "lineno": m.lineno,
                                }
                            )
                        elif "ui.select" in dec_s or "select(" in dec_s:
                            selects_count += 1
                            ui_counter += 1
                            ui_components.append(
                                {
                                    "id": f"UI-{ui_counter:03d}",
                                    "class_name": node.name,
                                    "kind": "select",
                                    "method": m.name,
                                    "label": dec_s[:120],
                                    "lineno": m.lineno,
                                }
                            )
            # Also capture dynamic add_item(Button/Select) inside __init__/methods
            if is_view:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        call_s = ast.unparse(sub.func)
                        if call_s.endswith("ui.Select") or call_s.endswith("ui.UserSelect") or call_s.endswith("ui.RoleSelect") or call_s.endswith("ui.ChannelSelect"):
                            selects_count += 1
                            ui_counter += 1
                            ui_components.append(
                                {
                                    "id": f"UI-{ui_counter:03d}",
                                    "class_name": node.name,
                                    "kind": "select",
                                    "method": "dynamic_callback",
                                    "label": call_s,
                                    "lineno": sub.lineno,
                                }
                            )

    events = [{"id": f"EVT-{i:03d}", **ev} for i, ev in enumerate(baseline["events"], 1)]
    tasks = [{"id": f"TASK-{i:03d}", "name": t} for i, t in enumerate(baseline["background_tasks"], 1)]
    workers = [
        {"id": f"WRK-{i:03d}", "name": n.name, "lineno": n.lineno}
        for i, n in enumerate(
            (
                n
                for tree in trees
                for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name.endswith("_worker")
            ),
            1,
        )
    ]
    tables = [{"id": f"TBL-{i:03d}", "name": t} for i, t in enumerate(baseline["sqlite_tables"], 1)]
    external_apis = [
        {"id": f"API-{i:03d}", "host": h}
        for i, h in enumerate(sorted(set(re.findall(r"https://[A-Za-z0-9.\-_]+", src))), 1)
    ]

    master = {
        "source_file": "Nebula_manager.py",
        "counts": {
            "total_commands": len(commands),
            "prefix": sum(1 for c in commands if c["type"] == "prefix"),
            "hybrid": sum(1 for c in commands if c["type"] == "hybrid"),
            "slash": sum(1 for c in commands if c["type"] == "slash"),
            "aliases_total": aliases_total,
            "subcommands_detected": subcommands_total,
            "ui_views_and_modals": len(baseline["ui_views_and_modals"]),
            "ui_components_total": len(ui_components),
            "buttons": buttons_count,
            "selects": selects_count,
            "modals": modals_count,
            "timeout_handlers": timeout_handlers,
            "events": len(events),
            "background_tasks": len(tasks),
            "worker_coroutines": len(workers),
            "sqlite_tables": len(tables),
            "external_apis": len(external_apis),
        },
        "commands": commands,
        "ui_components": ui_components,
        "events": events,
        "background_tasks": tasks,
        "workers": workers,
        "sqlite_tables": tables,
        "external_apis": external_apis,
    }
    (REPORT_DIR / "master_inventory.json").write_text(json.dumps(master, indent=2), encoding="utf-8")
    return master


if __name__ == "__main__":
    inv = build_master_inventory()
    print("MASTER_INVENTORY_OK:", json.dumps(inv["counts"]))
