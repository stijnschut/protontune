"""Launch option scoring engine for ProtonTune.

Scores individual launch options from ProtonDB reports using a
frequency-based model. Only options that appear in a meaningful
percentage of reports are included. Gamemoderun is appended when it is installed.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from protontune.filtering import (
    automatic_arg_allowed,
    automatic_env_allowed,
    is_shell_report,
    renderer_argument,
)
from protontune.launch import (
    LaunchOptions,
    argument_units,
    parse_launch,
    tokenize,
    unquote,
    wrapper_name,
)
from protontune.models import (
    CONFLICT_GROUPS,
    GameRecommendation,
    GPUVendor,
    HardwareProfile,
    ProtonDBReport,
    ProtonVersion,
    ScoredOption,
    SteamGame,
)
from protontune.proton import _sort_key_version, find_closest_proton
from protontune.utils import find_executable

# Minimum frequency threshold: an option must appear in at least this
# fraction of high-quality reports to be included.
_MIN_FREQUENCY = 0.15  # 15%
_MIN_OPTION_REPORTS = 2

# Options that are merely cosmetic/monitoring, not game-fixing.
# Filtered out even if they score highly.
_COSMETIC_PREFIXES: set[str] = {
    "MANGOHUD",
    "MANGO_HUD",
    "MANGOHUD_CONFIG",
    "MANGOHUD_CONFIGFILE",
    "OBS_VKCAPTURE",
    "ENABLE_VKBASALT",
    "ENABLE_VKSUMI",
    "VKBASALT_CONFIG_FILE",
    "GAMEMODERUNEXEC",
}

# Option prefixes that are hardware-specific, user-specific, or otherwise
# noisy. These are filtered out because they don't generalise.
_NOISE_PREFIXES: set[str] = {
    # GPU / driver paths
    "DXVK_FILTER_DEVICE_NAME", "VK_ICD_FILENAMES", "VK_DRIVER_FILES",
    "VK_LOADER_DRIVERS_SELECT", "VK_LOADER_LAYERS_ENABLE",
    "AMD_VULKAN_ICD", "RADV_PERFTEST", "RADV_DEBUG",
    "RADV_FORCE_PSTATE_PEAK", "RADV_GFX12_HIZ_WA",
    "RADV_ABSOLUTE_DEPTH_BIAS", "RADV_NO_DYNAMIC_BOUNDS",
    "MESA_LOADER_DRIVER_OVERRIDE", "MESA_VK_WSI_PRESENT_MODE",
    "MESA_VK_DEVICE_SELECT", "MESA_GLTHREAD", "MESA_GLSL_CACHE_DISABLE",
    "MESA_SHADER_CACHE_MAX_SIZE", "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE",
    "DRI_PRIME", "DISABLE_VK_LAYER",
    # Nvidia low-level
    "__GL_SHADER_DISK_CACHE", "__GL_SHADER_DISK_CACHE_SKIP_CLEANUP",
    "__GL_SHADER_DISK_CACHE_SIZE", "__GL_SHADER_DISK_CACHE_PATH",
    "__GL_THREADED_OPTIMIZATIONS", "__GLX_VENDOR_LIBRARY_NAME",
    "__NV_PRIME_RENDER_OFFLOAD", "__VK_LAYER_NV_OPTIMUS",
    "__GL_GSYNC_ALLOWED", "__GL_SYNC_TO_VBLANK", "__GL_MAXFRAMESALLOWED",
    "NVPRESENT_ENABLE_SMOOTH_MOTION",
    # Library preloading
    "LD_PRELOAD", "LD_BIND_NOW",
    # Vulkan layers
    "VK_INSTANCE_LAYERS", "VK_LAYER_PATH",
    "DISABLE_VK_LAYER_VALVE_STEAM_FOSSILIZE",
    "DISABLE_VK_LAYER_VALVE_STEAM_OVERLAY",
    # Steam Deck specific
    "STEAMDECK", "GAMESCOPE_FRAME_DURATION", "ENABLE_GAMESCOPE_WSI",
    # Display environment
    "WAYLAND_DISPLAY", "DISPLAY", "AQ_NO_MODIFIERS", "XCURSOR_SIZE",
    # Audio
    "PULSE_LATENCY_MSEC", "PIPEWIRE_LATENCY", "WINEPULSE_FAST_POLLING",
    "WINEALSAOUTPUT", "SDL_AUDIO_DRIVER", "SDL_AUDIODRIVER", "SDLAUDIODRIVER",
    # SDL video
    "SDL_VIDEO_DRIVER", "SDL_VIDEODRIVER", "SDLVIDEODRIVER",
    "SDL_VIDEO_WAYLAND_ALLOW_LIBDECOR", "SDL_VIDEO_WAYLAND_SCALE_TO_DISPLAY",
    "SDL_VIDEO_WAYLAND_MODE_SCALING", "SDL_VIDEO_WAYLAND_ALLOW_TEARING",
    "SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS", "SDL_MOUSE_RELATIVE_MODE_WARP",
    "SDL_IM_MODULE", "SDL_GAMECONTROLLER_ALLOW_BACKGROUND_INPUT",
    # Keyboard / locale
    "XKB_DEFAULT_LAYOUT", "XKB_DEFAULT_OPTIONS", "XKBLAYOUT",
    "QT_IM_MODULE", "XMODIFIERS", "LANG", "HOST_LC_ALL", "XDG_SESSION_TYPE",
    # Memory / CPU limits
    "MAXMEM", "MAXVRAM", "WINE_CPU_TOPOLOGY", "GAMEID",
    # Game-specific environment paths
    "WINEPREFIX", "PROTONPATH", "STEAMAPPID", "STEAMGAMEID",
    "STEAMOVERLAYGAMEID", "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "STEAM_COMPAT_DATA_PATH", "PROTONPREFIX", "UNSET",
    # Debug — not needed in final config
    "PROTON_LOG", "PROTON_DUMP_DEBUG_COMMANDS",
    # Frame rate limits — personal preference
    "DXVK_FRAME_RATE", "VKD3D_FRAME_RATE", "FPS_LIMIT",
    # Path/manual overrides that don't generalise
    "DXVK_CONFIG", "VKD3D_FILTER_DEVICE_NAME", "NODEVICE_SELECT",
    "FORCE_VK_VENDOR", "CL_FORCEPRELOAD", "VBLANK_MODE",
    "PROTON_WAYLAND_MONITOR", "PYROVEIL", "PYROVEIL_CONFIG",
    "PSOCOMPILEMODE", "VK_KHR_PRESENT_ID", "VK_KHR_PRESENT_WAIT",
    "DXVK_USE_PIPECOMPILER", "DXVK_PRESENT_MODE",
    "PROTON_OPTISCALER_NAME", "DXVK_NVAPI_DRS_SETTINGS",
    "PROTON_DLSS_INDICATOR", "PROTON_NVIDIA_LIBS", "PROTON_HIDE_INTEL_GPU",
    "PROTON_CONFIG", "DXVK_NVAPI_ALLOW_OTHER_DRIVERS", "DXVK_ENABLE_NVAPI",
    "PROTON_DISABLE_NVAPI", "PROTON_FORCE_LARGE_ADDRESS_AWARE",
    "WINE_LARGE_ADDRESS_AWARE", "GRAPHICSADAPTER", "SOUND", "CULTURE",
    "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", "MALLOC",
    "VKD3D_SHADER_MODEL", "PROTON_DXVK_LOWLATENCY",
    "PROTON_LOCAL_SHADER_CACHE", "PROTON_ENABLED_HDR",
    "PROTON_HIDE_NVIDIA_GPU", "PROTON_FORCE_NVAPI",
    "PROTON_USE_EAC_LINUX", "PROTON_NO_D3D11",
    "FSR4_WATERMARK", "DXVK_NUM_THREADS",
    "WINE_FULLSCREEN_INTEGER_SCALING", "PROTON_FSR4_RDNA3_UPGRADE",
    "WINENTSYNC", "PROTON_FSR_UPGRADE", "ENABLE_LAYER_MESA_ANTI_LAG",
    "PROTON_XESS_UPGRADE", "PROTON_USER_OPTISCALER", "PROTON_USE_OPTISCALER",
    "PROTON_USE_D9VK", "PROTON_USE_WOW64", "PROTON_NO_STEAMINPUT",
    "PROTON_USE_WIN10", "PROTON_NO_WM_DECORATION", "PROTON_NVAPI_VKREFLEX",
    "INTEL_DEBUG", "VKD3D_FEATURE_LEVEL", "PROTON_FSR4_UPGRADE",
    "PROTON_DLSS_UPGRADE", "PROTON_ENABLE_NGX_UPDATER",
    "VKD3D_DISABLE_EXTENSIONS", "LOW_LATENCY_LAYER",
    "LOW_LATENCY_LAYER_REFLEX", "LOW_LATENCY_LAYER_SPOOF_NVIDIA",
    "WAYLANDDRV_PRIMARY_MONITOR", "WAYLANDDRV_RAWINPUT",
    "PROTON_PRIORITY_HIGH", "PROTON_NO_NTSYNC", "STEAM_RUNTIME",
    "ENABLE_HDR_WSI", "PROTON_ENABLE_HIDRAW",
    "WINE_FULLSCREEN_FSR_STRENGTH",
    "PROTON_PREFER_SDL",
    "PROTON_USE_WINED3D",
}



def _weight(report: ProtonDBReport, reference: Optional[datetime]) -> float:
    """Give recent reports more influence, with a one-year half-life."""
    if reference is None:
        return 1.0
    date = report.reported_at
    if not date or date == datetime.min:
        return 0.5
    age_days = max(0.0, (reference - date).total_seconds() / 86400.0)
    return max(0.1, 0.5 ** (age_days / 365.0))


def _reference_date(reports: list[ProtonDBReport]) -> Optional[datetime]:
    dates = [
        r.reported_at for r in reports
        if isinstance(r.reported_at, datetime) and r.reported_at != datetime.min
    ]
    return max(dates) if dates else None


def gpu_allowed(key: str, value: str, hardware: HardwareProfile) -> bool:
    """Check whether an environment variable is suitable for the detected GPU."""
    k = key.upper()
    v = unquote(value).lower()
    required: Optional[GPUVendor] = None

    if (
        any(part in k for part in ("NVAPI", "NVIDIA", "DLSS", "NGX"))
        or k.startswith(("__NV_", "__GL_", "__GLX_", "NVPRESENT_", "NV_"))
    ):
        required = GPUVendor.NVIDIA
    elif k.startswith(("RADV_", "AMD_", "AMDVLK_", "R600_", "SI_")) or "RDNA" in k:
        required = GPUVendor.AMD
    elif k.startswith(("INTEL_", "ANV_", "IGC_")):
        required = GPUVendor.INTEL

    if k in ("__GLX_VENDOR_LIBRARY_NAME", "MESA_LOADER_DRIVER_OVERRIDE", "FORCE_VK_VENDOR"):
        if "nvidia" in v:
            required = GPUVendor.NVIDIA
        elif any(x in v for x in ("radeon", "radv", "amd")):
            required = GPUVendor.AMD
        elif any(x in v for x in ("iris", "intel", "anv", "crocus")):
            required = GPUVendor.INTEL

    return required is None or hardware.gpu_vendor == required


# Only recommend installed wrappers that provide a general compatibility runtime.
# Personal recording, overlay, display, and tuning wrappers remain user choices.
_AUTOMATIC_WRAPPERS = {"steam-run", "steam-runtime"}


def _wrapper_allowed(wrapper: str, hardware: HardwareProfile) -> bool:
    name = wrapper_name(tokenize(wrapper)[0])
    return name in _AUTOMATIC_WRAPPERS and bool(find_executable(name))


def quote_value(value: str) -> str:
    """Quote an environment value when the shell would otherwise split it."""
    if value and re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", value):
        return value
    return '"' + re.sub(r'(["\\$`])', r'\\\1', value) + '"'


def score_recommendations(
    game: SteamGame,
    reports: list[ProtonDBReport],
    hardware: HardwareProfile,
    available_proton: list[ProtonVersion],
) -> Optional[GameRecommendation]:
    """Score launch options for a single game and produce a recommendation."""
    if not reports:
        return None

    high_quality_reports = [
        r for r in reports
        if r.rating and str(r.rating).lower() in ("platinum", "gold")
    ]
    if not high_quality_reports:
        high_quality_reports = reports

    total = len(high_quality_reports)
    reference = _reference_date(reports)
    total_weight = 0.0

    # (kind, key) -> value -> [weighted count, report count]
    freq: dict[tuple[str, str], dict[str, list[float]]] = {}

    def count(kind: str, key: str, value: str, weight: float) -> None:
        values = freq.setdefault((kind, key), {})
        entry = values.setdefault(value, [0.0, 0])
        entry[0] += weight
        entry[1] += 1

    for report in high_quality_reports:
        weight = _weight(report, reference)
        total_weight += weight
        try:
            text = report.launch_options if isinstance(report.launch_options, str) else None
            if text and is_shell_report(text):
                continue
            parsed = parse_launch(text, report=True)
        except ValueError:
            continue

        for key, raw_value in parsed.env.items():
            value = unquote(raw_value)
            if (
                gpu_allowed(key, raw_value, hardware)
                and automatic_env_allowed(key, value, hardware)
            ):
                count("env", key, value, weight)

        seen_wrappers: set[str] = set()
        for wrapper in parsed.wrappers:
            name = wrapper_name(tokenize(wrapper)[0])
            if name not in seen_wrappers and _wrapper_allowed(wrapper, hardware):
                seen_wrappers.add(name)
                count("wrapper", name, wrapper, weight)

        seen_args: set[str] = set()
        for unit in argument_units(parsed.args):
            arg = " ".join(unit)
            if not automatic_arg_allowed(arg, hardware):
                continue
            arg = arg.lower()
            flag = arg.split("=", 1)[0]
            key = flag if flag.startswith(("-", "+")) else arg
            if key not in seen_args:
                seen_args.add(key)
                count("arg", key, arg, weight)

    # Choose one value per environment variable, wrapper, or argument.
    scored: list[ScoredOption] = []
    for (kind, key), values in freq.items():
        candidates = [
            ScoredOption(
                key=key,
                value=value,
                score=weighted / total_weight if total_weight else 0.0,
                source_report_count=int(number),
                kind=kind,
            )
            for value, (weighted, number) in values.items()
        ]
        best = max(candidates, key=lambda o: (o.score, o.source_report_count))
        # Require support both in the weighted score and across all reports,
        # so a handful of recent reports cannot dominate.
        if (
            best.score >= _MIN_FREQUENCY
            and best.source_report_count >= _MIN_OPTION_REPORTS
            and best.source_report_count / total >= _MIN_FREQUENCY / 2
        ):
            scored.append(best)

    scored = [
        o for o in scored
        if o.kind != "env" or (
            (not _is_noise(o) or o.key.upper() in _DISPLAY_ENV)
            and not _is_cosmetic(o)
        )
    ]
    scored.sort(key=lambda o: o.score, reverse=True)
    scored = _resolve_conflicts(scored)

    most_reported = _most_reported_proton(reports)
    proton_version = _recommend_proton(available_proton, most_reported)
    return GameRecommendation(
        game=game,
        proton_version=proton_version,
        launch_options=scored,
        combined_launch_string=_combine_launch_options(scored),
        total_reports_scored=total,
        score_confidence=min(1.0, total / 50.0),
        fallback_version=(
            proton_version is not None
            and most_reported is not None
            and not _matches_proton(proton_version, most_reported)
        ),
    )


def _parse_launch_options(options_str: Optional[str]) -> dict[str, str]:
    """Parse a launch options string into a dict of environment assignments."""
    try:
        parsed = parse_launch(options_str, report=True)
    except ValueError:
        return {}
    return {key: unquote(value) for key, value in parsed.env.items()}


def _resolve_conflicts(options: list[ScoredOption]) -> list[ScoredOption]:
    removed: set[int] = set()

    groups = [
        [o for o in options if o.kind == "env" and o.key in group]
        for group in CONFLICT_GROUPS
    ]
    groups.append([
        o for o in options if o.kind == "arg" and renderer_argument(o.key)
    ])

    for group_options in groups:
        if len(group_options) <= 1:
            continue
        best = max(group_options, key=lambda o: o.score)
        for option in group_options:
            if option is not best:
                removed.add(id(option))

    return [option for option in options if id(option) not in removed]


_DISPLAY_ENV = {"SDL_VIDEODRIVER", "SDL_VIDEO_DRIVER", "GDK_BACKEND"}


def _is_noise(option: ScoredOption) -> bool:
    return option.key.upper() in _NOISE_PREFIXES


def _is_cosmetic(option: ScoredOption) -> bool:
    return option.key.upper() in _COSMETIC_PREFIXES


def _combine_launch_options(options: list[ScoredOption]) -> str:
    """Combine scored options into a launch options string."""
    launch = LaunchOptions()
    for option in options:
        if option.kind == "wrapper":
            launch.wrappers.append(option.value)
        elif option.kind == "arg":
            launch.args.extend(tokenize(option.value))
        else:
            launch.env[option.key] = quote_value(option.value)
    if find_executable("gamemoderun"):
        launch.wrappers.append("gamemoderun")
    return launch.render()


def _latest(available: list[ProtonVersion]) -> Optional[ProtonVersion]:
    if not available:
        return None
    official = [v for v in available if not v.is_custom]
    pool = official or available
    return max(pool, key=_sort_key_version)


def _normalize_proton(value: str) -> Optional[str]:
    """Normalize a reported Proton version; return None for unspecified values."""
    text = value.strip()
    lower = text.lower()
    if lower in ("", "unknown", "default", "none", "null", "n/a", "native",
                 "official", "notlisted", "not listed", "latest"):
        return None
    if lower in ("experimental", "proton experimental", "proton - experimental",
                 "proton_experimental"):
        return "Proton Experimental"
    if lower in ("hotfix", "proton hotfix", "proton - hotfix", "proton_hotfix"):
        return "Proton Hotfix"

    match = re.fullmatch(
        r"(?:proton[ _-]*)?(\d+)(?:\.(\d+))?(?:[.-]\d+[a-z0-9]*)*",
        lower,
    )
    if match and not lower.startswith(("ge", "proton-ge")):
        major, minor = match.group(1), match.group(2)
        if lower.startswith("proton_") and minor is None and len(major) > 2:
            # Internal identifiers such as proton_63 are uncommon in reports.
            return text
        return f"Proton {int(major)}.{int(minor or 0)}"
    return text


def _is_ge(version: ProtonVersion) -> bool:
    name = f"{version.name} {version.internal_name}".lower()
    return "ge-proton" in name or "proton-ge" in name or "proton_ge" in name


def _matches_proton(version: ProtonVersion, target: str) -> bool:
    if target == "__ge__":
        return _is_ge(version)
    names = {version.name.lower(), version.internal_name.lower()}
    if target.lower() in names:
        return True
    if not version.is_custom:
        normalized = _normalize_proton(version.name)
        return normalized is not None and normalized.lower() == target.lower()
    return False


def _recommend_proton(
    available: list[ProtonVersion],
    most_reported: Optional[str],
) -> Optional[ProtonVersion]:
    if not available:
        return None
    if most_reported == "__ge__":
        ge = [v for v in available if _is_ge(v)]
        if ge:
            return max(ge, key=_sort_key_version)
        return _latest(available)
    if most_reported:
        for version in available:
            if _matches_proton(version, most_reported):
                return version
        return find_closest_proton(available, most_reported)
    return _latest(available)


def _most_reported_proton(reports: list[ProtonDBReport]) -> Optional[str]:
    """Choose the Proton version or variant supported by the most reports."""
    good = [
        r for r in reports
        if r.rating and str(r.rating).lower() in ("platinum", "gold")
    ]
    if not good:
        good = reports
    reference = _reference_date(reports)
    counts: dict[str, float] = {}

    for report in good:
        variant = str(report.variant or "").strip().lower()
        if variant == "native":
            continue
        weight = _weight(report, reference)
        value = report.proton_build or report.proton_version
        normalized = _normalize_proton(str(value)) if value else None
        lower = (normalized or "").lower()

        choice: Optional[str] = None
        if variant == "experimental" or normalized == "Proton Experimental":
            choice = "Proton Experimental"
        elif variant == "ge" or re.search(r"(?:^|[-_ ])ge(?:$|[-_ ])", lower):
            # Individual GE builds are released frequently; combine their support.
            choice = "__ge__"
        elif normalized:
            choice = normalized
        elif variant == "official" or str(value or "").strip().lower() == "default":
            choice = "__official__"
        elif variant == "hotfix":
            choice = "Proton Hotfix"

        if choice:
            counts[choice] = counts.get(choice, 0.0) + weight

    if not counts:
        return None
    best = max(counts, key=counts.get)
    return None if best == "__official__" else best
