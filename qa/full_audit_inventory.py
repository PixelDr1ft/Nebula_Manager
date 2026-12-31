"""Generate a complete deep QA inventory of Nebula Manager (commands, UI, events, workers, DB, APIs)."""

from __future__ import annotations

import ast
import json
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "Nebula_manager.py"
BASELINE_JSON = REPO_ROOT / "qa" / "baseline_inventory.json"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def build_full_inventory() -> dict:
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

    workers = []
    cooldowns = {}
    owner_checks = []
    for tree in trees:
      for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            if node.name.endswith("_worker"):
                workers.append({"name": node.name, "lineno": node.lineno})
            for dec in node.decorator_list:
                dec_s = ast.unparse(dec)
                if "cooldown" in dec_s:
                    cooldowns[node.name] = dec_s
                if "is_owner" in dec_s:
                    owner_checks.append({"callback": node.name, "decorator": dec_s, "lineno": node.lineno})

    external_apis = sorted(
        set(re.findall(r"https://[A-Za-z0-9.\-_]+", src))
    )

    inventory = {
        "source_file": "Nebula_manager.py",
        "counts": {
            **baseline["counts"],
            "background_workers": len(workers),
            "cooldown_decorated_commands": len(cooldowns),
            "external_api_hosts": len(external_apis),
        },
        "commands": baseline["commands"],
        "ui_views_and_modals": baseline["ui_views_and_modals"],
        "events": baseline["events"],
        "background_tasks": baseline["background_tasks"],
        "background_workers": workers,
        "cooldowns": cooldowns,
        "owner_checks": owner_checks,
        "sqlite_tables": baseline["sqlite_tables"],
        "external_api_hosts": external_apis,
    }
    (REPORT_DIR / "full_audit_inventory.json").write_text(
        json.dumps(inventory, indent=2), encoding="utf-8"
    )
    return inventory


if __name__ == "__main__":
    inv = build_full_inventory()
    print("FULL_INVENTORY_OK:", json.dumps(inv["counts"]))
