import json
import time
from pathlib import Path

import pytest
import vdf


@pytest.fixture
def steam_env(tmp_path, monkeypatch):
    from protontune import hardware, proton, protondb, scoring, steam

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    root = home / ".local/share/Steam"
    (root / "steamapps/common").mkdir(parents=True)
    (root / "config").mkdir()
    alias = home / ".steam/steam"
    alias.parent.mkdir()
    alias.symlink_to(root, target_is_directory=True)
    flatpak = home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
    snap = home / "snap/steam/common/.local/share/Steam"
    monkeypatch.setattr(steam, "_STEAM_ROOTS", [alias, root, flatpak, snap])
    monkeypatch.setattr(proton, "_SYSTEM_COMPAT_DIRS", [])

    secondary = tmp_path / "secondary"
    (secondary / "steamapps/common").mkdir(parents=True)

    def install(library: Path, app_id: str, name: str):
        directory = library / "steamapps/common" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "game.exe").write_bytes(b"MZ")
        (library / f"steamapps/appmanifest_{app_id}.acf").write_text(
            vdf.dumps({"AppState": {"appid": app_id, "name": name, "installdir": name}},
                      pretty=True)
        )

    install(root, "1245620", "ELDEN RING")
    install(secondary, "1091500", "Cyberpunk 2077")
    (root / "steamapps/libraryfolders.vdf").write_text(vdf.dumps({
        "libraryfolders": {
            "0": {"path": str(root)},
            "1": {"path": str(secondary)},
        }
    }, pretty=True))
    (root / "steamapps/common/Proton 9.0").mkdir()
    (secondary / "steamapps/common/Proton 8.0").mkdir()

    config = root / "config/config.vdf"
    config.write_text(vdf.dumps({"InstallConfigStore": {"Software": {"Valve": {"Steam": {
        "CompatToolMapping": {}
    }}}}}, pretty=True))
    local = root / "userdata/111/config/localconfig.vdf"
    local.parent.mkdir(parents=True)
    local.write_text(vdf.dumps({"UserLocalConfigStore": {"Software": {"Valve": {"Steam": {
        "apps": {"1245620": {"LaunchOptions": "EXISTING=1 %command% -novid"}}
    }}}}}, pretty=True))

    data = home / ".config/steam-proton-optimizer/data"
    data.mkdir(parents=True)
    default_data = tmp_path / "default-data"
    default_data.mkdir()
    monkeypatch.setattr(protondb, "_USER_DATA_DIR", data)
    monkeypatch.setattr(protondb, "_DEFAULT_DATA_DIR", default_data)
    protondb.clear_cache()

    reports = []
    for app_id in ("1245620", "1091500"):
        for _ in range(20):
            reports.append({
                "app": {"steam": {"appId": app_id}},
                "timestamp": int(time.time()),
                "responses": {
                    "verdict": "yes",
                    "variant": "older",
                    "protonVersion": "9.0",
                    "launchOptions": "PROTON_NO_ESYNC=1 PROTON_ENABLE_NVAPI=1 %command% -dx12",
                },
            })
    dump = data / "reports_piiremoved.json"
    dump.write_text(json.dumps(reports))

    monkeypatch.setattr(hardware, "is_steam_running", lambda: False)
    from protontune import cli
    monkeypatch.setattr(cli, "is_steam_running", lambda: False)
    monkeypatch.setattr(hardware, "detect_hdr_support", lambda: False)
    monkeypatch.setattr(hardware, "detect_distro", lambda: "ubuntu")
    monkeypatch.setattr(scoring, "find_executable", lambda name: None)

    yield {
        "home": home, "root": root, "secondary": secondary, "flatpak": flatpak,
        "snap": snap, "config": config, "local": local, "data": data,
        "dump": dump, "install": install,
    }
    protondb.clear_cache()
