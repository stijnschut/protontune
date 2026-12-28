"""Local Proton installation detection for ProtonTune.

Scans the filesystem for installed Proton builds — both official
Valve releases and custom builds (e.g. GE-Proton) — without
requiring Steam to be running.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from protontune.appinfo import read_appinfo
from protontune.models import ProtonVersion
from protontune.steam import _parse_acf_field, find_steam_libraries, find_steam_roots

_SYSTEM_COMPAT_DIRS = [
    Path("/usr/share/steam/compatibilitytools.d"),
    Path("/usr/local/share/steam/compatibilitytools.d"),
]


def _official_metadata(root: Path, libraries: list[Path]) -> dict[Path, str]:
    """Match installed official Proton directories to identifiers in Steam's cache."""
    info = read_appinfo(root, "891390")
    extended = info.get("extended", {})
    tools = extended.get("compat_tools", {}) if isinstance(extended, dict) else {}
    if not isinstance(tools, dict) or not tools:
        return {}

    # appinfo decoding lowercases keys; restore original identifiers below.
    by_app: dict[str, str] = {}
    for internal, tool in tools.items():
        if isinstance(tool, dict) and "appid" in tool:
            by_app.setdefault(str(tool["appid"]), internal)

    result: dict[Path, str] = {}
    for library in libraries:
        steamapps = library / "steamapps"
        for app_id, internal in by_app.items():
            manifest = steamapps / f"appmanifest_{app_id}.acf"
            if manifest.is_file():
                installdir = _parse_acf_field(manifest, "installdir")
                if installdir:
                    result[(steamapps / "common" / installdir).resolve()] = internal
    return result


def _custom_tool_id(entry: Path) -> Optional[str]:
    """Read the compatibility-tool identifier declared by a custom build."""
    import vdf

    manifest = entry / "compatibilitytool.vdf"
    try:
        data = vdf.loads(manifest.read_text(encoding="utf-8"))
        tools = data["compatibilitytools"]["compat_tools"]
        if isinstance(tools, dict) and tools:
            return next(iter(tools))
    except (OSError, UnicodeError, SyntaxError, ValueError, KeyError, TypeError):
        pass
    return None


def scan_proton_versions(steam_root: Optional[Path] = None) -> list[ProtonVersion]:
    """Scan all known locations for installed Proton versions.

    Checks two locations within each detected Steam root:
    1. steamapps/common/Proton */ — official Valve builds
    2. compatibilitytools.d/ — custom builds (GE-Proton, Proton-GE, etc.)
    """
    versions: list[ProtonVersion] = []
    seen_names: set[str] = set()

    roots = [steam_root] if steam_root is not None else find_steam_roots()
    for root in roots:
        libraries = find_steam_libraries(root)
        official = _official_metadata(root, libraries)

        # Official builds: steamapps/common/Proton <version>/
        for library in libraries:
            common_dir = library / "steamapps" / "common"
            if not common_dir.is_dir():
                continue
            for entry in sorted(common_dir.iterdir()):
                if entry.name.startswith("Proton ") and entry.is_dir():
                    name = entry.name
                    internal = official.get(entry.resolve()) or _to_internal_name(
                        name, is_custom=False
                    )
                    if name not in seen_names:
                        seen_names.add(name)
                        versions.append(
                            ProtonVersion(
                                name=name,
                                path=str(entry),
                                is_custom=False,
                                version=_parse_proton_version(name),
                                internal_name=internal,
                            )
                        )

    # Custom builds are handled below, including system-wide installations.
    custom_dirs = [root / "compatibilitytools.d" for root in roots]
    custom_dirs.extend(_SYSTEM_COMPAT_DIRS)
    for compat_dir in custom_dirs:
        if compat_dir.is_dir():
            for entry in sorted(compat_dir.iterdir()):
                if entry.is_dir() and _looks_like_proton(entry):
                    name = entry.name
                    if name not in seen_names:
                        seen_names.add(name)
                        versions.append(
                            ProtonVersion(
                                name=name,
                                path=str(entry),
                                is_custom=True,
                                version=_parse_proton_version(name),
                                internal_name=_custom_tool_id(entry) or _to_internal_name(
                                    name, is_custom=True
                                ),
                            )
                        )

    # Sort: official builds first, then custom, alphabetically within each group
    versions.sort(key=lambda v: (not v.is_custom, v.name.lower()))
    return versions


def _to_internal_name(name: str, is_custom: bool) -> str:
    """Derive the Steam internal name from a Proton build's display name.

    Official builds:  "Proton - Experimental" -> "proton_experimental"
    Custom builds:    "GE-Proton11-1"        -> "GE-Proton11-1"
    """
    if is_custom:
        # Custom builds use their directory name as-is
        return name
    # Steam removes the dot from official version numbers and omits ".0":
    # Proton 9.0 -> proton_9, Proton 6.3 -> proton_63.
    match = re.fullmatch(
        r"proton[ _]+(\d+)(?:[._](\d+))?(?:\s*\(beta\))?",
        name.strip(),
        flags=re.IGNORECASE,
    )
    if match:
        major, minor = match.groups()
        return f"proton_{major}" + (minor if minor and minor != "0" else "")
    return name.lower().replace(" - ", "_").replace(" ", "_")


def resolve_proton(versions: list[ProtonVersion], name: str) -> Optional[ProtonVersion]:
    """Resolve a forced Proton display name or internal identifier exactly."""
    wanted = name.strip().lower()
    for v in versions:
        if wanted in (v.name.lower(), v.internal_name.lower()):
            return v
    for v in versions:
        if not v.is_custom:
            legacy = v.name.lower().replace(" - ", "_").replace(" ", "_")
            if wanted == legacy:
                return v
            if re.fullmatch(r"proton[ _]+\d+(?:[._]\d+)?", wanted):
                if _to_internal_name(wanted, is_custom=False) == v.internal_name:
                    return v
    return None


def _parse_proton_version(name: str) -> Optional[str]:
    """Attempt to extract a semver-ish version from a Proton build name.

    Examples:
        'Proton 9.0' -> '9.0'
        'GE-Proton9-25' -> '9-25'
        'Proton Experimental' -> None
    """
    match = re.search(r"(\d[\d.]*-?\d*)", name)
    return match.group(1) if match else None


def _looks_like_proton(dir_path: Path) -> bool:
    """Heuristic: check if a directory looks like a Proton build.

    Proton builds typically contain a 'proton' script and a
    'version' file or 'dist/' directory.
    """
    proton_script = dir_path / "proton"
    if proton_script.exists() and proton_script.is_file():
        return True
    # Fallback: check for a version file or dist directory
    if (dir_path / "version").exists() or (dir_path / "dist").is_dir():
        return True
    return False


def get_proton_by_name(name: str) -> Optional[ProtonVersion]:
    """Find a specific Proton version by display name."""
    for pv in scan_proton_versions():
        if pv.name == name:
            return pv
    return None


def _sort_key_version(v: ProtonVersion) -> tuple[int, ...]:
    """Generate a sort key for version strings, handling dotted numeric versions.

    'Proton 9.0' -> (9, 0), 'Proton 7.0' -> (7, 0), 'GE-Proton9-25' -> (9, 25).
    Falls back to parsing the name if the version field is not set.
    Non-numeric versions sort before numeric ones.
    """
    ver = v.version or _parse_proton_version(v.name)
    if not ver:
        return (-1,)
    parts = re.split(r"[.\-]", ver)
    result: list[int] = []
    for p in parts:
        try:
            result.append(int(p))
        except ValueError:
            result.append(-1)
    return tuple(result)


def find_closest_proton(versions: list[ProtonVersion], target_name: str) -> Optional[ProtonVersion]:
    """Find the closest installed Proton version to a target name.

    Falls back to the latest stable Proton, then to any available
    custom build, then to the first available version.
    """
    if not versions:
        return None

    # Exact match
    for v in versions:
        if v.name.lower() == target_name.lower():
            return v

    # Match complete names, avoiding matches such as Proton 1 and Proton 10.
    target = target_name.lower().strip()
    for v in versions:
        name = v.name.lower()
        if target and (
            re.search(r"(?<![\w.])" + re.escape(target) + r"(?![\w.])", name)
            or re.search(r"(?<![\w.])" + re.escape(name) + r"(?![\w.])", target)
        ):
            return v

    # Fallback: latest stable Proton (numeric sort)
    stable = sorted(
        [v for v in versions if not v.is_custom],
        key=_sort_key_version,
        reverse=True,
    )
    if stable:
        return stable[0]

    # Fallback: latest custom build
    custom = sorted(
        [v for v in versions if v.is_custom],
        key=_sort_key_version,
        reverse=True,
    )
    if custom:
        return custom[0]

    return versions[0]
