"""The one list of subtitle fonts (SP4 spec 5.2), read from backend/fonts/fonts.json.

Stdlib only: imported at startup through crop_utils, so it must stay light (E.21).
"""
import json
import os
from functools import lru_cache

FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


@lru_cache(maxsize=1)
def _registry() -> dict:
    with open(os.path.join(FONTS_DIR, "fonts.json"), encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def _by_name() -> dict:
    table = {}
    for family in _registry()["families"]:
        table[family["family"].casefold()] = family
        for alias in family.get("aliases", []):
            table[alias.casefold()] = family
    return table


def default_family() -> str:
    return _registry()["default"]


def _entry(name: object) -> dict:
    key = name.strip().casefold() if isinstance(name, str) else ""
    return _by_name().get(key) or _by_name()[default_family().casefold()]


def resolve_font_family(name: object) -> str:
    """Registry family for a stored name: aliases (Arial, Impact, Courier New) and unknown names included."""
    return _entry(name)["family"]


def has_bold(name: object) -> bool:
    return _entry(name).get("bold") is not None


def ass_fontsdir_value() -> str:
    """FONTS_DIR escaped for `fontsdir='<value>'` in FFmpeg's ass filter."""
    # Single quotes protect spaces/commas/brackets from filtergraph parsing, while
    # the nested option parser still splits on ':' and unescapes '\\' and '\''.
    return FONTS_DIR.replace("\\", "/").replace(":", "\\:").replace("'", "'\\\\\\''")
