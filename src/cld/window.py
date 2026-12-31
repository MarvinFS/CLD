"""Windows window focus tracking and restoration."""

import ctypes
from ctypes import wintypes
import logging
from dataclasses import dataclass
from typing import Optional

_logger = logging.getLogger(__name__)

# Window class names that should be excluded from capture
# (desktop/shell windows that can't accept text, or our own overlay)
_EXCLUDED_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "TkTopLevel"}


def _user32():
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    return user32


@dataclass
class WindowInfo:
    """Information about a captured window."""

    window_id: str
    platform: str = "Windows"
    app_name: Optional[str] = None


def _get_window_class(hwnd: int) -> Optional[str]:
    """Get the window class name."""
    try:
        user32 = _user32()
        buffer = ctypes.create_unicode_buffer(256)
        length = user32.GetClassNameW(hwnd, buffer, 256)
        if length > 0:
            return buffer.value
    except Exception:
        _logger.debug("GetClassNameW failed for hwnd=%s", hwnd, exc_info=True)
    return None


def _is_excluded_window(hwnd: int) -> bool:
    """Check if the window should be excluded from capture."""
    class_name = _get_window_class(hwnd)
    if class_name in _EXCLUDED_CLASSES:
        _logger.debug("Window class '%s' is excluded from capture", class_name)
        return True
    return False


def get_active_window() -> Optional[WindowInfo]:
    """Capture the currently active window.

    Returns:
        WindowInfo with the window handle, or None if desktop/shell is active.
    """
    try:
        user32 = _user32()
        hwnd = user32.GetForegroundWindow()
        if hwnd:
            # Don't capture excluded windows (desktop, shell, or our overlay)
            if _is_excluded_window(hwnd):
                _logger.debug("Excluded window active, returning None")
                return None
            return WindowInfo(window_id=str(hwnd))
    except Exception:
        _logger.debug("Failed to capture active window", exc_info=True)
    return None


def restore_focus(window_info: Optional[WindowInfo]) -> bool:
    """Restore focus to a previously captured window.

    Args:
        window_info: The window information from get_active_window().

    Returns:
        True if focus was restored, False otherwise.
    """
    if window_info is None or not window_info.window_id:
        return False

    try:
        hwnd = int(window_info.window_id)
        return _set_foreground(hwnd)
    except (ValueError, TypeError):
        return False


def _set_foreground(hwnd: int) -> bool:
    """Set a window to foreground by handle."""
    try:
        user32 = _user32()
        if not user32.IsWindow(hwnd):
            return False
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE only when minimized
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        _logger.debug("SetForegroundWindow failed for hwnd=%s", hwnd, exc_info=True)
        return False


def focus_window_by_hwnd(hwnd: int) -> bool:
    """Focus a window by its handle.

    Args:
        hwnd: Window handle from GetForegroundWindow() or similar.

    Returns:
        True if focus was set successfully, False otherwise.
    """
    if not _set_foreground(hwnd):
        _logger.debug("Failed to focus window by hwnd")
        return False
    return True
