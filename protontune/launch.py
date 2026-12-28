"""Parse, merge, and compare Steam launch options while preserving quoting."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Optional

_ENV = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)

WRAPPERS = {
    "gamemoderun", "mangohud", "prime-run", "obs-gamecapture", "gamescope",
    "steam-run", "steam-runtime", "vkbasalt", "nvidia-offload", "taskset",
    "numactl", "chrt", "nice", "ionice", "strangle", "wine", "env",
    "switcherooctl", "dbus-launch", "firejail", "eatmydata", "catchsegv",
    "primusrun", "optirun", "lsfg", "wayland-run", "gamescope-session",
}


def tokenize(text: str) -> list[str]:
    """Split on unquoted whitespace without removing quotes or escapes."""
    tokens: list[str] = []
    current: list[str] = []
    quote: Optional[str] = None
    escaped = False
    for char in text:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\" and quote != "'":
            current.append(char)
            escaped = True
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
        elif char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(char)
    if quote or escaped:
        raise ValueError(f"Unbalanced quotes or escape in launch options: {text}")
    if current:
        tokens.append("".join(current))
    return tokens


def unquote(value: str) -> str:
    """Return the literal value of a shell word."""
    out: list[str] = []
    quote: Optional[str] = None
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and quote != "'" and i + 1 < len(value):
            nxt = value[i + 1]
            if quote == '"' and nxt not in ('"', "\\", "$", "`"):
                out.append(char)
            else:
                out.append(nxt)
                i += 1
        elif quote:
            if char == quote:
                quote = None
            else:
                out.append(char)
        elif char in ("'", '"'):
            quote = char
        else:
            out.append(char)
        i += 1
    return "".join(out)


def wrapper_name(token: str) -> str:
    return unquote(token).rsplit("/", 1)[-1]


def group_wrappers(tokens: list[str]) -> list[str]:
    """Keep each wrapper together with the arguments passed to it."""
    groups: list[list[str]] = []
    for token in tokens:
        if not groups or wrapper_name(token) in WRAPPERS:
            # gamescope ends its own arguments with "--".
            groups.append([token])
        else:
            groups[-1].append(token)
    return [" ".join(group) for group in groups]


@dataclass
class LaunchOptions:
    env: dict[str, str] = field(default_factory=dict)
    wrappers: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    has_command: bool = False

    def render(self) -> str:
        prefix = [f"{k}={v}" for k, v in self.env.items()] + self.wrappers
        if prefix or self.has_command:
            return " ".join(prefix + ["%command%"] + self.args)
        return " ".join(self.args)


def parse_launch(text: Optional[str], report: bool = False) -> LaunchOptions:
    """Parse a Steam launch-options string.

    Without %command%, Steam treats the whole string as game arguments.
    Community reports sometimes omit %command% after environment assignments
    or wrappers, so those prefixes are recognised when ``report`` is true.
    """
    result = LaunchOptions()
    if not text or not text.strip():
        return result
    tokens = tokenize(text)
    command = next(
        (i for i, token in enumerate(tokens) if token.lower() == "%command%"),
        None,
    )

    if command is not None:
        before, after = tokens[:command], tokens[command + 1:]
        result.has_command = True
    elif report:
        before, after = [], []
        i = 0
        while i < len(tokens) and _ENV.match(tokens[i]):
            before.append(tokens[i])
            i += 1
        while i < len(tokens) and wrapper_name(tokens[i]) in WRAPPERS:
            before.append(tokens[i])
            i += 1
            if wrapper_name(before[-1]) == "gamescope":
                while i < len(tokens):
                    before.append(tokens[i])
                    i += 1
                    if before[-1] == "--":
                        break
        after = tokens[i:]
    else:
        result.args = tokens
        return result

    i = 0
    while i < len(before):
        match = _ENV.match(before[i])
        if not match:
            break
        result.env[match.group(1)] = match.group(2)
        i += 1

    # "env KEY=value ..." can also introduce environment assignments.
    if i < len(before) and before[i] == "env":
        j = i + 1
        while j < len(before) and _ENV.match(before[j]):
            match = _ENV.match(before[j])
            assert match is not None
            result.env[match.group(1)] = match.group(2)
            j += 1
        if j > i + 1:
            i = j

    result.wrappers = group_wrappers(before[i:])
    result.args = after
    return result


RENDERER_ARGS = {
    "-dx8", "-dx9", "-dx10", "-dx11", "-dx12",
    "-d3d8", "-d3d9", "-d3d10", "-d3d11", "-d3d12",
    "-vulkan", "-force-d3d9", "-force-d3d11", "-force-d3d12", "-force-vulkan",
    "-opengl", "-force-glcore", "-force-opengl", "-force-gl", "-forcevulkan",
    "-use-d3d11", "-use-d3d12", "-use-dx11", "-use-dx12", "-use-vulkan",
    "-directx11", "-directx12",
}


def _is_renderer(flag: str) -> bool:
    flag = flag.lower()
    if flag.startswith("--"):
        flag = flag[1:]
    return flag in RENDERER_ARGS or flag in (
        "/gldevice:vulkan", "/gldevice:opengl", "/gldevice:d3d11"
    )


def argument_units(args: list[str]) -> list[list[str]]:
    """Group options with simple following values, such as -width 1920."""
    units: list[list[str]] = []
    i = 0
    while i < len(args):
        unit = [args[i]]
        if (
            args[i].startswith(("-", "+"))
            and "=" not in args[i]
            and i + 1 < len(args)
            and not args[i + 1].startswith(("-", "+"))
        ):
            # Only consume clearly numeric or quoted values; other bare words
            # may be independent arguments.
            nxt = args[i + 1]
            if re.fullmatch(r"\d+(?:\.\d+)?(?:x\d+)?", nxt) or (
                len(nxt) >= 2 and nxt[0] in "\"'" and nxt[-1] == nxt[0]
            ):
                unit.append(nxt)
                i += 1
        units.append(unit)
        i += 1
    return units


def normalize_launch(text: str) -> str:
    """Remove duplicate environment assignments, keeping the last value."""
    parsed = parse_launch(text)
    if not parsed.has_command:
        return text
    return parsed.render()


def merge_launch_options(
    existing: str,
    proposed: str,
    prefer_proposed: bool = False,
) -> str:
    """Merge proposed options into existing ones.

    Existing environment values win conflicts unless ``prefer_proposed`` is
    set for an explicit user preference. Other existing options are retained.
    """
    if not existing or not existing.strip():
        return normalize_launch(proposed) if proposed else ""
    if not proposed or not proposed.strip():
        return existing

    current = parse_launch(existing)
    new = parse_launch(proposed)

    related_groups = (
        {"PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND", "SDL_VIDEODRIVER",
         "SDL_VIDEO_DRIVER", "GDK_BACKEND"},
        {"PROTON_ENABLE_HDR", "DXVK_HDR", "ENABLE_HDR_WSI", "PROTON_ENABLED_HDR"},
        {"PROTON_USE_WINED3D", "DXVK_ASYNC", "PROTON_USE_DXVK"},
        {"PROTON_USE_NTSYNC", "PROTON_ENABLE_NTSYNC", "PROTON_NO_NTSYNC"},
    )
    original_keys = set(current.env)
    for key, value in new.env.items():
        if not prefer_proposed and key not in original_keys:
            if any(
                key in group and any(existing_key in group for existing_key in original_keys)
                for group in related_groups
            ):
                continue
        if key not in current.env or prefer_proposed:
            current.env[key] = value

    for wrapper in new.wrappers:
        name = wrapper_name(tokenize(wrapper)[0])
        match = next(
            (
                i for i, old in enumerate(current.wrappers)
                if wrapper_name(tokenize(old)[0]) == name
            ),
            None,
        )
        if match is None:
            current.wrappers.append(wrapper)
        elif prefer_proposed:
            current.wrappers[match] = wrapper

    current_units = argument_units(current.args)
    for unit in argument_units(new.args):
        if unit in current_units:
            continue
        flag = unit[0].split("=", 1)[0]
        conflict = None
        if flag.startswith(("-", "+")):
            for i, old in enumerate(current_units):
                old_flag = old[0].split("=", 1)[0]
                if _is_renderer(old_flag) and _is_renderer(flag):
                    conflict = i
                    break
                if old_flag == flag and (
                    len(unit) > 1 or len(old) > 1 or "=" in unit[0] or "=" in old[0]
                ):
                    conflict = i
                    break
        if conflict is None:
            current_units.append(unit)
        elif prefer_proposed:
            current_units[conflict] = unit
    current.args = [token for unit in current_units for token in unit]
    current.has_command = current.has_command or new.has_command

    merged = current.render()
    # Preserve the original spelling and spacing when nothing changed.
    original = parse_launch(existing)
    if merged == original.render():
        return existing
    return merged


def settings_diff(
    before_launch: str,
    after_launch: str,
    before_proton: Optional[str],
    after_proton: Optional[str],
) -> str:
    """Return a unified diff of launch options and the Proton mapping."""
    before = [
        f"Launch options: {before_launch or '(none)'}",
        f"Proton: {before_proton or '(Steam default)'}",
    ]
    after = [
        f"Launch options: {after_launch or '(none)'}",
        f"Proton: {after_proton or '(Steam default)'}",
    ]
    lines = list(difflib.unified_diff(
        before, after, fromfile="current", tofile="proposed", lineterm="", n=2
    ))
    if not lines:
        return "No changes."
    return "\n".join(lines)
