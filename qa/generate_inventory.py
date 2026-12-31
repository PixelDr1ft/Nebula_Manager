"""Generate Nebula Manager Phase 4 QA Baseline Inventory from Nebula_manager.py via AST."""

from __future__ import annotations

import ast
import json
import pathlib
import re

BOT_DIR = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = BOT_DIR / "Nebula_manager.py"
QA_DIR = BOT_DIR / "qa"
QA_DIR.mkdir(exist_ok=True)


def _iter_source_files() -> list[pathlib.Path]:
    files = [
        BOT_DIR / "Nebula_manager.py",
        BOT_DIR / "bot.py",
        BOT_DIR / "database.py",
        BOT_DIR / "theme.py",
    ]
    files.extend(sorted((BOT_DIR / "cogs").glob("*.py")))
    return [p for p in files if p.is_file()]


def extract_inventory() -> dict:
    source_files = _iter_source_files()
    default_perms: dict[str, str] = {}
    categories: dict[str, str] = {}

    parsed_files: list[tuple[pathlib.Path, str, ast.Module]] = []
    for path in source_files:
        text = path.read_text(encoding="utf-8")
        parsed_files.append((path, text, ast.parse(text)))

    for _, _, tree in parsed_files:
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "command_default_permission":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Dict):
                        for k, v in zip(sub.keys, sub.values):
                            if isinstance(k, ast.Constant) and isinstance(v, ast.Constant):
                                default_perms[str(k.value).casefold()] = str(v.value)
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id == "category_order" and isinstance(node.value, ast.List):
                        for tup in node.value.elts:
                            if isinstance(tup, ast.Tuple) and len(tup.elts) == 2:
                                lbl, snode = tup.elts
                                if isinstance(lbl, ast.Constant) and isinstance(snode, ast.Set):
                                    for el in snode.elts:
                                        if isinstance(el, ast.Constant):
                                            categories[str(el.value).casefold()] = str(lbl.value)

    commands = []
    events = []
    seen_events = set()
    views_modals = []
    sql_tables = set()
    bg_tasks_set = set()

    for path, src_text, tree in parsed_files:
        rel_src = path.relative_to(BOT_DIR).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                for dec in node.decorator_list:
                    func_s = ast.unparse(dec.func) if isinstance(dec, ast.Call) else ast.unparse(dec)
                    if func_s == "bot.event" or (
                        func_s == "commands.Cog.listener"
                        and node.name in {"on_raw_reaction_add", "on_raw_reaction_remove", "on_guild_join"}
                    ):
                        if node.name not in seen_events:
                            seen_events.add(node.name)
                            events.append({"name": node.name, "lineno": node.lineno, "file": rel_src})
                    elif isinstance(dec, ast.Call) and (
                        func_s in {
                            "bot.command", "bot.hybrid_command", "bot.tree.command", "bot.group",
                            "commands.command", "commands.hybrid_command", "commands.group", "commands.hybrid_group",
                            "bot.hybrid_group",
                        }
                        or func_s.endswith(".command")
                    ):
                        if func_s == "bot.hybrid_group":
                            continue  # handled under legacy filter/commandalias hybrid_group baseline
                        if func_s == "commands.hybrid_group":
                            continue
                        kind = (
                            "prefix"
                            if func_s in {"bot.command", "bot.group", "commands.command", "commands.group"}
                            else ("hybrid" if func_s in {"bot.hybrid_command", "commands.hybrid_command"} else "slash")
                        )
                        kw = {k.arg: k.value for k in dec.keywords if k.arg}
                        cmd_name = str(kw["name"].value) if "name" in kw and isinstance(kw["name"], ast.Constant) else node.name
                        aliases = []
                        if "aliases" in kw and isinstance(kw["aliases"], (ast.List, ast.Tuple)):
                            aliases = [str(e.value) for e in kw["aliases"].elts if isinstance(e, ast.Constant)]
                        params = [
                            a.arg
                            for a in node.args.args + node.args.kwonlyargs
                            if a.arg not in {"ctx", "interaction", "self"}
                        ]
                        desc = ""
                        if "description" in kw and isinstance(kw["description"], ast.Constant):
                            desc = str(kw["description"].value)
                        elif "help" in kw and isinstance(kw["help"], ast.Constant):
                            desc = str(kw["help"].value).splitlines()[0]
                        root = cmd_name.casefold()
                        commands.append(
                            {
                                "name": cmd_name,
                                "callback": node.name,
                                "type": kind,
                                "aliases": aliases,
                                "params": params,
                                "category": categories.get(root, "Uncategorized"),
                                "default_permission": default_perms.get(root, "use_application_commands"),
                                "description": desc[:200],
                                "lineno": node.lineno,
                            }
                        )

            elif isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b) for b in node.bases]
                if any("View" in b or "Modal" in b for b in bases):
                    ui_items = []
                    for sub in node.body:
                        if isinstance(sub, (ast.AsyncFunctionDef, ast.FunctionDef)):
                            for dec in sub.decorator_list:
                                ds = ast.unparse(dec)
                                if "discord.ui." in ds:
                                    ui_items.append({"method": sub.name, "decorator": ds.split("(")[0]})
                    views_modals.append(
                        {
                            "class_name": node.name,
                            "bases": bases,
                            "lineno": node.lineno,
                            "components": ui_items,
                        }
                    )

        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", src_text, re.I):
            sql_tables.add(m.group(1))
        for m in re.finditer(r"asyncio\.create_task\(([^)]+)\)", src_text):
            bg_tasks_set.add(m.group(1).strip())

    bg_tasks = sorted(bg_tasks_set)

    inventory = {
        "source_file": "Nebula_manager.py",
        "counts": {
            "total_commands": len(commands),
            "prefix": sum(1 for c in commands if c["type"] == "prefix"),
            "hybrid": sum(1 for c in commands if c["type"] == "hybrid"),
            "slash": sum(1 for c in commands if c["type"] == "slash"),
            "events": len(events),
            "ui_views_and_modals": len(views_modals),
            "background_tasks": len(bg_tasks),
            "sqlite_tables": len(sql_tables),
        },
        "commands": sorted(commands, key=lambda x: (x["type"], x["name"])),
        "events": events,
        "ui_views_and_modals": views_modals,
        "background_tasks": bg_tasks,
        "sqlite_tables": sorted(sql_tables),
    }
    return inventory


if __name__ == "__main__":
    inv = extract_inventory()
    (QA_DIR / "baseline_inventory.json").write_text(json.dumps(inv, indent=2), encoding="utf-8")
    md_lines = [
        "# Nebula Manager — Phase 4 QA Baseline Audit",
        "",
        f"- **Source:** `{inv['source_file']}`",
        f"- **Total Commands:** {inv['counts']['total_commands']} ({inv['counts']['prefix']} prefix, {inv['counts']['hybrid']} hybrid, {inv['counts']['slash']} slash)",
        f"- **Event Handlers:** {inv['counts']['events']}",
        f"- **UI Views & Modals:** {inv['counts']['ui_views_and_modals']}",
        f"- **Background Tasks:** {inv['counts']['background_tasks']}",
        f"- **SQLite Tables:** {inv['counts']['sqlite_tables']}",
        "",
        "## Events",
        *[f"- `{e['name']}` (line {e['lineno']})" for e in inv["events"]],
        "",
        "## Background Tasks",
        *[f"- `{t}`" for t in inv["background_tasks"]],
        "",
        "## UI Views & Modals",
        *[f"- `{v['class_name']}` ({', '.join(v['bases'])}, line {v['lineno']})" for v in inv["ui_views_and_modals"]],
        "",
        "## SQLite Tables",
        ", ".join(f"`{t}`" for t in inv["sqlite_tables"]),
        "",
        f"## Command Inventory ({inv['counts']['total_commands']})",
        "| Name | Type | Aliases | Params | Permission | Category |",
        "|---|---|---|---|---|---|",
        *[
            f"| `{c['name']}` | {c['type']} | {', '.join(c['aliases']) or '-'} | {', '.join(c['params']) or '-'} | `{c['default_permission']}` | {c['category']} |"
            for c in inv["commands"]
        ],
    ]
    (QA_DIR / "QA_BASELINE_AUDIT.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print("INVENTORY_COUNTS:", json.dumps(inv["counts"]))
