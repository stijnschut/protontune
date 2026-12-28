"""Steam configuration management for ProtonTune.

Handles reading and writing Steam configuration files (VDF format),
backup creation, restore, and pruning of old backups.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from protontune.settings import get_setting
from protontune.steam import find_steam_roots
from protontune.utils import atomic_write, ensure_config_dir, get_backup_dir
from protontune.vdfedit import edit_proton_mapping

# How many backups to keep by default
_DEFAULT_MAX_BACKUPS = 20

last_error: Optional[str] = None


def _unique(paths: list[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            result.append(path)
    return result


def _find_steam_userdata_dirs() -> list[Path]:
    """Find Steam userdata directories containing localconfig.vdf."""
    dirs: list[Path] = []
    seen: set[Path] = set()
    for steam_root in find_steam_roots():
        userdata = steam_root / "userdata"
        if userdata.is_dir():
            for user_dir in sorted(userdata.iterdir()):
                if user_dir.is_dir():
                    config_vdf = user_dir / "config" / "localconfig.vdf"
                    if config_vdf.is_file():
                        resolved = config_vdf.resolve()
                        if resolved not in seen:
                            seen.add(resolved)
                            dirs.append(user_dir)
    return dirs


def root_for_localconfig(localconfig_path: Path) -> Path:
    """Return the Steam installation that owns an account's localconfig.vdf."""
    return localconfig_path.parents[3]


def get_config_vdf_path(steam_root: Optional[Path] = None) -> Optional[Path]:
    """Return the path to Steam's config.vdf file."""
    roots = [steam_root] if steam_root is not None else find_steam_roots()
    for root in roots:
        config_vdf = root / "config" / "config.vdf"
        if config_vdf.is_file():
            return config_vdf
    return None


def get_first_localconfig_vdf() -> Optional[Path]:
    """Return the first localconfig.vdf found (primary Steam user)."""
    dirs = _find_steam_userdata_dirs()
    if not dirs:
        return None
    return dirs[0] / "config" / "localconfig.vdf"


def get_all_localconfig_paths() -> list[Path]:
    """Return all localconfig.vdf paths across Steam users."""
    return [d / "config" / "localconfig.vdf" for d in _find_steam_userdata_dirs()]


def require_steam_closed() -> None:
    from protontune.hardware import is_steam_running

    if is_steam_running():
        raise RuntimeError(
            "Steam is currently running. Close Steam completely and try again."
        )


def _read_text(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as f:
        return f.read()


# ─── Backup Management ──────────────────────────────────────────────────────

def create_backup(
    summary: str,
    protect: Optional[str] = None,
    extra_paths: Optional[list[Path]] = None,
) -> Optional[str]:
    """Create a unique backup of Steam config files and record original paths."""
    global last_error
    last_error = None
    dest: Optional[Path] = None
    try:
        ensure_config_dir()
        backup_dir = get_backup_dir()
        base = datetime.now().strftime("%Y%m%d_%H%M%S")
        timestamp = base
        counter = 1
        while True:
            dest = backup_dir / timestamp
            try:
                dest.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                timestamp = f"{base}_{counter:03d}"
                counter += 1

        configs = [
            root / "config" / "config.vdf"
            for root in find_steam_roots()
            if (root / "config" / "config.vdf").is_file()
        ]
        sources = _unique(configs + get_all_localconfig_paths())
        for extra in extra_paths or []:
            if extra.resolve() not in {p.resolve() for p in sources}:
                sources.append(extra)

        files: list[dict] = []
        config_count = 0
        local_count = 0
        for source in sources:
            if source.name == "config.vdf":
                name = "config.vdf" if config_count == 0 else f"config_{config_count}.vdf"
                config_count += 1
            else:
                name = (
                    "localconfig.vdf" if local_count == 0
                    else f"localconfig_{local_count}.vdf"
                )
                local_count += 1
            if source.exists():
                shutil.copy2(source, dest / name)
                files.append({
                    "backup": name,
                    "original": str(source.absolute()),
                    "existed": True,
                })
            else:
                files.append({
                    "backup": None,
                    "original": str(source.absolute()),
                    "existed": False,
                })

        if not files:
            shutil.rmtree(dest, ignore_errors=True)
            last_error = "No Steam configuration files were found to back up."
            return None

        manifest = {
            "version": 2,
            "timestamp": timestamp,
            "summary": summary,
            "files_backed_up": len(files),
            "created_at": datetime.now().isoformat(),
            "files": files,
        }
        atomic_write(dest / "manifest.json", json.dumps(manifest, indent=2))
        _prune_old_backups(protect={timestamp, protect} - {None})
        return timestamp
    except (OSError, ValueError) as e:
        last_error = str(e)
        if dest is not None and dest.exists() and not (dest / "manifest.json").exists():
            shutil.rmtree(dest, ignore_errors=True)
        return None


def list_backups() -> list[dict]:
    """List available backups with metadata, sorted newest-first."""
    backup_dir = get_backup_dir()
    if not backup_dir.exists():
        return []

    backups: list[dict] = []
    for entry in backup_dir.iterdir():
        if not entry.is_dir():
            continue
        manifest_path = entry / "manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text())
                if not isinstance(manifest, dict):
                    raise ValueError("Invalid manifest")
                backups.append({
                    "timestamp": entry.name,
                    "summary": manifest.get("summary", "Unknown"),
                    "created_at": manifest.get("created_at", entry.name),
                    "files_backed_up": manifest.get("files_backed_up", 0),
                })
            except (json.JSONDecodeError, OSError, ValueError):
                backups.append({
                    "timestamp": entry.name,
                    "summary": "Corrupt manifest",
                    "created_at": entry.name,
                    "files_backed_up": 0,
                })
        else:
            backups.append({
                "timestamp": entry.name,
                "summary": "No manifest (manual backup?)",
                "created_at": entry.name,
                "files_backed_up": 0,
            })

    def sort_key(item: dict):
        created = item["created_at"]
        return (str(created), item["timestamp"])

    return sorted(backups, key=sort_key, reverse=True)


def restore_backup(timestamp: str) -> bool:
    """Restore every file in a backup to its recorded original path."""
    global last_error
    last_error = None
    written: list[tuple[Path, Optional[bytes]]] = []
    try:
        if not timestamp or Path(timestamp).name != timestamp or timestamp in (".", ".."):
            raise ValueError("Invalid backup name.")
        backup_dir = get_backup_dir() / timestamp
        manifest = json.loads((backup_dir / "manifest.json").read_text())
        if not isinstance(manifest, dict):
            raise ValueError("Invalid backup manifest.")
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(
                f"Backup {timestamp} does not record original file paths. "
                f"Its files remain in {backup_dir} and can be copied manually."
            )
        if manifest.get("files_backed_up") != len(files):
            raise ValueError("Backup manifest file count does not match its contents.")

        plan: list[tuple[Path, Optional[bytes]]] = []
        seen: set[Path] = set()
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("Invalid backup manifest entry.")
            original = item.get("original")
            if not isinstance(original, str) or not Path(original).is_absolute():
                raise ValueError("Backup manifest contains an invalid original path.")
            target = Path(original)
            if target.name not in ("config.vdf", "localconfig.vdf"):
                raise ValueError(f"Unexpected restore target: {target}")
            if target.resolve() in seen:
                raise ValueError(f"Duplicate restore target: {target}")
            seen.add(target.resolve())
            if not target.parent.is_dir():
                raise ValueError(f"Restore directory does not exist: {target.parent}")
            if item.get("existed", True):
                name = item.get("backup")
                if not isinstance(name, str) or Path(name).name != name:
                    raise ValueError("Invalid backup file name.")
                content: Optional[bytes] = (backup_dir / name).read_bytes()
            else:
                content = None
            plan.append((target, content))

        require_steam_closed()
        safety = create_backup(
            f"Before restoring {timestamp}",
            protect=timestamp,
            extra_paths=[target for target, _ in plan],
        )
        if not safety:
            raise RuntimeError(
                f"Could not save the current state before restoring: {last_error}"
            )

        for target, content in plan:
            require_steam_closed()
            previous = target.read_bytes() if target.exists() else None
            if content is None:
                target.unlink(missing_ok=True)
            else:
                atomic_write(target, content)
            written.append((target, previous))
        return True
    except Exception as e:
        rollback_errors = _rollback(written)
        last_error = str(e)
        if rollback_errors:
            last_error += "; rollback failed: " + "; ".join(rollback_errors)
        return False


def _rollback(written: list[tuple[Path, Optional[bytes]]]) -> list[str]:
    errors: list[str] = []
    for path, previous in reversed(written):
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous)
        except OSError as e:
            errors.append(f"{path}: {e}")
    return errors


def _prune_old_backups(protect: Optional[set[str]] = None) -> None:
    """Remove backups beyond the retention limit."""
    max_backups = get_setting("max_backups", _DEFAULT_MAX_BACKUPS)
    backup_dir = get_backup_dir()
    if not backup_dir.exists():
        return

    protected = protect or set()
    backups = [backup_dir / item["timestamp"] for item in list_backups()]
    # Keep protected backups, even if retention temporarily exceeds the limit.
    keep = min(max_backups, len(backups))
    ordered = [b for b in backups if b.name in protected]
    ordered += [b for b in backups if b.name not in protected]
    for old in ordered[max(keep, len([b for b in backups if b.name in protected])) :]:
        shutil.rmtree(old, ignore_errors=True)


def get_backup_count() -> int:
    """Return the number of existing backups."""
    backup_dir = get_backup_dir()
    if not backup_dir.exists():
        return 0
    return len([d for d in backup_dir.iterdir() if d.is_dir()])


# ─── Configuration Injection ───────────────────────────────────────────────

def _child(parent: dict, key: str, create: bool = False):
    matches = [k for k in parent if isinstance(k, str) and k.lower() == key.lower()]
    if len(matches) > 1:
        raise ValueError(f"Duplicate configuration keys matching {key}.")
    if matches:
        value = parent[matches[0]]
    elif create:
        value = {}
        parent[key] = value
    else:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"Configuration entry {key} is not a section.")
    return value


def _launch_entry(content: dict, app_id: str, create: bool = False) -> Optional[dict]:
    if not isinstance(content, dict):
        raise ValueError("Invalid localconfig.vdf.")
    if create and not content:
        content["UserLocalConfigStore"] = {}
    node: Optional[dict] = content
    path = ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps", str(app_id))
    for i, key in enumerate(path):
        assert node is not None
        # Do not turn an unrelated file into a Steam configuration.
        node = _child(node, key, create=create and (i > 0 or not content))
        if node is None:
            if create:
                raise ValueError(f"localconfig.vdf is missing {key}.")
            return None
    return node


def _get_launch(entry: Optional[dict]) -> str:
    if entry is None:
        return ""
    for key, value in entry.items():
        if isinstance(key, str) and key.lower() == "launchoptions":
            if not isinstance(value, str):
                raise ValueError("LaunchOptions is not text.")
            return value
    return ""


def _prepare_launch(text: str, app_id: str, options_string: str) -> str:
    import vdf

    content = vdf.loads(text)
    entry = _launch_entry(content, app_id, create=True)
    assert entry is not None
    key = next(
        (k for k in entry if isinstance(k, str) and k.lower() == "launchoptions"),
        "LaunchOptions",
    )
    entry[key] = options_string
    return vdf.dumps(content, pretty=True)


def write_launch_options(app_id: str, options_string: str, localconfig_path: Path) -> bool:
    """Write launch options for a specific game into localconfig.vdf."""
    global last_error
    last_error = None
    try:
        content = _prepare_launch(_read_text(localconfig_path), app_id, options_string)
        require_steam_closed()
        atomic_write(localconfig_path, content)
        return True
    except Exception as e:
        last_error = str(e)
        return False


def write_proton_version(app_id: str, proton_name: str, config_path: Path) -> bool:
    """Force a Proton version while preserving Steam's text formatting."""
    global last_error
    last_error = None
    try:
        content = edit_proton_mapping(_read_text(config_path), app_id, proton_name)
        require_steam_closed()
        atomic_write(config_path, content)
        return True
    except Exception as e:
        last_error = str(e)
        return False


def apply_changes(
    changes: list[tuple[str, Optional[str], Optional[str]]],
    localconfig_path: Path,
    config_path: Path,
    expected: Optional[dict[Path, bytes]] = None,
) -> None:
    """Prepare all changes before writing, and roll back if a write fails.

    Each change is (App ID, launch options or None, Proton identifier or None).
    None leaves the corresponding setting unchanged.
    """
    originals = {
        localconfig_path: localconfig_path.read_bytes(),
        config_path: config_path.read_bytes(),
    }
    if expected is not None and originals != expected:
        raise RuntimeError(
            "Steam configuration changed after the preview. Review the changes again."
        )

    local_text = originals[localconfig_path].decode("utf-8")
    config_text = originals[config_path].decode("utf-8")
    for app_id, options, proton in changes:
        if options is not None:
            local_text = _prepare_launch(local_text, app_id, options)
        if proton is not None:
            config_text = edit_proton_mapping(config_text, app_id, proton)

    pending = []
    for path, text in ((config_path, config_text), (localconfig_path, local_text)):
        data = text.encode("utf-8")
        if data != originals[path]:
            pending.append((path, data))

    written: list[tuple[Path, Optional[bytes]]] = []
    try:
        for path, data in pending:
            require_steam_closed()
            atomic_write(path, data)
            written.append((path, originals[path]))
    except Exception as e:
        errors = _rollback(written)
        if errors:
            raise RuntimeError(
                f"{e}; rollback failed: {'; '.join(errors)}"
            ) from e
        raise


def read_launch_options(app_id: str, localconfig_path: Path) -> Optional[str]:
    """Read current launch options for a specific game."""
    import vdf

    try:
        content = vdf.loads(_read_text(localconfig_path))
        return _get_launch(_launch_entry(content, app_id))
    except Exception:
        return None


def read_proton_version(app_id: str, config_path: Path) -> Optional[str]:
    """Read the currently forced Proton version for a game."""
    import vdf

    try:
        node = vdf.loads(_read_text(config_path))
        for key in (
            "InstallConfigStore", "Software", "Valve", "Steam",
            "CompatToolMapping", str(app_id),
        ):
            node = _child(node, key)
            if node is None:
                return None
        return next(
            (v for k, v in node.items() if k.lower() == "name"),
            None,
        )
    except Exception:
        return None
