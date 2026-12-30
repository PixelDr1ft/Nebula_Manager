"""Centralized Nebula Manager Dark-Mode Purple Design Tokens."""

from __future__ import annotations

import discord


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = str(hex_color).strip().lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


NEBULA_THEME = {
    "bg_obsidian": "#0B0812",
    "bg_midnight": "#130E20",
    "surface_card": "#1B142C",
    "surface_elevated": "#241B3B",
    "border_violet": "rgba(139, 92, 246, 0.34)",
    "border_violet_hover": "rgba(168, 85, 247, 0.65)",
    "glow_violet": "rgba(139, 92, 246, 0.25)",
    "accent_primary": "#8B5CF6",
    "accent_vibrant": "#A855F7",
    "accent_lavender": "#C084FC",
    "accent_indigo": "#6366F1",
    "accent_magenta": "#EC4899",
    "text_primary": "#F8FAFC",
    "text_secondary": "#94A3B8",
    "success": "#2ECC71",
    "warning": "#F39C12",
    "danger": "#E74C3C",
    "muted": "#64748B",
}

THEME_PANEL_DEFAULT_HEX = NEBULA_THEME["accent_primary"].lstrip("#")


def _theme_rgb(key: str = "accent_primary") -> tuple[int, int, int]:
    return _hex_to_rgb(NEBULA_THEME.get(key, NEBULA_THEME["accent_primary"]))


def _theme_colour(key: str = "accent_primary") -> discord.Colour:
    r, g, b = _theme_rgb(key)
    return discord.Colour.from_rgb(r, g, b)
