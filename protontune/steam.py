"""Steam library scanning for ProtonTune.

Detects installed Steam games by reading appmanifest_*.acf files
from all known Steam installation locations, without requiring
Steam to be running.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from protontune.models import SteamGame

# Possible Steam installation roots on a generic Linux desktop
_STEAM_ROOTS = [
    Path.home() / ".steam" / "steam",
    Path.home() / ".local" / "share" / "Steam",
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".steam" / "steam",
    Path.home() / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
    Path.home() / ".snap" / "data" / "steam" / "common" / ".local" / "share" / "Steam",
]

# Fallback: also check /usr/share/steam (native package installs)
_ALT_STEAM = Path("/usr/share/steam")
if _ALT_STEAM.exists():
    _STEAM_ROOTS.append(_ALT_STEAM)


def find_steam_roots() -> list[Path]:
    """Return all Steam roots that actually exist, without symlink duplicates."""
    roots: list[Path] = []
    seen: set[Path] = set()
    for root in _STEAM_ROOTS:
        if root.is_dir():
            resolved = root.resolve()
            if resolved not in seen:
                seen.add(resolved)
                roots.append(root)
    return roots


def find_steam_libraries(root: Path) -> list[Path]:
    """Return a Steam root and the secondary libraries registered with it."""
    import vdf

    libraries: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            resolved = path.resolve()
            if path.is_dir() and resolved not in seen:
                seen.add(resolved)
                libraries.append(path)
        except OSError:
            pass

    add(root)
    for folder_file in (
        root / "steamapps" / "libraryfolders.vdf",
        root / "config" / "libraryfolders.vdf",
    ):
        try:
            data = vdf.loads(folder_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        folders = next(
            (v for k, v in data.items() if k.lower() == "libraryfolders"), {}
        )
        if not isinstance(folders, dict):
            continue
        for key, value in folders.items():
            if not str(key).isdigit():
                continue
            path = value.get("path") if isinstance(value, dict) else value
            if not isinstance(path, str) or not path:
                continue
            library = Path(path)
            # Flatpak records its own home directory as the host's home path.
            flatpak = Path.home() / ".var" / "app" / "com.valvesoftware.Steam"
            try:
                is_flatpak = root.resolve().is_relative_to(flatpak.resolve())
            except OSError:
                is_flatpak = False
            if is_flatpak and library == Path.home() / ".local" / "share" / "Steam":
                library = root
            add(library)
    return libraries


# Known non-game AppIDs — Steam runtimes, Proton builds, tools, servers, etc.
_NON_GAME_APPIDS: set[str] = {
    # Steam Linux Runtimes
    "1070560",  # Steam Linux Runtime 1.0 (scout)
    "1391110",  # Steam Linux Runtime 2.0 (soldier)
    "1628350",  # Steam Linux Runtime 3.0 (sniper)
    "4183110",  # Steam Linux Runtime 4.0
    # Proton builds
    "1493710",  # Proton Experimental
    "1826330",  # Proton EasyAntiCheat Runtime
    "858280",   # Proton 3.7
    "1054830",  # Proton 4.11
    "1238840",  # Proton 5.0
    "1420170",  # Proton 6.3
    "1883940",  # Proton 7.0
    "2180100",  # Proton 8.0
    "2465220",  # Proton 9.0
    "3658110",  # Proton 10.0
    # Redistributables
    "228980",   # Steamworks Common Redistributables
    # VR
    "250820",   # SteamVR
    # SDKs / tools
    "243750",   # Source SDK Base 2013 Multiplayer
    "258550",   # Rust Dedicated Server
    "298740",   # Space Engineers Dedicated Server
    "4020",     # Win32 Dedicated Server
    # Steam streaming / link
    "353370",   # Steam Link
    "1466050",  # Steam Remote Play
}

# Names of runtimes and tools. Match whole names or clear suffixes so that
# games containing words such as "Proton" or "SDK" remain visible.
_NON_GAME_NAME_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^steam linux runtime(?:\b.*)?$",
        r"^steamworks common redistributables$",
        r"^proton(?:\s*-?\s*(?:\d.*|experimental|hotfix|next|easyanticheat.*|battleye.*))?$",
        r"^(?:ge-proton|proton-ge|proton-cachyos)[\w.\- ]*$",
        r".*\bredistributables?$",
        r".*\bdedicated server$",
        r"^source (?:sdk|filmmaker)(?:\b.*)?$",
        r".*\s-\s.*\b(?:sdk|workshop tools?|authoring tools?)$",
        r".*\b(?:workshop tools|authoring tools)$",
        r"^steamvr$",
        r"^steam link$",
        r"^steam streaming(?:\b.*)?$",
        r"^steam remote play(?:\b.*)?$",
    )
)


def is_actual_game_name(name: str) -> bool:
    """Check whether a game name looks like an actual game, not a Steam tool."""
    return not any(pattern.match(name.strip()) for pattern in _NON_GAME_NAME_PATTERNS)


def scan_installed_games(steam_root: Optional[Path] = None) -> list[SteamGame]:
    """Scan all detected Steam installations for installed games.

    Filters out known non-game entries (Steam runtimes, Proton builds,
    redistributables, etc.) automatically.

    Returns a list of SteamGame objects, one per installed game found.
    """
    games: list[SteamGame] = []
    seen_ids: set[str] = set()

    roots = [steam_root] if steam_root is not None else find_steam_roots()
    for root in roots:
        for library in find_steam_libraries(root):
            steamapps = library / "steamapps"
            if not steamapps.exists():
                continue

            for manifest in sorted(steamapps.glob("appmanifest_*.acf")):
                app_id = _parse_app_id(manifest.name)
                if app_id is None:
                    continue

                name = _parse_acf_field(manifest, "name")
                if not name:
                    continue

                installdir = _parse_acf_field(manifest, "installdir")
                install_path = steamapps / "common" / installdir if installdir else None

                # Filter out non-game entries
                if app_id in _NON_GAME_APPIDS or not is_actual_game_name(name):
                    continue
                if install_path and (install_path / "toolmanifest.vdf").is_file():
                    continue

                if app_id not in seen_ids:
                    seen_ids.add(app_id)
                    games.append(
                        SteamGame(
                            app_id=app_id,
                            name=name,
                            steam_path=str(root),
                            install_path=str(install_path) if install_path else None,
                        )
                    )

    return sorted(games, key=lambda g: g.name.lower())


def _parse_app_id(filename: str) -> Optional[str]:
    """Extract the numeric AppID from an appmanifest filename.

    Example: 'appmanifest_123456.acf' -> '123456'
    """
    match = re.match(r"appmanifest_(\d+)\.acf$", filename)
    return match.group(1) if match else None


def _parse_acf_field(manifest_path: Path, field: str) -> Optional[str]:
    """Parse a quoted top-level field from a Valve KeyValues (.acf) file.

    This is a minimal parser; for robust VDF parsing the 'vdf' library
    is used elsewhere. This lightweight approach is sufficient for the
    simple flat structure of appmanifest files.
    """
    try:
        content = manifest_path.read_text(errors="replace")
        # Match e.g. "name"\t\t"value"
        pattern = re.compile(
            r'^\s*"' + re.escape(field) + r'"\s+"([^"]*)"',
            re.MULTILINE,
        )
        match = pattern.search(content)
        if match:
            return match.group(1)
    except (OSError, UnicodeDecodeError):
        pass
    return None


def get_game_by_app_id(app_id: str) -> Optional[SteamGame]:
    """Look up a single game by its AppID.

    Returns None if the game is not installed locally.
    """
    for game in scan_installed_games():
        if game.app_id == app_id:
            return game
    return None
