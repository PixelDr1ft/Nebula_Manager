"""Nebula Manager entrypoint wrapper launching bot.py while preserving compatibility exports."""

from __future__ import annotations

import importlib
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import database
from theme import NEBULA_THEME, THEME_PANEL_DEFAULT_HEX, _hex_to_rgb, _theme_colour, _theme_rgb

# Refresh SQLite resolution & schema whenever loaded against an isolated DB or BOT_DB_PATH.
database.ensure_database_ready()
DB_PATH = database.DB_PATH
db = database.db

import bot as _bot_mod
from bot import *  # noqa: F401,F403
from bot import bot  # explicit import for AST clarity alongside wildcard re-exports

# Keep database references in bot.py & compat globals synced after re-imports.
database.ensure_database_ready()
DB_PATH = database.DB_PATH
db = database.db
_bot_mod.db = db
_bot_mod.DB_PATH = DB_PATH


def _export_cog_modules() -> None:
    """Expose database helpers, Cog helpers, views, workers, and command callbacks cleanly on Nebula_manager."""
    for attr, val in vars(database).items():
        if not attr.startswith("__"):
            globals().setdefault(attr, val)

    for mod_name in _bot_mod.bot.COG_EXTENSIONS:
        mod = importlib.import_module(mod_name)
        for attr, val in vars(mod).items():
            if not attr.startswith("__"):
                globals().setdefault(attr, val)

    for cmd in list(_bot_mod.bot.walk_commands()):
        globals().setdefault(cmd.callback.__name__, cmd)
        globals().setdefault(cmd.name, cmd)

    mod_cog = _bot_mod.bot.get_cog("ModerationCog")
    if mod_cog is not None:
        globals()["on_raw_reaction_add"] = mod_cog.on_raw_reaction_add
        globals()["on_raw_reaction_remove"] = mod_cog.on_raw_reaction_remove

    _bot_mod.register_compat_namespace(globals(), dict(globals()))


if __name__ != "__main__":
    _bot_mod.ensure_cogs_loaded_sync()
    _export_cog_modules()


def main() -> None:
    _bot_mod.run_bot()


if __name__ == "__main__":
    main()
