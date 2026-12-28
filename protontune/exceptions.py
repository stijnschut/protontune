"""Per-game exception management for ProtonTune.

Users can define exceptions — either excluding specific AppIDs from
any changes, or forcing specific launch options — via a YAML file.
The tool never touches games listed under 'exclude' AppIDs.
"""

from __future__ import annotations

import copy
from typing import Optional

from protontune.settings import ConfigFileError, read_yaml_mapping
from protontune.utils import atomic_write, ensure_config_dir, get_exceptions_path

# Default empty exceptions structure
_DEFAULT_EXCEPTIONS: dict = {
    "exclude": [],          # List of AppIDs to never modify
    "force_options": {},     # AppID -> forced launch options string
    "force_proton": {},      # AppID -> forced Proton version name
    "always_add": "",        # Personal launch options appended to every game
}


def load_exceptions() -> dict:
    """Load the per-game exceptions file, returning a default dict if absent."""
    path = get_exceptions_path()
    if not path.exists() and not path.is_symlink():
        return copy.deepcopy(_DEFAULT_EXCEPTIONS)

    data = read_yaml_mapping(path)
    for key in _DEFAULT_EXCEPTIONS:
        if key not in data:
            data[key] = copy.deepcopy(_DEFAULT_EXCEPTIONS[key])
        elif data[key] is None:
            data[key] = copy.deepcopy(_DEFAULT_EXCEPTIONS[key])

    exclude = data["exclude"]
    if not isinstance(exclude, list) or any(
        isinstance(x, bool) or not isinstance(x, (str, int)) for x in exclude
    ):
        raise ConfigFileError(f"Invalid exclude in {path}: expected a list of App IDs.")
    data["exclude"] = [str(x) for x in exclude]

    for key in ("force_options", "force_proton"):
        mapping = data[key]
        if not isinstance(mapping, dict) or any(
            isinstance(k, bool) or not isinstance(k, (str, int)) or not isinstance(v, str)
            for k, v in mapping.items()
        ):
            raise ConfigFileError(
                f"Invalid {key} in {path}: expected App IDs mapped to text values."
            )
        data[key] = {str(k): v for k, v in mapping.items()}

    if not isinstance(data["always_add"], str):
        raise ConfigFileError(f"Invalid always_add in {path}: expected text.")
    return data


def save_exceptions(data: dict) -> bool:
    """Save the exceptions dict to the YAML file."""
    ensure_config_dir()
    path = get_exceptions_path()

    import yaml
    if path.exists() or path.is_symlink():
        load_exceptions()  # Refuse to overwrite a malformed existing file.
    try:
        atomic_write(path, yaml.dump(data, default_flow_style=False, allow_unicode=True))
        return True
    except (yaml.YAMLError, OSError):
        return False


def is_excluded(app_id: str) -> bool:
    """Check whether an AppID is excluded from any modifications."""
    data = load_exceptions()
    return app_id in data.get("exclude", [])


def get_forced_options(app_id: str) -> Optional[str]:
    """Return the forced launch options string for an AppID, if any."""
    data = load_exceptions()
    return data.get("force_options", {}).get(app_id)


def get_forced_proton(app_id: str) -> Optional[str]:
    """Return the forced Proton version name for an AppID, if any."""
    data = load_exceptions()
    return data.get("force_proton", {}).get(app_id)


def add_exclusion(app_id: str) -> bool:
    """Add an AppID to the exclusion list."""
    data = load_exceptions()
    excludes = data.setdefault("exclude", [])
    if app_id not in excludes:
        excludes.append(app_id)
        return save_exceptions(data)
    return True


def remove_exclusion(app_id: str) -> bool:
    """Remove an AppID from the exclusion list."""
    data = load_exceptions()
    excludes = data.get("exclude", [])
    if app_id in excludes:
        excludes.remove(app_id)
        return save_exceptions(data)
    return True


def set_forced_options(app_id: str, options_string: str) -> bool:
    """Force specific launch options for an AppID."""
    data = load_exceptions()
    force_opts = data.setdefault("force_options", {})
    if options_string:
        force_opts[app_id] = options_string
    else:
        force_opts.pop(app_id, None)
    return save_exceptions(data)


def set_forced_proton(app_id: str, proton_name: str) -> bool:
    data = load_exceptions()
    force_proton = data.setdefault("force_proton", {})
    if proton_name:
        force_proton[app_id] = proton_name
    else:
        force_proton.pop(app_id, None)
    return save_exceptions(data)


def get_always_add() -> str:
    data = load_exceptions()
    return data.get("always_add", "") or ""


def set_always_add(options_string: str) -> bool:
    data = load_exceptions()
    data["always_add"] = options_string
    return save_exceptions(data)
