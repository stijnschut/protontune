"""Build the recommendation shared by the preview and apply screens."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from protontune.appinfo import read_appinfo
from protontune.exceptions import get_always_add, get_forced_options, get_forced_proton, is_excluded
from protontune.hardware import preferred_proton, system_defaults
from protontune.launch import merge_launch_options, parse_launch, tokenize, wrapper_name
from protontune.models import (
    GameRecommendation,
    HardwareProfile,
    ProtonDBReport,
    ProtonVersion,
    SteamGame,
)
from protontune.proton import resolve_proton
from protontune.protondb import load_reports_for_game
from protontune.scoring import score_recommendations
from protontune.settings import get_setting


@dataclass
class RecommendationContext:
    hardware: HardwareProfile
    protons: list[ProtonVersion]
    defaults: dict[str, str]
    preferred_proton: Optional[str]
    always_add: str
    min_reports: int
    confidence_threshold: float


def make_context(hardware: HardwareProfile, protons: list[ProtonVersion]) -> RecommendationContext:
    return RecommendationContext(
        hardware=hardware,
        protons=protons,
        defaults=system_defaults(hardware),
        preferred_proton=preferred_proton(protons),
        always_add=get_always_add().strip(),
        min_reports=get_setting("min_reports_for_recommendation", 3),
        confidence_threshold=get_setting("confidence_threshold", 0.3),
    )


def _installed_platform(install_path: Optional[str]) -> Optional[str]:
    """Infer the installed platform from executables near the game directory root."""
    if not install_path:
        return None
    root = Path(install_path)
    if not root.is_dir():
        return None

    linux = False
    windows = False
    visited = 0
    queue: list[tuple[Path, int]] = [(root, 0)]
    while queue and visited < 500:
        directory, depth = queue.pop(0)
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > 500:
                break
            try:
                if entry.is_dir():
                    if depth < 1 and not entry.is_symlink():
                        queue.append((entry, depth + 1))
                    continue
                if not entry.is_file():
                    continue
                suffix = entry.suffix.lower()
                if suffix == ".exe":
                    # Redistributable installers are also present in some Linux depots.
                    if not any(word in entry.name.lower() for word in (
                        "setup", "install", "redist", "crash", "unins"
                    )):
                        windows = True
                elif suffix in (".x86_64", ".x86", ".x64"):
                    linux = True
                elif not suffix and os.access(entry, os.X_OK):
                    with entry.open("rb") as f:
                        if f.read(4) == b"\x7fELF":
                            linux = True
            except OSError:
                continue
    if linux and not windows:
        return "linux"
    if windows and not linux:
        return "windows"
    if linux and windows:
        return "mixed"
    return None


def is_native_linux(game: SteamGame, reports: Optional[list[ProtonDBReport]] = None) -> bool:
    """Determine whether Steam is likely to run this game as a native Linux game."""
    info = read_appinfo(Path(game.steam_path), game.app_id)
    common = info.get("common", {})
    oslist = common.get("oslist", "") if isinstance(common, dict) else ""
    platforms = {p.strip().lower() for p in str(oslist).split(",") if p.strip()}

    installed = _installed_platform(game.install_path)
    if platforms:
        if "linux" not in platforms:
            return False
        if platforms == {"linux"}:
            return True
        # A cross-platform game may have its Windows version installed.
        if installed == "windows":
            return False
        return True

    if installed == "linux":
        return True
    if installed == "windows":
        return False

    if reports:
        native = sum(1 for r in reports if str(r.variant or "").lower() == "native")
        if native and native * 2 > len(reports):
            return True
    return False


def _skip(game: SteamGame, reason: str) -> GameRecommendation:
    return GameRecommendation(
        game=game,
        proton_version=None,
        launch_options=[],
        combined_launch_string="",
        total_reports_scored=0,
        score_confidence=0.0,
        fallback_version=False,
        preserve_launch_options=True,
        skip_reason=reason,
    )


def _personal_additions(text: str) -> str:
    """Interpret personal additions as prefix options unless they specify %command%."""
    tokens = tokenize(text)
    if any(t.lower() == "%command%" for t in tokens):
        return text
    parsed = parse_launch(text, report=True)
    parsed.has_command = True
    return parsed.render()


def build_recommendation(game: SteamGame, context: RecommendationContext) -> GameRecommendation:
    """Return the complete recommendation, including system and user preferences."""
    if is_excluded(game.app_id):
        return _skip(game, "Excluded by user")

    forced_opts = get_forced_options(game.app_id)
    forced_proton = get_forced_proton(game.app_id)

    forced_version = None
    if forced_proton:
        forced_version = resolve_proton(context.protons, forced_proton)
        if forced_version is None:
            return _skip(
                game,
                f"Forced Proton '{forced_proton}' does not match an installed Proton build",
            )

    reports = load_reports_for_game(game.app_id)
    if not forced_version and is_native_linux(game, reports):
        return _skip(game, "Native Linux game; unchanged unless a Proton version is forced")

    if forced_version and forced_opts is None:
        result = _skip(game, "")
        result.skip_reason = None
        result.proton_version = forced_version
        result.forced = True
        return result

    rec: Optional[GameRecommendation] = None
    if len(reports) >= context.min_reports:
        rec = score_recommendations(game, reports, context.hardware, context.protons)
        if rec and rec.score_confidence < context.confidence_threshold:
            if forced_opts is None:
                skipped = _skip(
                    game,
                    f"Low confidence ({rec.score_confidence:.0%}); "
                    f"minimum is {context.confidence_threshold:.0%}",
                )
                return skipped
            rec = None

    if forced_opts is not None:
        if forced_version:
            proton = forced_version
        else:
            proton = rec.proton_version if rec else None
            if context.preferred_proton:
                proton = next(
                    (p for p in context.protons if p.internal_name == context.preferred_proton),
                    proton,
                )
        try:
            parsed = parse_launch(forced_opts)
        except ValueError as e:
            return _skip(game, str(e))
        # Forced options are an explicit user choice; remove duplicate assignments
        # only when the string uses %command%.
        launch = parsed.render() if parsed.has_command else forced_opts
        result = _skip(game, "")
        result.skip_reason = None
        result.preserve_launch_options = False
        result.proton_version = proton
        result.combined_launch_string = launch
        result.forced = True
        if rec:
            result.total_reports_scored = rec.total_reports_scored
            result.score_confidence = rec.score_confidence
        return result

    if rec is None:
        return _skip(game, "Insufficient ProtonDB data")

    if context.preferred_proton:
        preferred = next(
            (p for p in context.protons if p.internal_name == context.preferred_proton),
            None,
        )
        if preferred:
            rec.proton_version = preferred

    launch_options = parse_launch(rec.combined_launch_string)
    for key, value in context.defaults.items():
        launch_options.env[key] = value
    combined = launch_options.render()

    if context.always_add:
        try:
            additions = _personal_additions(context.always_add)
            combined = merge_launch_options(combined, additions, prefer_proposed=True)
        except ValueError as e:
            return _skip(game, f"Invalid personal always-add options: {e}")

    # Keep GameMode closest to the game, after other wrappers.
    final = parse_launch(combined)
    game_mode = [
        w for w in final.wrappers
        if wrapper_name(tokenize(w)[0]) == "gamemoderun"
    ]
    if game_mode and len(final.wrappers) > 1:
        final.wrappers = [w for w in final.wrappers if w not in game_mode] + game_mode
        combined = final.render()

    rec.combined_launch_string = combined
    return rec
