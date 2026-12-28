"""Select community-reported options suitable for automatic recommendations."""

from __future__ import annotations

import os
import re
from typing import Optional

from protontune.launch import RENDERER_ARGS, tokenize, unquote
from protontune.models import GPUVendor, HardwareProfile


def detect_display_session() -> Optional[str]:
    """Return the current display server, or None when it cannot be detected."""
    session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    if session in ("wayland", "x11"):
        return session
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return None


# Compatibility settings that can be applied without additional user setup.
_COMPATIBILITY_ENV = {
    "PROTON_NO_ESYNC", "PROTON_NO_FSYNC", "PROTON_NO_NTSYNC",
    "PROTON_USE_NTSYNC", "PROTON_ENABLE_NTSYNC",
    "PROTON_USE_ESYNC", "PROTON_USE_FSYNC",
    "PROTON_USE_WINED3D", "PROTON_USE_WINED3D11",
    "PROTON_USE_DXVK", "PROTON_USE_VKD3D",
    "PROTON_ENABLE_NVAPI", "PROTON_USE_EAC_LINUX",
    "PROTON_VKD3D_HEAP", "PROTON_FORCE_LARGE_ADDRESS_AWARE",
    "PROTON_USE_WOW64", "PROTON_SET_GAME_DRIVE",
    "PROTON_FORCE_D3D11", "PROTON_NO_D3D10", "PROTON_NO_D3D12",
    "DXVK_ASYNC", "DXVK_STATE_CACHE", "OPENSSL_IA32CAP",
    "STAGING_SHARED_MEMORY", "GST_PLUGIN_FEATURE_RANK",
    "WINE_DO_NOT_CREATE_DXGI_DEVICE_MANAGER",
    "STEAM_COMPAT_RUNTIME_SDL2", "STEAM_COMPAT_RUNTIME_SDL3",
}

# DLLs commonly replaced to fix audio, video, fonts, or runtime compatibility.
# Proxy DLLs used by mod loaders (winmm, version, dinput8, winhttp, dxgi) are
# intentionally absent.
_COMPATIBILITY_DLL = re.compile(
    r"(?:xaudio2_\d+|x3daudio\d*_\d+|xapofx\d*_\d+|"
    r"d3dcompiler_\d+|d3dx9(?:_\d+)?|d3dx10(?:_\d+)?|d3dx11(?:_\d+)?|"
    r"d3d8|d3d9|d3d10(?:_1)?|d3d11|d3d12|ddraw|"
    r"quartz|devenum|wmvcore|qasf|winegstreamer|mf|mfplat|mfreadwrite|mfplay|"
    r"msvcp\d+|msvcr\d+|msvcrt|ucrtbase|vcruntime\d+(?:_1)?|"
    r"openal32|dwrite|xinput\d+_\d+|xinput9_1_0|dsound|msacm32|iyuv_32)"
)

_ENABLED = {"1", "true", "yes", "on"}
_DISABLED = {"0", "false", "no", "off"}


def _dll_overrides_allowed(value: str) -> bool:
    if not value.strip():
        return False
    for part in value.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            return False
        names, mode = part.split("=", 1)
        if mode.strip().lower() not in ("", "n", "b", "d", "n,b", "b,n"):
            return False
        for name in names.split(","):
            name = name.strip().lower()
            if name.endswith(".dll"):
                name = name[:-4]
            if not _COMPATIBILITY_DLL.fullmatch(name):
                return False
    return True


def automatic_env_allowed(key: str, value: str, hardware: HardwareProfile) -> bool:
    k = key.upper()
    v = value.strip().lower()

    # HDR is controlled exclusively by the detected display capabilities.
    if "HDR" in k:
        return False

    session = hardware.display_session or detect_display_session()
    if k in ("PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND"):
        if v in _ENABLED:
            return session == "wayland"
        if v in _DISABLED:
            return session in ("wayland", "x11")
        return False
    if k in ("SDL_VIDEODRIVER", "SDL_VIDEO_DRIVER", "GDK_BACKEND"):
        return (v == "wayland" and session == "wayland") or (
            v == "x11" and session == "x11"
        )

    if k == "WINEDLLOVERRIDES":
        return _dll_overrides_allowed(value)

    if k == "VKD3D_CONFIG":
        # Well-supported rendering workarounds; exclude experimental features.
        parts = [p.strip() for p in v.split(",")]
        return bool(parts) and all(
            p in {"dxr", "dxr11", "dxr12", "nodxr", "descriptor_heap",
                  "no_upload_hvv", "single_queue"}
            for p in parts
        )

    if k not in _COMPATIBILITY_ENV:
        return False
    if not value or re.search(r"[$`;&|<>\n]", value):
        return False
    return True


_RENDERERS = {
    "dx8", "dx9", "dx10", "dx11", "dx12",
    "d3d8", "d3d9", "d3d10", "d3d11", "d3d12",
    "vulkan", "opengl",
    "force-d3d9", "force-d3d11", "force-d3d12", "force-vulkan",
    "force-glcore", "force-opengl", "force-gl", "forcevulkan",
    "use-d3d11", "use-d3d12", "use-dx11", "use-dx12", "use-vulkan",
    "directx11", "directx12",
}

_COMPATIBILITY_ARGS = {
    "enable-avpro-in-proton", "enable-hw-video-decoding",
    "waitforpreload", "ignorepipelinecache", "in-process-gpu",
    "framefix", "framefixunbounded", "nomemrestrict",
    "64bit", "32bit", "force-64bit", "force-32bit",
    "winedetectionenabled:false",
}


def renderer_argument(arg: str) -> bool:
    return unquote(arg).lower().lstrip("-+/") in _RENDERERS or arg.lower() in RENDERER_ARGS


def automatic_arg_allowed(arg: str, hardware: HardwareProfile) -> bool:
    value = unquote(arg)
    if not value.startswith(("-", "+", "/")):
        return False
    name = value.lstrip("-+/").lower()
    if name in _RENDERERS or name in _COMPATIBILITY_ARGS:
        return True
    if name in ("gldevice:vulkan", "gldevice:opengl", "gldevice:d3d11"):
        return True
    if name == "disable-amd-stutter-workaround":
        return hardware.gpu_vendor == GPUVendor.AMD
    return False


def is_shell_report(text: str) -> bool:
    """Ignore reports that run shell programs instead of simple launch options."""
    if "$(" in text or "`" in text:
        return True
    try:
        tokens = tokenize(text)
    except ValueError:
        return True
    for token in tokens:
        if token in ("&", "&&", "|", "||", ";", "<", ">", ">>", "<<<", "--eval"):
            return True
        if token.lower() in ("eval", "sed", "bash", "sh", "pkill"):
            return True
        if "%command%" in token.lower() and token.lower() != "%command%":
            return True
    return False
