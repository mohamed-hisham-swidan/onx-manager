"""Lenient JSONC / JSON5-subset parser for Minecraft mod config files.

Minecraft mods (Gson lenient mode, Jankson, NightConfig) routinely emit
UTF-8 BOMs, ``//`` line comments, ``/* ... */`` block comments, and trailing
commas inside ``.json`` config files. Strict ``json.loads()`` rejects these.

This helper strips BOMs, comments (while strictly preserving string literals
and escape sequences), and trailing commas before delegating to ``json.loads``.
Genuinely malformed JSON (e.g. ``{"key": }`` or unterminated block comments)
still raises ``ValueError`` / ``json.JSONDecodeError``.
"""

from __future__ import annotations

import json
from typing import Any


def _strip_jsonc_comments(text: str) -> str:
    """Remove ``//`` and ``/* ... */`` comments outside double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] not in ("\n", "\r"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                closed = False
                while i + 1 < n:
                    if text[i] == "*" and text[i + 1] == "/":
                        i += 2
                        closed = True
                        break
                    if text[i] in ("\n", "\r"):
                        out.append(text[i])
                    i += 1
                if not closed:
                    raise ValueError("Unterminated block comment in JSONC")
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before ``}`` or ``]`` outside double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ",":
            j = i + 1
            while j < n and text[j] in (" ", "\t", "\n", "\r"):
                j += 1
            if j < n and text[j] in ("}", "]"):
                i += 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def loads_jsonc(text: str) -> Any:
    """Parse JSON or JSONC (BOM, ``//`` / ``/* */`` comments, trailing commas)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        cleaned = _strip_trailing_commas(_strip_jsonc_comments(text))
        return json.loads(cleaned)


__all__ = ["loads_jsonc"]
