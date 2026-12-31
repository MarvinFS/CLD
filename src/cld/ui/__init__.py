"""CLD UI components."""

import importlib
import sys
from pathlib import Path

from cld.runtime import is_frozen as _is_frozen


def get_app_icon_path() -> Path:
    """Get path to cld_icon.png for all UI components.

    Returns:
        Path to cld_icon.png in project root (source) or _internal (frozen exe).
    """
    if _is_frozen():
        exe_dir = Path(sys.executable).parent
        # Nuitka: file next to exe
        nuitka_path = exe_dir / "cld_icon.png"
        if nuitka_path.exists():
            return nuitka_path
        # PyInstaller: in _internal/
        return exe_dir / "_internal" / "cld_icon.png"
    return Path(__file__).resolve().parents[3] / "cld_icon.png"


_LAZY_EXPORTS = {
    "STTOverlay": ("cld.ui.overlay", "STTOverlay"),
    "HardwareInfo": ("cld.ui.hardware", "HardwareInfo"),
    "detect_hardware": ("cld.ui.hardware", "detect_hardware"),
    "get_available_models": ("cld.ui.hardware", "get_available_models"),
    "KeyScanner": ("cld.ui.key_scanner", "KeyScanner"),
    "KeyCapture": ("cld.ui.key_scanner", "KeyCapture"),
    "scan_key": ("cld.ui.key_scanner", "scan_key"),
    "SettingsPopup": ("cld.ui.settings_popup", "SettingsPopup"),
    "SettingsDialog": ("cld.ui.settings_dialog", "SettingsDialog"),
    "show_settings": ("cld.ui.settings_dialog", "show_settings"),
    "TrayIcon": ("cld.ui.tray", "TrayIcon"),
    "is_tray_available": ("cld.ui.tray", "is_tray_available"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    mod = importlib.import_module(module_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


__all__ = [
    "STTOverlay",
    "HardwareInfo",
    "detect_hardware",
    "get_available_models",
    "KeyScanner",
    "KeyCapture",
    "scan_key",
    "SettingsPopup",
    "SettingsDialog",
    "show_settings",
    "TrayIcon",
    "is_tray_available",
    "get_app_icon_path",
]
