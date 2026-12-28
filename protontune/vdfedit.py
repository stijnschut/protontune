"""Locate entries in textual VDF files while preserving the original formatting."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

import vdf

_TOKEN = re.compile(
    r'\s+|//[^\n]*|(?P<open>\{)|(?P<close>\})|'
    r'(?P<quoted>"(?:\\.|[^"\\])*")|(?P<bare>[^\s{}"]+)',
    re.DOTALL,
)


@dataclass
class Node:
    key: str
    start: int
    end: int = 0
    value: Optional[str] = None
    value_start: int = 0
    value_end: int = 0
    open: int = -1
    close: int = -1
    children: list["Node"] = field(default_factory=list)

    def find(self, key: str) -> list["Node"]:
        return [child for child in self.children if child.key.lower() == key.lower()]


def parse(text: str) -> Node:
    tokens: list[tuple[str, str, int, int]] = []
    pos = 0
    if text.startswith("\ufeff"):
        pos = 1
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if not match:
            raise ValueError(f"Invalid VDF syntax at offset {pos}.")
        pos = match.end()
        for kind in ("open", "close", "quoted", "bare"):
            value = match.group(kind)
            if value is not None:
                if kind == "quoted":
                    value = vdf._unescape(value[1:-1])
                tokens.append((kind, value, match.start(), match.end()))
                break

    root = Node(key="", start=0, end=len(text), open=-1, close=len(text))
    stack = [root]
    i = 0
    while i < len(tokens):
        kind, value, start, end = tokens[i]
        if kind == "close":
            if len(stack) == 1:
                raise ValueError("Unexpected closing brace in VDF file.")
            node = stack.pop()
            node.close = start
            node.end = end
            i += 1
            continue
        if kind == "open" or i + 1 >= len(tokens):
            raise ValueError("Invalid or incomplete VDF entry.")
        next_kind, next_value, next_start, next_end = tokens[i + 1]
        node = Node(key=value, start=start)
        stack[-1].children.append(node)
        if next_kind == "open":
            node.open = next_start
            stack.append(node)
        elif next_kind in ("quoted", "bare"):
            node.value = next_value
            node.value_start = next_start
            node.value_end = next_end
            node.end = next_end
        else:
            raise ValueError("Invalid VDF value.")
        i += 2
    if len(stack) != 1:
        raise ValueError("Unclosed section in VDF file.")
    return root


def quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\t", "\\t")
    return f'"{escaped}"'


def _indent(text: str, node: Node, default: str) -> str:
    line_start = text.rfind("\n", 0, node.start) + 1
    prefix = text[line_start:node.start]
    if not prefix.strip():
        return prefix
    return default


def _insert(text: str, parent: Node, build, depth: int) -> str:
    """Insert a block before the closing brace of a section."""
    newline = "\r\n" if "\r\n" in text else "\n"
    parent_indent = _indent(text, parent, "\t" * max(0, depth - 1))
    child_indent = parent_indent + "\t"
    block = build(child_indent, newline)
    close = parent.close
    line_start = text.rfind("\n", 0, close) + 1
    if not text[line_start:close].strip():
        return text[:line_start] + block + newline + text[line_start:]
    return (
        text[:close] + newline + block + newline + parent_indent + text[close:]
    )


def _one(parent: Node, key: str) -> Optional[Node]:
    found = parent.find(key)
    if len(found) > 1:
        raise ValueError(f"Duplicate VDF section: {key}.")
    if not found:
        return None
    node = found[0]
    if node.open < 0:
        raise ValueError(f"VDF entry {key} is not a section.")
    return node


def edit_proton_mapping(text: str, app_id: str, proton_name: str) -> str:
    """Set one game's Proton mapping without changing unrelated text."""
    path = ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping")
    root = parse(text)
    parent = root
    for depth, key in enumerate(path):
        node = _one(parent, key)
        if node is None:
            if depth == 0:
                raise ValueError("Steam config.vdf has no InstallConfigStore section.")

            def build_missing(indent: str, nl: str, depth=depth) -> str:
                lines: list[str] = []
                remaining = path[depth:]
                for offset, name in enumerate(remaining):
                    ind = indent + "\t" * offset
                    lines.extend([f"{ind}{quote(name)}", f"{ind}{{"])
                inner = indent + "\t" * len(remaining)
                lines.extend(_entry(app_id, proton_name, inner, nl).split(nl))
                for offset in reversed(range(len(remaining))):
                    lines.append(indent + "\t" * offset + "}")
                return nl.join(lines)

            return _insert(text, parent, build_missing, depth)
        parent = node

    mapping = parent
    entries = mapping.find(str(app_id))
    if any(entry.open < 0 for entry in entries):
        raise ValueError(f"Invalid Proton mapping for App ID {app_id}.")

    if not entries:
        return _insert(
            text,
            mapping,
            lambda indent, nl: _entry(app_id, proton_name, indent, nl),
            len(path),
        )

    # Remove any duplicates left by earlier versions, from the end backwards.
    if len(entries) > 1:
        for duplicate in reversed(entries[1:]):
            start, end = duplicate.start, duplicate.end
            line_start = text.rfind("\n", 0, start) + 1
            if not text[line_start:start].strip():
                start = line_start
            if text[end:end + 2] == "\r\n":
                end += 2
            elif text[end:end + 1] == "\n":
                end += 1
            text = text[:start] + text[end:]
        return edit_proton_mapping(text, app_id, proton_name)

    entry = entries[0]
    names = entry.find("name")
    if len(names) > 1 or (names and names[0].open >= 0):
        raise ValueError(f"Invalid Proton mapping name for App ID {app_id}.")
    if names:
        name = names[0]
        return text[:name.value_start] + quote(proton_name) + text[name.value_end:]

    newline = "\r\n" if "\r\n" in text else "\n"
    indent = _indent(text, entry, "\t" * len(path))
    replacement = _entry(app_id, proton_name, indent, newline)
    return text[:entry.start] + replacement + text[entry.end:]


def _entry(app_id: str, proton_name: str, indent: str, nl: str) -> str:
    return nl.join([
        f"{indent}{quote(str(app_id))}",
        f"{indent}{{",
        f"{indent}\t\"name\"\t\t{quote(proton_name)}",
        f"{indent}\t\"config\"\t\t\"\"",
        f"{indent}\t\"priority\"\t\t\"250\"",
        f"{indent}}}",
    ])
