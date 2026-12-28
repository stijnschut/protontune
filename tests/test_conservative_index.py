import json
import sqlite3
import time
from datetime import datetime

import pytest

from protontune import hardware, protondb, scoring, steam
from protontune.exceptions import set_always_add, set_forced_options
from protontune.launch import merge_launch_options
from protontune.models import GPUVendor, HardwareProfile, SteamGame
from protontune.recommendations import build_recommendation, make_context
from tests.test_improvements import report


def score(reports, session=None):
    return scoring.score_recommendations(
        SteamGame("1", "Game", "/steam"),
        reports,
        HardwareProfile(GPUVendor.AMD, display_session=session),
        [],
    )


def test_personal_and_mod_options_are_excluded(steam_env):
    options = (
        "WINEDLLOVERRIDES=winmm,version=n,b PROTON_ENABLE_HDR=1 DXVK_HDR=1 "
        "SteamDeck=1 PROTON_NO_ESYNC=1 %command% "
        "--launcher-skip -skipStartScreen --intro-skip -modded -windowed -dx11"
    )
    rec = score([report(options) for _ in range(20)], "x11")
    assert rec.combined_launch_string == "PROTON_NO_ESYNC=1 %command% -dx11"


@pytest.mark.parametrize("session, expected", [
    ("wayland", True),
    ("x11", False),
])
def test_wayland_requires_matching_display(steam_env, session, expected):
    rec = score([report("PROTON_ENABLE_WAYLAND=1 %command%") for _ in range(20)], session)
    assert ("PROTON_ENABLE_WAYLAND=1" in rec.combined_launch_string) == expected


def test_unknown_display_excludes_display_settings(steam_env, monkeypatch):
    for name in ("XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    rec = score([report("PROTON_ENABLE_WAYLAND=1 %command%") for _ in range(20)])
    assert rec.combined_launch_string == ""


def test_options_need_strong_support(steam_env):
    now = datetime.now()
    reports = [report("PROTON_NO_ESYNC=1 %command%", reported_at=now) for _ in range(4)]
    reports += [report("-dx11", reported_at=now) for _ in range(3)]
    reports += [report("", reported_at=now) for _ in range(13)]
    # 4/20 = 20%, 3/20 = 15%.
    assert "-dx11" in score(reports).combined_launch_string
    reports = [report("PROTON_NO_ESYNC=1 %command%") for _ in range(2)]
    reports += [report("") for _ in range(18)]
    assert score(reports).combined_launch_string == ""
    assert score([report("-dx11")]).combined_launch_string == ""


def test_shell_reports_are_ignored(steam_env):
    reports = [
        report('eval $(echo "%command%" | sed s/a/b/) -dx11')
        for _ in range(20)
    ]
    assert score(reports).combined_launch_string == ""


def write_reports(env, options):
    entries = [
        {
            "app": {"steam": {"appId": "1245620"}},
            "timestamp": int(time.time()),
            "responses": {"verdict": "yes", "variant": "official", "launchOptions": options},
        }
        for _ in range(20)
    ]
    env["dump"].write_text(json.dumps(entries))


def test_hdr_and_explicit_user_options_remain(steam_env, monkeypatch):
    write_reports(steam_env, "PROTON_ENABLE_HDR=1 %command% -modded")
    game = steam.get_game_by_app_id("1245620")
    hw = HardwareProfile(GPUVendor.AMD, display_session="x11")
    from protontune import proton

    def build():
        return build_recommendation(game, make_context(hw, proton.scan_proton_versions()))

    assert build().combined_launch_string == ""
    monkeypatch.setattr(hardware, "detect_hdr_support", lambda: True)
    assert "PROTON_ENABLE_HDR=1" in build().combined_launch_string
    assert "DXVK_HDR=1" in build().combined_launch_string

    set_always_add("WINEDLLOVERRIDES=winmm=n,b obs-gamecapture %command% -modded")
    rec = build()
    assert "WINEDLLOVERRIDES=winmm=n,b" in rec.combined_launch_string
    assert "obs-gamecapture" in rec.combined_launch_string
    assert "-modded" in rec.combined_launch_string

    forced = "PROTON_ENABLE_WAYLAND=1 %command% --launcher-skip -modded"
    set_forced_options(game.app_id, forced)
    assert build().combined_launch_string == forced


def test_merge_keeps_existing_related_settings():
    existing = "PROTON_USE_WAYLAND=0 DXVK_HDR=0 %command% -DX12"
    proposed = "PROTON_ENABLE_WAYLAND=1 PROTON_ENABLE_HDR=1 DXVK_HDR=1 %command% --use-d3d11"
    assert merge_launch_options(existing, proposed) == existing


def test_index_persists_across_sessions_and_rebuilds(steam_env, monkeypatch):
    calls = []
    original = protondb._iter_json_entries

    def counted(path, flat):
        calls.append(path)
        yield from original(path, flat)

    monkeypatch.setattr(protondb, "_iter_json_entries", counted)
    first = protondb.load_reports_for_game("1245620")
    assert len(first) == 20
    assert protondb._index_path().is_file()

    protondb.clear_cache()
    assert protondb.load_reports_for_game("1245620") == first
    assert protondb.load_reports_for_game("999") == []
    assert len(calls) == 1

    protondb.clear_cache()
    protondb._index_path().write_bytes(b"damaged")
    assert protondb.load_reports_for_game("1245620") == first
    assert len(calls) == 2

    write_reports(steam_env, "-vulkan")
    protondb.clear_cache()
    assert protondb.load_reports_for_game("1245620")[0].launch_options == "-vulkan"
    assert len(calls) == 3

    assert protondb.delete_dump_file(steam_env["dump"])
    assert not protondb._index_path().exists()


def test_index_write_failure_falls_back_to_dump(steam_env, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(protondb, "write_index", fail)
    assert len(protondb.load_reports_for_game("1245620")) == 20
    assert len(protondb.load_reports_for_game("1091500")) == 20
    assert "disk full" in capsys.readouterr().out


def test_invalid_dump_does_not_replace_index(steam_env, capsys):
    protondb.load_reports_for_game("1245620")
    before = protondb._index_path().read_bytes()
    steam_env["dump"].write_text("[{")
    protondb.clear_cache()
    assert protondb.load_reports_for_game("1245620") == []
    assert "failed to read ProtonDB dump" in capsys.readouterr().out
    assert protondb._index_path().read_bytes() == before
    assert not list(steam_env["data"].glob(".protondb-index-*.tmp"))
