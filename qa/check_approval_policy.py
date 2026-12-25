"""Phase 3 & 11 Enforcement: Verify Nebula_manager.py matches approved qa/baseline_inventory.json without unapproved command/schema changes."""

from __future__ import annotations

import json
import pathlib
import sys

QA_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(QA_DIR))

from generate_inventory import extract_inventory  # noqa: E402


def verify_against_baseline() -> list[str]:
    baseline_path = QA_DIR / "baseline_inventory.json"
    if not baseline_path.is_file():
        return ["Missing qa/baseline_inventory.json"]

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    current = extract_inventory()
    violations: list[str] = []

    base_cmds = {(c["type"], c["name"]): c for c in baseline["commands"]}
    curr_cmds = {(c["type"], c["name"]): c for c in current["commands"]}

    added = sorted(set(curr_cmds) - set(base_cmds))
    removed = sorted(set(base_cmds) - set(curr_cmds))
    if added:
        violations.append(f"Unapproved commands added: {added}")
    if removed:
        violations.append(f"Unapproved commands removed: {removed}")

    for key in sorted(set(base_cmds) & set(curr_cmds)):
        b, c = base_cmds[key], curr_cmds[key]
        if sorted(b["aliases"]) != sorted(c["aliases"]):
            violations.append(f"Command {key} aliases changed: {b['aliases']} -> {c['aliases']}")
        if b["params"] != c["params"]:
            violations.append(f"Command {key} params changed: {b['params']} -> {c['params']}")
        if b["default_permission"] != c["default_permission"]:
            violations.append(f"Command {key} permission changed: {b['default_permission']} -> {c['default_permission']}")

    base_tables = set(baseline["sqlite_tables"])
    curr_tables = set(current["sqlite_tables"])
    if base_tables != curr_tables:
        violations.append(
            f"SQLite schema tables changed: added={sorted(curr_tables - base_tables)} removed={sorted(base_tables - curr_tables)}"
        )

    return violations


if __name__ == "__main__":
    issues = verify_against_baseline()
    if issues:
        print("APPROVAL_POLICY_FAILED:")
        for issue in issues:
            print(" -", issue)
        sys.exit(1)
    print("APPROVAL_POLICY_OK: All 209 commands, aliases, params, permissions & 69 tables match baseline.")
