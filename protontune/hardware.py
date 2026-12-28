"""Hardware and system detection for ProtonTune."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from protontune.filtering import detect_display_session
from protontune.models import GPUVendor, HardwareProfile
from protontune.utils import clean_gpu_model, run_cmd


def detect_hardware() -> HardwareProfile:
    """Detect GPU vendor and model from the local system.

    Uses multiple strategies in order of reliability:
    1. nvidia-smi (Nvidia only)
    2. /proc/driver/nvidia/version (Nvidia fallback)
    3. lspci (any vendor)
    """
    gpu_vendor = _detect_gpu_vendor()
    gpu_model = _detect_gpu_model(gpu_vendor)
    gpu_model_clean = clean_gpu_model(gpu_model) if gpu_model else None

    return HardwareProfile(
        gpu_vendor=gpu_vendor,
        gpu_model=gpu_model,
        gpu_model_clean=gpu_model_clean,
        display_session=detect_display_session(),
    )


def _detect_gpu_vendor() -> GPUVendor:
    """Identify the GPU vendor by checking for vendor-specific indicators."""
    # Check for Nvidia
    if Path("/proc/driver/nvidia/version").exists():
        return GPUVendor.NVIDIA

    nvidia_smi = run_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    if nvidia_smi and not nvidia_smi.lower().startswith("nvidia-smi has failed") and "nvidia" in nvidia_smi.lower():
        return GPUVendor.NVIDIA

    # Check via lspci, considering only display controllers.
    lspci_out = run_cmd(["lspci"])
    if lspci_out:
        detected: list[GPUVendor] = []
        for line in lspci_out.splitlines():
            lower = line.lower()
            if not any(kind in lower for kind in (
                "vga compatible", "3d controller", "display controller"
            )):
                continue
            if "nvidia" in lower or "nouveau" in lower:
                detected.append(GPUVendor.NVIDIA)
            elif any(x in lower for x in ("amd", "advanced micro devices", "radeon", "ati ")):
                detected.append(GPUVendor.AMD)
            elif "intel" in lower:
                detected.append(GPUVendor.INTEL)
        if detected:
            # Prefer a discrete GPU on hybrid systems.
            for vendor in (GPUVendor.NVIDIA, GPUVendor.AMD, GPUVendor.INTEL):
                if vendor in detected:
                    return vendor

    # Check via DRI
    for render_node in Path("/dev/dri").glob("renderD*") if Path("/dev/dri").exists() else []:
        try:
            link = Path(f"/sys/class/drm/{render_node.name}/device/modalias")
            if link.exists():
                text = link.read_text().strip().lower()
                if "nvidia" in text or "10de" in text:
                    return GPUVendor.NVIDIA
                if "amd" in text or "1002" in text:
                    return GPUVendor.AMD
                if "intel" in text or "8086" in text:
                    return GPUVendor.INTEL
        except OSError:
            continue

    return GPUVendor.UNKNOWN


def _detect_gpu_model(gpu_vendor: GPUVendor) -> Optional[str]:
    """Attempt to identify the exact GPU model."""
    if gpu_vendor == GPUVendor.NVIDIA:
        model = run_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
        if model and not model.lower().startswith("nvidia-smi has failed"):
            return model.strip()

    # Fall back to lspci
    lspci_out = run_cmd(["lspci"])
    if lspci_out:
        fallback = None
        markers = {
            GPUVendor.NVIDIA: ("nvidia", "nouveau"),
            GPUVendor.AMD: ("amd", "advanced micro devices", "radeon", "ati "),
            GPUVendor.INTEL: ("intel",),
        }.get(gpu_vendor, ())
        for line in lspci_out.splitlines():
            lower = line.lower()
            if any(kind in lower for kind in (
                "vga compatible", "3d controller", "display controller"
            )):
                parts = line.split(":", 2)
                model = parts[2].strip() if len(parts) >= 3 else line.strip()
                if any(marker in lower for marker in markers):
                    return model
                if fallback is None:
                    fallback = model
        return fallback

    return None


class SteamCheckError(RuntimeError):
    """Raised when it is impossible to determine whether Steam is running."""


def is_steam_running() -> bool:
    """Check whether Steam is running; fail closed if the check fails."""
    import subprocess

    try:
        result = subprocess.run(
            ["pgrep", "-x", "steam|steamwebhelper|steam.exe"],
            capture_output=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        raise SteamCheckError(f"Could not check whether Steam is running: {e}") from e
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = result.stderr.decode(errors="replace").strip() if result.stderr else ""
    raise SteamCheckError(
        f"Could not check whether Steam is running (pgrep exited with "
        f"{result.returncode}){': ' + detail if detail else ''}"
    )


# ─── System-aware defaults ────────────────────────────────────────────────

def detect_distro() -> str:
    """Detect the Linux distribution name.

    Returns a lowercase identifier like 'cachyos', 'arch', 'fedora'.
    """
    os_release = Path("/etc/os-release")
    if not os_release.exists():
        return "unknown"

    try:
        text = os_release.read_text()
        for line in text.splitlines():
            if line.startswith("ID="):
                return line.split("=", 1)[1].strip().strip('"').lower()
    except OSError:
        pass

    return "unknown"


def detect_hdr_support() -> bool:
    """Check whether an HDR-capable display is connected.

    Checks:
    1. /sys/class/drm card capabilities for HDR metadata
    2. kscreen-doctor --json output for HDR
    """
    # Check DRM HDR capabilities
    drm_dir = Path("/sys/class/drm")
    if drm_dir.exists():
        for card in drm_dir.iterdir():
            if not card.name.startswith("card") or "-" in card.name:
                continue
            # Check for HDR output capability
            for connector in card.iterdir():
                if connector.name.startswith(card.name + "-") and connector.is_dir():
                    # Modern kernels expose 'Colorspace' or 'HDR_OUTPUT_METADATA'
                    edid = connector / "edid"
                    hdr_meta = connector / "HDR_OUTPUT_METADATA"
                    if hdr_meta.exists():
                        return True

    # Fallback: kscreen-doctor (KDE Plasma)
    kscreen = run_cmd(["kscreen-doctor", "--json"])
    if kscreen:
        import json
        try:
            data = json.loads(kscreen)
            for output in data.get("outputs", []):
                caps = output.get("capabilities", {})
                if caps.get("hdr") or output.get("hdr"):
                    return True
        except (json.JSONDecodeError, KeyError):
            pass

    return False


def system_defaults(hardware: HardwareProfile) -> dict[str, str]:
    """Return system-aware launch option defaults based on detected hardware and distro.

    These are always recommended regardless of community data.
    """
    defaults: dict[str, str] = {}

    # HDR
    if detect_hdr_support():
        defaults["PROTON_ENABLE_HDR"] = "1"
        defaults["DXVK_HDR"] = "1"

    return defaults


def preferred_proton(available: list) -> Optional[str]:
    """Return the preferred Proton internal name based on distro/hardware.

    E.g., CachyOS users should prefer proton-cachyos-slr if available.
    """

    distro = detect_distro()

    if distro == "cachyos":
        # CachyOS has its own optimised Proton build
        cachyos_proton = next(
            (p for p in available if "cachyos" in p.internal_name.lower()),
            None,
        )
        if cachyos_proton:
            return cachyos_proton.internal_name

    return None
