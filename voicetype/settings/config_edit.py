"""Comment-preserving TOML value editing for the config file."""

from __future__ import annotations

import re


def toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _split_comment(rest: str) -> str:
    in_quote = False
    escaped = False
    for index, char in enumerate(rest):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            in_quote = not in_quote
        elif char == "#" and not in_quote:
            return rest[index:]
    return ""


def _section_bounds(lines: list[str], header: str) -> tuple[int | None, int]:
    start: int | None = None
    in_section = False
    for index, line in enumerate(lines):
        match = re.match(r"^\[[^\]]+\]", line.strip())
        if not match:
            continue
        if in_section:
            return start, index
        in_section = match.group(0) == header
        if in_section:
            start = index
    return start, len(lines)


def _join_like(text: str, lines: list[str]) -> str:
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def replace_config_value(
    text: str, section: str, key: str, value: object
) -> str:
    """Set one key inside a TOML table, preserving comments and layout."""
    lines = text.splitlines()
    section_start, section_end = _section_bounds(lines, f"[{section}]")
    if section_start is None:
        if not text:
            return f"[{section}]\n{key} = {toml_value(value)}\n"
        sep = "" if text.endswith("\n") else "\n"
        return f"{text}{sep}\n[{section}]\n{key} = {toml_value(value)}\n"

    pattern = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(.*)$")
    for index in range(section_start + 1, section_end):
        match = pattern.match(lines[index])
        if not match:
            continue
        new_line = f"{match.group(1)}{toml_value(value)}"
        comment = _split_comment(match.group(2))
        if comment:
            new_line += " " + comment
        lines[index] = new_line
        return _join_like(text, lines)

    insert_at = section_end
    while insert_at > section_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, f"{key} = {toml_value(value)}")
    return _join_like(text, lines)


def set_primary_in_config(text: str, name: str) -> str:
    return replace_config_value(text, "engine", "primary", name)
