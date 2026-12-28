import io
import json
import os
import shutil
import tarfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import vdf

from protontune import cli, config, hardware, proton, protondb, scoring, steam
from protontune.exceptions import load_exceptions, set_forced_options, set_forced_proton
from protontune.launch import merge_launch_options, parse_launch, settings_diff
from protontune.models import GPUVendor, HardwareProfile, ProtonDBReport, ProtonVersion, SteamGame
from protontune.recommendations import build_recommendation, make_context
from protontune.settings import ConfigFileError, load_settings, save_settings


def report(options="", **kwargs):
    values = dict(
        app_id="1", steam_id="1", reported_at=datetime.now(), author="test",
        rating="Gold", launch_options=options,
    )
    values.update(kwargs)
    return ProtonDBReport(**values)


def score(reports, vendor=GPUVendor.AMD, versions=None):
    return scoring.score_recommendations(
        SteamGame("1", "Game", "/steam"),
        reports,
        HardwareProfile(vendor),
        versions or [],
    )


def test_merge_preserves_existing_options_and_quotes():
    existing = 'EXISTING="keep me" mangohud %command% -novid'
    proposed = 'EXISTING=2 PROTON_LOG=1 %command% -novid -dx12'
    merged = merge_launch_options(existing, proposed)
    assert merged == 'EXISTING="keep me" PROTON_LOG=1 mangohud %command% -novid -dx12'
    assert merge_launch_options(merged, proposed) == merged


def test_merge_game_arguments_without_command():
    assert merge_launch_options("-novid", "A=1 %command% -dx12") == "A=1 %command% -novid -dx12"
    assert merge_launch_options("-novid", "") == "-novid"


def test_diff_shows_launch_options_and_proton():
    diff = settings_diff("-novid", "-novid -dx12", None, "proton_9")
    assert "-Launch options: -novid" in diff
    assert "+Launch options: -novid -dx12" in diff
    assert "-Proton: (Steam default)" in diff
    assert "+Proton: proton_9" in diff
    assert settings_diff("a", "a", "proton_9", "proton_9") == "No changes."


def test_real_games_are_not_filtered(steam_env):
    games = {
        "1245620": "ELDEN RING",
        "107410": "Arma 3",
        "346110": "ARK: Survival Evolved",
        "211820": "Starbound",
        "222730": "Reus",
        "207690": "Botanicula",
        "246760": "Legends of Eisenwald",
        "961740": "Quantum Retribution",
        "900001": "Proton Pulse",
        "900002": "The SDK Adventure",
    }
    for app_id, name in games.items():
        steam_env["install"](steam_env["root"], app_id, name)
    steam_env["install"](steam_env["root"], "900003", "Proton 10.0")
    steam_env["install"](steam_env["root"], "900004", "Steam Linux Runtime 3.0 (sniper)")
    found = {g.app_id for g in steam.scan_installed_games()}
    assert set(games) <= found
    assert "900003" not in found
    assert "900004" not in found


def test_secondary_libraries_and_symlink_deduplication(steam_env):
    assert len(steam.find_steam_roots()) == 1
    games = {g.app_id: g for g in steam.scan_installed_games()}
    assert games["1091500"].name == "Cyberpunk 2077"
    assert {p.internal_name for p in proton.scan_proton_versions()} == {"proton_8", "proton_9"}
    assert len(config.get_all_localconfig_paths()) == 1


def test_legacy_library_folders(steam_env):
    path = steam_env["root"] / "steamapps/libraryfolders.vdf"
    path.write_text(vdf.dumps({
        "LibraryFolders": {"1": str(steam_env["secondary"])}
    }, pretty=True))
    assert steam_env["secondary"] in steam.find_steam_libraries(steam_env["root"])


@pytest.mark.parametrize("installation", ["flatpak", "snap"])
def test_sandboxed_steam_configuration(steam_env, installation):
    root = steam_env[installation]
    shutil.copytree(steam_env["root"], root)
    shutil.rmtree(steam_env["home"] / ".steam")
    shutil.rmtree(steam_env["root"])
    local = root / "userdata/111/config/localconfig.vdf"
    assert config.get_all_localconfig_paths() == [local]
    selected_root = config.root_for_localconfig(local)
    assert config.get_config_vdf_path(selected_root) == root / "config/config.vdf"
    config.apply_changes(
        [("1245620", "A=1 %command%", "proton_9")],
        local, root / "config/config.vdf",
    )
    assert config.read_launch_options("1245620", local) == "A=1 %command%"
    assert config.read_proton_version("1245620", root / "config/config.vdf") == "proton_9"


@pytest.mark.parametrize("vendor", [GPUVendor.AMD, GPUVendor.INTEL, GPUVendor.NVIDIA])
def test_gpu_specific_recommendations(vendor):
    reports = [
        report("PROTON_ENABLE_NVAPI=1 %command% --disable-amd-stutter-workaround")
        for _ in range(2)
    ]
    tokens = set(score(reports, vendor).combined_launch_string.split())
    assert ("PROTON_ENABLE_NVAPI=1" in tokens) == (vendor == GPUVendor.NVIDIA)
    assert ("--disable-amd-stutter-workaround" in tokens) == (vendor == GPUVendor.AMD)
    hardware = HardwareProfile(vendor)
    assert scoring.gpu_allowed("RADV_TEST", "1", hardware) == (vendor == GPUVendor.AMD)
    assert scoring.gpu_allowed("INTEL_TEST", "1", hardware) == (vendor == GPUVendor.INTEL)


def test_dump_is_loaded_once_and_invalidated(steam_env, monkeypatch):
    calls = []
    original = protondb._iter_json_entries

    def counted(path, flat):
        calls.append(path)
        yield from original(path, flat)

    monkeypatch.setattr(protondb, "_iter_json_entries", counted)
    assert len(protondb.load_reports_for_game("1245620")) == 20
    assert len(protondb.load_reports_for_game("1091500")) == 20
    assert len(protondb.load_reports_for_game("1245620")) == 20
    assert len(calls) == 1

    steam_env["dump"].write_text("[]")
    assert protondb.load_reports_for_game("1245620") == []
    assert len(calls) == 2


def test_streaming_json_across_chunks(tmp_path, monkeypatch):
    entries = [{"text": "x" * (1024 * 1024 + 10)}, {"n": 2}, 3]
    assert list(protondb._iter_array(io.StringIO(json.dumps(entries)))) == entries
    with pytest.raises(ValueError):
        list(protondb._iter_array(io.StringIO('[{"a": 1},')))


def test_newest_dump_is_selected(steam_env):
    data = steam_env["data"]
    steam_env["dump"].unlink()
    old = data / "reports_sep1_2025.json"
    new = data / "reports_nov1_2026.json"
    old.write_text("[]")
    new.write_text("[]")
    directory = data / "reports"
    directory.mkdir()
    (directory / "1.json").write_text("[]")
    old_time = datetime(2025, 1, 1).timestamp()
    os.utime(directory / "1.json", (old_time, old_time))
    assert protondb.find_dump_file() == new

    new_time = datetime(2027, 1, 1).timestamp()
    os.utime(directory / "1.json", (new_time, new_time))
    assert protondb.find_dump_file() == directory
    info = protondb.get_dump_info()
    assert info["format"] == "directory (extracted reports)"
    assert "size_mb" in info


def test_report_arguments_wrappers_and_unique_variables(monkeypatch):
    monkeypatch.setattr(
        scoring, "find_executable",
        lambda name: "/usr/bin/steam-run" if name == "steam-run" else None,
    )
    reports = [
        report(
            'PROTON_NO_ESYNC=1 WINEDLLOVERRIDES="d3d11=n,b; d3dcompiler_47=n" '
            'steam-run %command% -dx12'
        ),
        report(
            'PROTON_NO_ESYNC=1 WINEDLLOVERRIDES="d3d11=n,b; d3dcompiler_47=n" '
            'steam-run %command% -dx12'
        ),
        report("PROTON_NO_ESYNC=0 %command%"),
    ]
    rec = score(reports)
    parsed = parse_launch(rec.combined_launch_string)
    assert parsed.env["PROTON_NO_ESYNC"] == "1"
    assert parsed.wrappers == ["steam-run"]
    assert parsed.args == ["-dx12"]
    assert 'WINEDLLOVERRIDES="d3d11=n,b; d3dcompiler_47=n"' in rec.combined_launch_string


def test_proton_variants_and_recency():
    versions = [
        ProtonVersion("Proton 8.0", "/8", False, "8.0", "proton_8"),
        ProtonVersion("Proton 9.0", "/9", False, "9.0", "proton_9"),
        ProtonVersion("Proton - Experimental", "/e", False, None, "proton_experimental"),
    ]
    reports = [report(variant="official") for _ in range(5)]
    reports.append(report(variant="older", proton_version="8.0-5"))
    assert score(reports, versions=versions).proton_version.internal_name == "proton_9"

    reports = [report(variant="official")]
    reports += [report(variant="older", proton_version="8.0-5") for _ in range(5)]
    assert score(reports, versions=versions).proton_version.internal_name == "proton_8"

    experimental = [report(variant="experimental"), report()]
    rec = score(experimental, versions=versions)
    assert rec.proton_version.internal_name == "proton_experimental"

    old = datetime.now() - timedelta(days=365 * 4)
    reports = [
        report(proton_version="8.0", reported_at=old),
        report(proton_version="8.0", reported_at=old),
        report(proton_version="9.0"),
    ]
    assert score(reports, versions=versions).proton_version.internal_name == "proton_9"


def context(steam_env):
    return make_context(
        HardwareProfile(GPUVendor.AMD),
        proton.scan_proton_versions(steam_env["root"]),
    )


def test_forced_settings_and_native_games(steam_env):
    games = {g.app_id: g for g in steam.scan_installed_games()}
    game = games["1245620"]
    set_forced_proton(game.app_id, "Proton 8.0")
    rec = build_recommendation(game, context(steam_env))
    assert rec.preserve_launch_options
    assert rec.proton_version.internal_name == "proton_8"

    set_forced_options(game.app_id, "FORCED=1 %command%")
    rec = build_recommendation(game, context(steam_env))
    assert rec.combined_launch_string == "FORCED=1 %command%"
    assert rec.proton_version.internal_name == "proton_8"

    set_forced_proton(game.app_id, "")
    rec = build_recommendation(game, context(steam_env))
    assert rec.proton_version.internal_name == "proton_9"

    set_forced_options(game.app_id, "")
    native = Path(game.install_path)
    (native / "game.exe").unlink()
    (native / "game.x86_64").write_bytes(b"\x7fELF")
    assert "Native Linux" in build_recommendation(game, context(steam_env)).skip_reason
    set_forced_proton(game.app_id, "proton_9")
    assert build_recommendation(game, context(steam_env)).skip_reason is None


def test_hdr_and_gamemode(steam_env, monkeypatch):
    monkeypatch.setattr(hardware, "detect_hdr_support", lambda: True)
    game = steam.get_game_by_app_id("1245620")
    rec = build_recommendation(game, context(steam_env))
    assert "PROTON_ENABLE_HDR=1" in rec.combined_launch_string
    assert "DXVK_HDR=1" in rec.combined_launch_string
    assert "gamemoderun" not in rec.combined_launch_string

    monkeypatch.setattr(scoring, "find_executable", lambda name: "/usr/bin/gamemoderun")
    rec = build_recommendation(game, context(steam_env))
    assert "gamemoderun %command%" in rec.combined_launch_string


@pytest.mark.parametrize("mode", ["merge", "replace"])
def test_apply_flow(steam_env, monkeypatch, mode):
    game = steam.get_game_by_app_id("1245620")
    monkeypatch.setattr(cli, "detect_hardware", lambda: HardwareProfile(GPUVendor.AMD))
    monkeypatch.setattr(cli, "_select_games", lambda games: [game])
    monkeypatch.setattr(cli, "_wait_for_enter", lambda: None)
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **kw: mode)
    monkeypatch.setattr(cli.Confirm, "ask", lambda *a, **kw: True)

    cli._apply_optimizations()

    launch = config.read_launch_options(game.app_id, steam_env["local"])
    if mode == "merge":
        assert launch == "EXISTING=1 PROTON_NO_ESYNC=1 %command% -novid -dx12"
    else:
        assert launch == "PROTON_NO_ESYNC=1 %command% -dx12"
    assert config.read_proton_version(game.app_id, steam_env["config"]) == "proton_9"


def test_multiple_accounts_require_selection(steam_env, monkeypatch):
    second = steam_env["root"] / "userdata/222/config/localconfig.vdf"
    second.parent.mkdir(parents=True)
    shutil.copy2(steam_env["local"], second)
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **kw: "2")
    assert cli._select_account()[1].resolve() == second.resolve()
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **kw: "0")
    assert cli._select_account() is None


def test_mapping_updates_existing_entry_and_prepares_both_files(steam_env):
    path = steam_env["config"]
    path.write_text(vdf.dumps({"InstallConfigStore": {"Software": {"Valve": {"Steam": {
        "CompatToolMapping": {"1245620": {"name": "proton_8"}}
    }}}}}, pretty=True))
    assert config.write_proton_version("1245620", "proton_9", path)
    data = vdf.loads(path.read_text())
    mapping = data["InstallConfigStore"]["Software"]["Valve"]["Steam"]["CompatToolMapping"]
    assert list(mapping) == ["1245620"]
    assert mapping["1245620"]["name"] == "proton_9"

    before = steam_env["local"].read_bytes()
    path.write_text('"InstallConfigStore"\n{\n')
    with pytest.raises(ValueError):
        config.apply_changes(
            [("1245620", "CHANGED=1 %command%", "proton_9")],
            steam_env["local"], path,
        )
    assert steam_env["local"].read_bytes() == before


def test_missing_localconfig_keys_are_saved(steam_env):
    path = steam_env["local"]
    path.write_text('"UserLocalConfigStore"\n{\n}\n')
    assert config.write_launch_options("1", "-novid", path)
    assert config.read_launch_options("1", path) == "-novid"
    path.write_text('"Unrelated"\n{\n}\n')
    assert not config.write_launch_options("1", "-novid", path)


def test_restore_uses_recorded_paths_and_saves_current_state(steam_env):
    local = steam_env["local"]
    original = local.read_bytes()
    backup = config.create_backup("test")
    assert config.write_launch_options("1245620", "CHANGED=1 %command%", local)
    changed = local.read_bytes()

    earlier = steam_env["root"] / "userdata/000/config/localconfig.vdf"
    earlier.parent.mkdir(parents=True)
    earlier.write_text('"UserLocalConfigStore"\n{\n}\n')
    earlier_content = earlier.read_bytes()

    assert config.restore_backup(backup)
    assert local.read_bytes() == original
    assert earlier.read_bytes() == earlier_content

    from protontune.utils import get_backup_dir
    safety = [b for b in config.list_backups() if b["summary"].startswith("Before restoring")]
    assert len(safety) == 1
    directory = get_backup_dir() / safety[0]["timestamp"]
    manifest = json.loads((directory / "manifest.json").read_text())
    saved = next(
        f for f in manifest["files"] if Path(f["original"]).resolve() == local.resolve()
    )
    assert (directory / saved["backup"]).read_bytes() == changed

    (get_backup_dir() / backup / "localconfig.vdf").unlink()
    assert not config.restore_backup(backup)


def test_steam_check_fails_closed(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("pgrep")

    monkeypatch.setattr("subprocess.run", missing)
    with pytest.raises(hardware.SteamCheckError):
        hardware.is_steam_running()


def test_malformed_yaml_is_not_overwritten(steam_env):
    from protontune.utils import get_exceptions_path, get_settings_path

    for path, load in (
        (get_settings_path(), load_settings),
        (get_exceptions_path(), load_exceptions),
    ):
        path.write_text("broken: [\n")
        with pytest.raises(ConfigFileError):
            load()
        assert path.read_text() == "broken: [\n"
    with pytest.raises(ConfigFileError):
        save_settings({"max_backups": 5})


def make_archive(path, name):
    with tarfile.open(path, "w:gz") as tar:
        content = b"[]"
        info = tarfile.TarInfo(name)
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))


def test_download_and_safe_extraction(steam_env, tmp_path):
    archive = tmp_path / "dump.tar.gz"
    make_archive(archive, "reports_piiremoved.json")
    assert protondb.download_and_extract(archive.as_uri())
    assert steam_env["dump"].read_text() == "[]"

    make_archive(archive, "../outside.json")
    assert not protondb.download_and_extract(archive.as_uri())
    assert "Unsafe path" in protondb.last_download_error
    assert not (steam_env["data"].parent / "outside.json").exists()

    assert not protondb.download_and_extract((tmp_path / "missing.tar.gz").as_uri())
    assert protondb.last_download_error


def test_personal_wrappers_are_not_recommended_but_existing_ones_remain(monkeypatch):
    monkeypatch.setattr(scoring, "find_executable", lambda name: None)
    rec = score([
        report("obs-gamecapture mangohud gamescope -f -- taskset -c 0-3 %command% -dx12")
        for _ in range(2)
    ])
    assert parse_launch(rec.combined_launch_string).wrappers == []
    assert "-dx12" in rec.combined_launch_string

    existing = "obs-gamecapture mangohud %command% -novid"
    merged = merge_launch_options(existing, rec.combined_launch_string)
    assert parse_launch(merged).wrappers == ["obs-gamecapture", "mangohud"]


def make_legacy_backup(duplicate=False):
    from protontune.utils import get_backup_dir

    backup = config.create_backup("legacy")
    directory = get_backup_dir() / backup
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    del manifest["files"]
    del manifest["version"]
    if duplicate:
        shutil.copy2(directory / "localconfig.vdf", directory / "localconfig_1.vdf")
        manifest["files_backed_up"] += 1
    manifest_path.write_text(json.dumps(manifest))
    return backup, directory


@pytest.mark.parametrize("duplicate", [False, True])
def test_restore_unambiguous_legacy_backup(steam_env, duplicate):
    backup, _ = make_legacy_backup(duplicate)
    original = steam_env["local"].read_bytes()
    assert config.write_launch_options("1245620", "CHANGED=1 %command%", steam_env["local"])

    assert config.restore_backup(backup)
    assert steam_env["local"].read_bytes() == original
    assert any(b["summary"].startswith("Before restoring") for b in config.list_backups())


def test_ambiguous_legacy_backup_requires_user_mapping(steam_env, monkeypatch):
    second = steam_env["root"] / "userdata/222/config/localconfig.vdf"
    second.parent.mkdir(parents=True)
    shutil.copy2(steam_env["local"], second)
    assert config.write_launch_options("1245620", "SECOND=1 %command%", second)

    backup, directory = make_legacy_backup()
    saved = {
        p.name: p.read_bytes()
        for p in directory.glob("localconfig*.vdf")
    }
    first_original = steam_env["local"].read_bytes()
    second_original = second.read_bytes()
    assert config.write_launch_options("1245620", "CHANGED=1 %command%", steam_env["local"])
    assert config.write_launch_options("1245620", "CHANGED=2 %command%", second)

    assert not config.restore_backup(backup)
    assert config.read_launch_options("1245620", steam_env["local"]) == "CHANGED=1 %command%"

    # The restore menu lets the user identify each destination.
    monkeypatch.setattr(cli.IntPrompt, "ask", lambda *a, **kw: 1)
    monkeypatch.setattr(cli.Confirm, "ask", lambda *a, **kw: True)
    monkeypatch.setattr(cli, "_wait_for_enter", lambda: None)
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **kw: "1")
    cli._restore_backup()

    assert len(saved) == 2
    assert steam_env["local"].read_bytes() == first_original
    assert second.read_bytes() == second_original
