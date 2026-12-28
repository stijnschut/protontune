"""Settings persistence for ProtonTune."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import yaml

from protontune.utils import atomic_write, ensure_config_dir, get_settings_path

_DEFAULT_SETTINGS: dict[str, Any] = {
    "max_backups": 20,
    "min_reports_for_recommendation": 3,
    "confidence_threshold": 0.3,
}


class ConfigFileError(ValueError):
    """A user configuration file exists but cannot be read safely."""


def read_yaml_mapping(path: Path) -> dict:
    """Read a YAML mapping, raising an error instead of discarding bad content."""
    try:
        with path.open("r", encoding="utf-8") as f:
            text = f.read()
        data = yaml.safe_load(text)
    except (yaml.YAMLError, OSError, UnicodeError) as e:
        raise ConfigFileError(f"Cannot read {path}: {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigFileError(f"Cannot read {path}: expected a YAML mapping.")
    return data


def load_settings() -> dict[str, Any]:
    """Load settings from the YAML file, returning defaults if absent."""
    path = get_settings_path()
    if not path.exists() and not path.is_symlink():
        return dict(_DEFAULT_SETTINGS)

    data = read_yaml_mapping(path)
    merged = dict(_DEFAULT_SETTINGS)
    merged.update(data)
    _validate(merged, path)
    return merged


def _validate(data: dict, path: Path) -> None:
    for key in ("max_backups", "min_reports_for_recommendation"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigFileError(f"Invalid {key} in {path}: expected a positive integer.")
    value = data.get("confidence_threshold")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= 1
    ):
        raise ConfigFileError(
            f"Invalid confidence_threshold in {path}: expected a number from 0 to 1."
        )


def save_settings(settings: dict[str, Any]) -> bool:
    """Persist settings to the YAML file."""
    ensure_config_dir()
    path = get_settings_path()
    if path.exists() or path.is_symlink():
        load_settings()  # Refuse to overwrite a malformed existing file.
    try:
        _validate({**_DEFAULT_SETTINGS, **settings}, path)
        atomic_write(path, yaml.dump(settings, default_flow_style=False, allow_unicode=True))
        return True
    except (yaml.YAMLError, OSError):
        return False


def get_setting(key: str, default=None):
    """Get a single setting value."""
    return load_settings().get(key, default)


def update_setting(key: str, value) -> bool:
    """Update a single setting and persist."""
    settings = load_settings()
    settings[key] = value
    return save_settings(settings)
