"""Floating overlay GUI for CLD status display with tiny mode and settings access."""

from __future__ import annotations

import logging
import math
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional, TYPE_CHECKING

from PIL import Image, ImageTk

from cld.runtime import is_frozen as _is_frozen

if TYPE_CHECKING:
    from cld.config import Config

logger = logging.getLogger(__name__)


def _delayed_resume(callback: Callable) -> None:
    """Sleep 1s, then call the resume callback on this thread.

    Worker target for the thread spawned from the wndproc on PBT_APMRESUME*.
    Running the resume on a plain OS thread (instead of via Tcl's after()
    timer) avoids the Tcl event-pump callback that crashed CPython with
    Py_FatalError(0xc0000409) immediately after wake. callback itself
    dispatches the heavy work to its own worker thread, so this thread
    exits quickly.
    """
    try:
        time.sleep(1.0)
        callback()
    except Exception:
        logger.error("delayed resume callback failed", exc_info=True)


# Windows power event constants
WM_POWERBROADCAST = 0x218
PBT_APMSUSPEND = 0x04          # System is about to suspend (sleep/hibernate)
PBT_APMRESUMEAUTOMATIC = 0x12  # System woke automatically (e.g., scheduled task)
PBT_APMRESUMESUSPEND = 0x07   # System woke from user action

# Animation frame interval in milliseconds (approximately 30 FPS)
ANIMATION_FRAME_MS = 33


def _get_top_hwnd(widget_id: int) -> int:
    """Return the top-level Win32 HWND for a Tk widget id (64-bit safe)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    get_parent = user32.GetParent
    get_parent.argtypes = [wintypes.HWND]
    get_parent.restype = wintypes.HWND
    hwnd = get_parent(widget_id)
    if not hwnd:
        get_ancestor = user32.GetAncestor
        get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
        get_ancestor.restype = wintypes.HWND
        hwnd = get_ancestor(widget_id, 2)  # GA_ROOT
    return int(hwnd) if hwnd else 0


def _get_virtual_screen_bounds(root: tk.Tk) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) across all monitors."""
    if sys.platform == "win32":
        try:
            import ctypes

            get_metric = ctypes.windll.user32.GetSystemMetrics
            get_metric.argtypes = [ctypes.c_int]
            get_metric.restype = ctypes.c_int
            left = get_metric(76)   # SM_XVIRTUALSCREEN
            top = get_metric(77)    # SM_YVIRTUALSCREEN
            width = get_metric(78)  # SM_CXVIRTUALSCREEN
            height = get_metric(79) # SM_CYVIRTUALSCREEN
            if width > 0 and height > 0:
                return (left, top, left + width, top + height)
        except Exception:
            pass
    return (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())


def _get_mic_icon_path() -> Path:
    """Get path to mic icon file."""
    if _is_frozen():
        exe_dir = Path(sys.executable).parent
        # Nuitka: file next to exe
        nuitka_path = exe_dir / "mic_256.png"
        if nuitka_path.exists():
            return nuitka_path
        # PyInstaller: in _internal/
        return exe_dir / "_internal" / "mic_256.png"
    # Running from source
    return Path(__file__).parent.parent.parent.parent / "mic_256.png"


class STTOverlay:
    """Floating overlay window showing STT status with waveform visualization.

    Supports two display modes:
    - Normal: Full overlay with timer, waveform, status, and gear button
    - Tiny: Compact dot indicator (~24x24) with drag handle

    State machine: TINY <-> READY -> RECORDING -> TRANSCRIBING -> READY
    """

    # Display modes
    MODE_NORMAL = "normal"
    MODE_TINY = "tiny"

    def has_window(self) -> bool:
        """Check if the overlay window exists."""
        return self._root is not None

    def get_root(self) -> "tk.Tk | None":
        """Get the root window for parent relationships (may be None)."""
        return self._root

    def __init__(
        self,
        on_close: Optional[Callable] = None,
        on_settings: Optional[Callable] = None,
        get_audio_spectrum: Optional[Callable[[], list[float]]] = None,
        config: Optional["Config"] = None,
        on_power_resume: Optional[Callable] = None,
        on_power_suspend: Optional[Callable] = None,
    ):
        """Initialize the overlay.

        Args:
            on_close: Callback when overlay is closed.
            on_settings: Callback when gear button is clicked.
            get_audio_spectrum: Callback to get 32-band spectrum (list of 0.0-1.0).
            config: Configuration for position persistence.
            on_power_resume: Callback when system resumes from sleep/hibernate.
            on_power_suspend: Callback when system is about to suspend.
        """
        self.on_close = on_close
        self.on_settings = on_settings
        self._get_audio_spectrum = get_audio_spectrum
        self._config = config
        self.on_power_resume = on_power_resume
        self.on_power_suspend = on_power_suspend

        self._root: Optional[tk.Tk] = None
        self._canvas: Optional[tk.Canvas] = None
        self._drag_canvas: Optional[tk.Canvas] = None
        self._separator_canvas: Optional[tk.Canvas] = None
        self._timer_label: Optional[tk.Label] = None
        self._status_label: Optional[tk.Label] = None
        self._preview_text: Optional[tk.Text] = None
        self._gear_btn: Optional[tk.Label] = None
        self._tiny_gear: Optional[tk.Label] = None
        self._main_container: Optional[tk.Frame] = None
        self._mic_base_image: Optional[Image.Image] = None  # Pre-resized 24x24 base mic icon
        self._mic_photos: dict[str, ImageTk.PhotoImage] = {}  # Cached tinted PhotoImages by color
        self._wave_bars: list[int] = []
        self._idle_line: Optional[int] = None

        self._state = "ready"
        self._mode = self.MODE_NORMAL
        self._animation_id: Optional[str] = None
        self._collapse_id: Optional[str] = None
        self._running = False
        self._hidden = False
        self._record_start_time: float = 0
        self._audio_levels: list[float] = [0.3] * 32  # 32 frequency bands
        self._state_queue: queue.Queue = queue.Queue()  # Thread-safe state updates
        self._live_committed: str = ""
        self._live_tentative: str = ""
        self._last_queued_live: tuple[str, str] = ("", "")

        # Dragging state
        self._drag_x = 0
        self._drag_y = 0
        self._drag_moved = False

        # Mode switch protection
        self._mode_switching = False  # Prevent concurrent mode switches
        self._pending_mode: Optional[str] = None
        self._last_gear_click = 0.0   # Debounce gear clicks

        # Power event handling (Windows)
        self._wndproc = None  # Keep reference to prevent GC
        self._original_wndproc = None

        # Separate position tracking for tiny and normal modes
        self._tiny_pos: Optional[tuple[int, int]] = None

        # Window dimensions
        self._normal_width = 300
        self._normal_height = 102
        self._tiny_width = 120
        self._tiny_height = 40

        # Colors (dark theme - Industrial/Recording Studio)
        self._bg_color = "#1a1a1a"
        self._surface_color = "#242424"
        self._border_color = "#333333"
        self._bar_color_idle = "#444444"
        self._bar_color_active = "#ffffff"
        self._timer_color = "#888888"
        self._status_color = "#666666"
        self._accent_color = "#4a9eff"
        self._green = "#66ff66"
        self._amber = "#ffaa00"
        self._red = "#ff4444"

        # Tiny mode colors (Microsoft Voice Typing style)
        self._tiny_bg = "#2d2d2d"  # Slightly lighter than black - visible on dark taskbars
        self._tiny_drag_bg = "#1f1f1f"  # Darker drag bar area
        self._tiny_shadow = "#0a0a0a"  # Shadow color for depth
        self._mic_idle = "#999999"  # Brighter gray mic (was #666666)
        self._mic_active = "#66ff66"  # Green when recording
        self._mic_busy = "#ffaa00"  # Amber when processing

    def set_config(self, config: "Config") -> None:
        """Replace the cached Config reference after a live config update."""
        self._config = config

    def destroy(self):
        """Destroy the overlay window and clean up all resources.

        Restores the original window procedure BEFORE the HWND goes away
        so Windows never dispatches WM_POWERBROADCAST (or anything else)
        into our soon-to-be-collected Python callback. Without this,
        late-arriving messages could call into freed ctypes trampolines.
        """
        self._running = False

        if self._animation_id and self._root:
            try:
                self._root.after_cancel(self._animation_id)
            except Exception:
                pass
        self._animation_id = None

        if self._collapse_id and self._root:
            try:
                self._root.after_cancel(self._collapse_id)
            except Exception:
                pass
        self._collapse_id = None

        # Save the final drag position once (skipped if currently hidden).
        self._save_overlay_position_now()

        # Unhook the subclassed wndproc before destroying the window.
        if self._root and self._original_wndproc and sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                GWL_WNDPROC = -4
                SetWindowLongPtrW = ctypes.windll.user32.SetWindowLongPtrW
                SetWindowLongPtrW.argtypes = [
                    wintypes.HWND, ctypes.c_int, ctypes.c_void_p,
                ]
                SetWindowLongPtrW.restype = ctypes.c_void_p
                hwnd = _get_top_hwnd(self._root.winfo_id())
                if hwnd:
                    SetWindowLongPtrW(
                        hwnd, GWL_WNDPROC, ctypes.c_void_p(self._original_wndproc)
                    )
            except Exception:
                logger.debug("Failed to restore original wndproc", exc_info=True)

        if self._root:
            try:
                self._root.destroy()
            except Exception:
                pass

        self._root = None
        self._canvas = None
        self._drag_canvas = None
        self._separator_canvas = None
        self._timer_label = None
        self._status_label = None
        self._gear_btn = None
        self._tiny_gear = None
        self._main_container = None
        self._mic_photos.clear()
        self._wave_bars = []
        self._idle_line = None
        self._wndproc = None
        self._original_wndproc = None

    def _save_overlay_position_now(self) -> None:
        """Persist current overlay position once. Safe to call repeatedly."""
        if not self._config or not self._root or self._hidden:
            return
        try:
            x = self._root.winfo_x()
            y = self._root.winfo_y()
            if x >= 30000 or y >= 30000:
                return
            self._config.ui.overlay_position = [x, y]
            self._config.save()
        except Exception:
            logger.debug("Failed to save overlay position", exc_info=True)

    def _apply_rounded_corners(self, radius: int = 8):
        """Apply rounded corners to window using Win32 API."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = _get_top_hwnd(self._root.winfo_id())
            if hwnd:
                # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
                DWMWA_WINDOW_CORNER_PREFERENCE = 33
                value = ctypes.c_int(2)  # DWMWCP_ROUND
                dwm_set = ctypes.windll.dwmapi.DwmSetWindowAttribute
                dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
                dwm_set.restype = ctypes.c_long
                dwm_set(
                    hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(value), ctypes.sizeof(value),
                )
        except Exception:
            pass

    def _enable_shadow(self):
        """Enable drop shadow using DWM."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = _get_top_hwnd(self._root.winfo_id())
            if hwnd:
                # Enable non-client rendering for shadow
                DWMWA_NCRENDERING_POLICY = 2
                value = ctypes.c_int(2)  # DWMNCRP_ENABLED
                dwm_set = ctypes.windll.dwmapi.DwmSetWindowAttribute
                dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
                dwm_set.restype = ctypes.c_long
                dwm_set(
                    hwnd, DWMWA_NCRENDERING_POLICY,
                    ctypes.byref(value), ctypes.sizeof(value),
                )
        except Exception:
            pass

    def _hook_power_events(self):
        """Hook window procedure to receive WM_POWERBROADCAST events.

        This allows detection of system resume from sleep/hibernate so we can
        restart the tray icon which may disappear after sleep on some Windows
        configurations.
        """
        if sys.platform != "win32":
            return

        try:
            import ctypes
            from ctypes import wintypes

            # Get window handle
            hwnd = _get_top_hwnd(self._root.winfo_id())

            if not hwnd:
                logger.warning("Could not get HWND for power event hook")
                return

            # Define window procedure callback type (LRESULT is pointer-sized on 64-bit)
            LRESULT = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
            WNDPROC = ctypes.WINFUNCTYPE(
                LRESULT,            # Return type (LRESULT - pointer-sized)
                wintypes.HWND,      # hwnd
                wintypes.UINT,      # msg
                wintypes.WPARAM,    # wparam
                wintypes.LPARAM     # lparam
            )

            # Set up function signatures for 64-bit compatibility
            GetWindowLongPtrW = ctypes.windll.user32.GetWindowLongPtrW
            GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
            GetWindowLongPtrW.restype = ctypes.c_void_p

            SetWindowLongPtrW = ctypes.windll.user32.SetWindowLongPtrW
            SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            SetWindowLongPtrW.restype = ctypes.c_void_p

            CallWindowProcW = ctypes.windll.user32.CallWindowProcW
            CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                        wintypes.WPARAM, wintypes.LPARAM]
            CallWindowProcW.restype = LRESULT

            # Get original window procedure
            GWL_WNDPROC = -4
            self._original_wndproc = GetWindowLongPtrW(hwnd, GWL_WNDPROC)

            def new_wndproc(hwnd, msg, wparam, lparam):
                # Check for power broadcast messages
                if msg == WM_POWERBROADCAST:
                    if wparam == PBT_APMSUSPEND:
                        logger.info("Power suspend detected")
                        if self.on_power_suspend:
                            # Call DIRECTLY - not via after(). Windows waits
                            # for the wndproc to return before actually
                            # suspending. Using after() would schedule it
                            # for the next event loop iteration, which never
                            # runs because the system is already asleep.
                            # We must free Vulkan/GPU resources NOW before
                            # handles become corrupted.
                            try:
                                self.on_power_suspend()
                            except Exception:
                                logger.error("Power suspend callback failed", exc_info=True)
                    elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                        logger.info("Power resume detected (wparam=%s)", hex(wparam))
                        if self.on_power_resume:
                            # Run the resume callback on a plain OS thread
                            # after a 1s settle delay. Previously we used
                            # self._root.after(1000, ...) here, but Tcl's
                            # after-timer fired by Tcl_DoOneEvent while
                            # processing the wake-time backlog crashed the
                            # process inside the _tkinter Tcl->Python
                            # callback bridge (Py_FatalError -> abort,
                            # 0xc0000409). A plain thread sidesteps Tcl's
                            # timer system; on_power_resume itself already
                            # dispatches the heavy recovery work to its own
                            # worker thread, so this delay-thread is short-
                            # lived.
                            try:
                                threading.Thread(
                                    target=_delayed_resume,
                                    args=(self.on_power_resume,),
                                    name="cld-power-resume-delay",
                                    daemon=True,
                                ).start()
                            except Exception:
                                logger.error("Failed to spawn resume delay thread", exc_info=True)

                # Call original window procedure
                return CallWindowProcW(
                    self._original_wndproc, hwnd, msg, wparam, lparam
                )

            # Keep reference to callback to prevent garbage collection
            self._wndproc = WNDPROC(new_wndproc)

            # Set new window procedure
            SetWindowLongPtrW(
                hwnd, GWL_WNDPROC,
                ctypes.cast(self._wndproc, ctypes.c_void_p)
            )

            logger.debug("Power event hook installed successfully")

        except Exception as e:
            logger.warning("Failed to hook power events: %s", e)

    def _get_monitor_bounds(self) -> tuple[int, int, int, int]:
        """Get work area bounds of monitor containing the overlay.

        Returns (left, top, right, bottom) of the monitor's work area.
        Falls back to primary monitor if detection fails.
        """
        if sys.platform != "win32":
            # Fallback for non-Windows
            return (0, 0, self._root.winfo_screenwidth(), self._root.winfo_screenheight())

        try:
            import ctypes
            from ctypes import wintypes

            # Get HWND
            hwnd = _get_top_hwnd(self._root.winfo_id())

            # Get monitor from window
            MONITOR_DEFAULTTONEAREST = 2
            monitor_from_window = ctypes.windll.user32.MonitorFromWindow
            monitor_from_window.argtypes = [wintypes.HWND, wintypes.DWORD]
            monitor_from_window.restype = wintypes.HMONITOR
            hmonitor = monitor_from_window(hwnd, MONITOR_DEFAULTTONEAREST)

            # Get monitor info
            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            get_monitor_info = ctypes.windll.user32.GetMonitorInfoW
            get_monitor_info.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
            get_monitor_info.restype = wintypes.BOOL
            get_monitor_info(hmonitor, ctypes.byref(mi))

            # Return work area (excludes taskbar)
            return (mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom)
        except Exception:
            return (0, 0, self._root.winfo_screenwidth(), self._root.winfo_screenheight())

    def _calculate_expansion_position(self, target_w: int, target_h: int) -> tuple[int, int]:
        """Calculate new position for expansion based on screen edges.

        Expands away from nearby edges (within 50px threshold).
        """
        EDGE_THRESHOLD = 50

        # Get current position and monitor bounds
        curr_x = self._root.winfo_x()
        curr_y = self._root.winfo_y()
        curr_w = self._root.winfo_width()
        curr_h = self._root.winfo_height()

        mon_left, mon_top, mon_right, mon_bottom = self._get_monitor_bounds()

        # Calculate distances to edges
        dist_left = curr_x - mon_left
        dist_right = mon_right - (curr_x + curr_w)
        dist_top = curr_y - mon_top
        dist_bottom = mon_bottom - (curr_y + curr_h)

        # Default: top-left anchor (current behavior)
        new_x = curr_x
        new_y = curr_y

        # Horizontal: expand away from nearest edge
        if dist_right < EDGE_THRESHOLD and dist_left >= target_w:
            # Near right edge, expand leftward (anchor right edge)
            new_x = curr_x + curr_w - target_w
        # else: keep left anchor (default)

        # Vertical: expand away from nearest edge
        if dist_bottom < EDGE_THRESHOLD and dist_top >= target_h:
            # Near bottom edge, expand upward (anchor bottom edge)
            new_y = curr_y + curr_h - target_h
        # else: keep top anchor (default)

        return (new_x, new_y)

    def _create_window(self):
        """Create the overlay window."""
        self._root = tk.Tk()
        self._root.title("CLD")
        self._root.overrideredirect(True)  # No window decorations
        self._root.attributes("-topmost", True)  # Always on top
        self._root.configure(bg=self._bg_color)

        # Position: restore from config or center-screen
        screen_w = self._root.winfo_screenwidth()
        screen_h = self._root.winfo_screenheight()

        # Default position: center-bottom above taskbar
        x = (screen_w - self._normal_width) // 2
        y = screen_h - self._normal_height - 100

        # Try to restore saved position if valid across any attached monitor
        if self._config and self._config.ui.overlay_position:
            saved_x, saved_y = self._config.ui.overlay_position
            v_left, v_top, v_right, v_bottom = _get_virtual_screen_bounds(self._root)
            if (
                saved_x < 30000 and saved_y < 30000
                and v_left - 50 <= saved_x <= v_right - 50
                and v_top - 50 <= saved_y <= v_bottom - 50
            ):
                x, y = saved_x, saved_y

        self._root.geometry(f"{self._normal_width}x{self._normal_height}+{x}+{y}")

        # Store position for mode switching
        self._pos_x = x
        self._pos_y = y

        # Build normal mode UI
        self._build_normal_ui()

        # Apply Windows 11 rounded corners and shadow
        self._root.update()
        self._apply_rounded_corners()
        self._enable_shadow()

        # Hook power events to detect sleep/hibernate resume
        self._hook_power_events()

        self._root.protocol("WM_DELETE_WINDOW", self._close)

    def _build_normal_ui(self):
        """Build the normal mode UI."""
        # Main container with border
        self._main_container = tk.Frame(
            self._root,
            bg=self._bg_color,
            highlightbackground=self._border_color,
            highlightthickness=1,
        )
        self._main_container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Make window draggable
        self._main_container.bind("<Button-1>", self._start_drag)
        self._main_container.bind("<B1-Motion>", self._on_drag)
        self._main_container.bind("<ButtonRelease-1>", self._on_drag_release)

        # Right-click to close
        self._main_container.bind("<Button-3>", lambda e: self._close())

        # Top row: timer, status, and gear button
        top_frame = tk.Frame(self._main_container, bg=self._bg_color)
        top_frame.pack(fill=tk.X, padx=12, pady=(10, 5))

        # Timer on left
        self._timer_label = tk.Label(
            top_frame,
            text="00:00.0",
            font=("Consolas", 14),
            fg=self._timer_color,
            bg=self._bg_color,
        )
        self._timer_label.pack(side=tk.LEFT)
        self._timer_label.bind("<Button-1>", self._start_drag)
        self._timer_label.bind("<B1-Motion>", self._on_drag)
        self._timer_label.bind("<ButtonRelease-1>", self._on_drag_release)

        # Gear button on right (settings)
        self._gear_btn = tk.Label(
            top_frame,
            text="\u2699",  # Gear unicode
            font=("Segoe UI Symbol", 14),
            fg=self._status_color,
            bg=self._bg_color,
            cursor="hand2",
        )
        self._gear_btn.pack(side=tk.RIGHT)
        self._gear_btn.bind("<Button-1>", self._on_gear_click)
        self._gear_btn.bind("<Enter>", lambda e: self._gear_btn.config(fg=self._accent_color))
        self._gear_btn.bind("<Leave>", lambda e: self._gear_btn.config(fg=self._status_color))

        # Minimize button (to tiny mode)
        self._min_btn = tk.Label(
            top_frame,
            text="\u2212",  # Minus sign
            font=("Segoe UI", 12),
            fg=self._status_color,
            bg=self._bg_color,
            cursor="hand2",
        )
        self._min_btn.pack(side=tk.RIGHT, padx=(0, 8))
        self._min_btn.bind("<Button-1>", lambda e: self._switch_to_tiny())
        self._min_btn.bind("<Enter>", lambda e: self._min_btn.config(fg=self._accent_color))
        self._min_btn.bind("<Leave>", lambda e: self._min_btn.config(fg=self._status_color))

        # Status in middle-right
        self._status_label = tk.Label(
            top_frame,
            text="Ready",
            font=("Segoe UI", 10),
            fg=self._status_color,
            bg=self._bg_color,
        )
        self._status_label.pack(side=tk.RIGHT, padx=(0, 12))
        self._status_label.bind("<Button-1>", self._start_drag)
        self._status_label.bind("<B1-Motion>", self._on_drag)
        self._status_label.bind("<ButtonRelease-1>", self._on_drag_release)

        # Waveform canvas
        self._canvas = tk.Canvas(
            self._main_container,
            width=270,
            height=30,
            bg=self._bg_color,
            highlightthickness=0,
        )
        self._canvas.pack(pady=(0, 3))
        self._canvas.bind("<Button-1>", self._start_drag)
        self._canvas.bind("<B1-Motion>", self._on_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_drag_release)

        # Live transcript preview strip (committed in bright white + tentative in muted slate)
        self._preview_text = tk.Text(
            self._main_container,
            height=1,
            wrap="none",
            bd=0,
            padx=0,
            pady=0,
            highlightthickness=0,
            bg=self._bg_color,
            fg="#e6e6e6",
            insertbackground=self._bg_color,
            selectbackground=self._bg_color,
            selectforeground="#e6e6e6",
            font=("Segoe UI", 9),
            cursor="arrow",
            takefocus=0,
            state="disabled",
        )
        self._preview_text.tag_configure("committed", foreground="#e6e6e6")
        self._preview_text.tag_configure("tentative", foreground="#7a90a8")
        self._preview_text.tag_configure("placeholder", foreground="#555555")
        self._preview_text.pack(fill=tk.X, padx=14, pady=(0, 6))
        self._preview_text.bind("<Button-1>", self._on_preview_drag_start)
        self._preview_text.bind("<B1-Motion>", self._on_preview_drag_motion)
        self._preview_text.bind("<ButtonRelease-1>", self._on_preview_drag_release)
        self._preview_text.bind("<Button-3>", lambda e: (self._close(), "break")[1])

        # Create waveform canvas items once and draw initial idle bars
        self._init_waveform_items()
        self._draw_waveform(idle=True)
        self._render_live_preview()

    def _build_tiny_ui(self):
        """Build the tiny mode UI (Windows Voice Typing style)."""
        # Tiny container with lighter background (visible on dark taskbars)
        self._main_container = tk.Frame(
            self._root,
            bg=self._tiny_bg,  # Lighter background like Windows Voice Typing
            highlightthickness=0,
        )
        self._main_container.pack(fill=tk.BOTH, expand=True)

        # Horizontal layout: vertical bar | gear | mic | menu dots
        inner = tk.Frame(self._main_container, bg=self._tiny_bg)
        inner.pack(fill=tk.BOTH, expand=True, padx=0, pady=0)

        # Vertical separator bar (left edge) - Windows Voice Typing style
        self._separator_canvas = tk.Canvas(
            inner,
            width=6,
            height=self._tiny_height,
            bg=self._tiny_bg,
            highlightthickness=0,
        )
        self._separator_canvas.pack(side=tk.LEFT, padx=(4, 2))
        # Draw rounded vertical bar
        self._separator_canvas.create_rectangle(
            1, 8, 5, self._tiny_height - 8,
            fill="#555555", outline="", width=0
        )

        # Gear button
        self._tiny_gear = tk.Label(
            inner,
            text="\u2699",
            font=("Segoe UI Symbol", 11),
            fg="#888888",  # Brighter gear
            bg=self._tiny_bg,
            cursor="hand2",
        )
        self._tiny_gear.pack(side=tk.LEFT, padx=(2, 4))
        self._tiny_gear.bind("<Button-1>", self._on_gear_click)
        self._tiny_gear.bind("<Enter>", lambda e: self._tiny_gear.config(fg=self._accent_color))
        self._tiny_gear.bind("<Leave>", lambda e: self._tiny_gear.config(fg="#888888"))

        # Canvas for microphone icon (center)
        self._canvas = tk.Canvas(
            inner,
            width=36,
            height=self._tiny_height - 4,
            bg=self._tiny_bg,
            highlightthickness=0,
        )
        self._canvas.pack(side=tk.LEFT, expand=True)
        self._canvas.bind("<Double-Button-1>", lambda e: self._switch_to_normal())
        self._canvas.bind("<Button-3>", lambda e: self._close())

        # Draw the microphone icon
        self._draw_tiny_mic()

        # Menu dots (right side) - 3 vertical dots like Windows Voice Typing
        self._drag_canvas = tk.Canvas(
            inner,
            width=20,
            height=self._tiny_height - 4,
            bg=self._tiny_bg,
            highlightthickness=0,
            cursor="fleur",
        )
        self._drag_canvas.pack(side=tk.RIGHT, padx=(4, 6))
        self._draw_menu_dots()

        # Drag bindings on menu dots
        self._drag_canvas.bind("<Button-1>", self._start_drag)
        self._drag_canvas.bind("<B1-Motion>", self._on_drag)
        self._drag_canvas.bind("<ButtonRelease-1>", self._on_drag_release)

        # Right-click to close on main container
        self._main_container.bind("<Button-3>", lambda e: self._close())

    def _load_mic_icon(self):
        """Load and pre-resize the base 24x24 mic icon image."""
        if self._mic_base_image is not None:
            return

        try:
            icon_path = _get_mic_icon_path()
            if icon_path.exists():
                img = Image.open(icon_path).convert("RGBA")
                self._mic_base_image = img.resize((24, 24), Image.Resampling.LANCZOS)
                logger.debug("Loaded mic icon from %s", icon_path)
            else:
                logger.warning("Mic icon not found at %s", icon_path)
        except Exception as e:
            logger.warning("Failed to load mic icon: %s", e)

    def _get_tinted_mic_photo(self, color: str) -> Optional[ImageTk.PhotoImage]:
        """Return cached 24x24 tinted PhotoImage for ``color``."""
        photo = self._mic_photos.get(color)
        if photo is not None:
            return photo
        self._load_mic_icon()
        if self._mic_base_image is None:
            return None
        tinted = self._tint_image(self._mic_base_image, color)
        photo = ImageTk.PhotoImage(tinted)
        self._mic_photos[color] = photo
        return photo

    def _tint_image(self, image: Image.Image, color: str) -> Image.Image:
        """Tint a white image to the specified color."""
        # Parse hex color
        color = color.lstrip("#")
        r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)

        # Create tinted version
        data = image.getdata()
        new_data = []
        for item in data:
            # Replace white pixels with tint color, preserve alpha
            if item[3] > 0:  # Has some alpha
                # Blend based on original brightness
                brightness = item[0] / 255.0
                new_data.append((
                    int(r * brightness),
                    int(g * brightness),
                    int(b * brightness),
                    item[3]
                ))
            else:
                new_data.append(item)

        tinted = Image.new("RGBA", image.size)
        tinted.putdata(new_data)
        return tinted

    def _draw_tiny_mic(self):
        """Draw microphone icon using cached tinted PNG."""
        if not self._canvas:
            return

        self._canvas.delete("all")

        # Canvas dimensions
        w = 40
        h = self._tiny_height - 8
        cx = w // 2
        cy = h // 2

        # Color based on state - brighter idle icon
        colors = {
            "ready": self._mic_idle,  # Brighter gray (#999999)
            "recording": self._green,
            "transcribing": self._amber,
            "error": self._red,
        }
        color = colors.get(self._state, self._mic_idle)

        # Try to use cached tinted PNG icon
        try:
            photo = self._get_tinted_mic_photo(color)
            if photo is not None:
                self._canvas.create_image(cx, cy, image=photo, anchor=tk.CENTER)

                # Pulsing glow effect for recording
                if self._state == "recording":
                    pulse = abs(math.sin(time.time() * 3)) * 0.4 + 0.6
                    glow_r = int(14 * pulse)
                    self._canvas.create_oval(
                        cx - glow_r, cy - glow_r,
                        cx + glow_r, cy + glow_r,
                        outline="#66ff66", width=2
                    )
                return
        except Exception as e:
            logger.warning("Failed to draw PNG mic: %s", e)

        # Fallback: draw mic using canvas primitives
        mic_w = 8
        mic_h = 12
        mic_top = cy - mic_h // 2 - 2

        self._canvas.create_oval(
            cx - mic_w // 2, mic_top,
            cx + mic_w // 2, mic_top + mic_w,
            fill=color, outline=""
        )
        self._canvas.create_rectangle(
            cx - mic_w // 2, mic_top + mic_w // 2,
            cx + mic_w // 2, mic_top + mic_h,
            fill=color, outline=""
        )
        self._canvas.create_oval(
            cx - mic_w // 2, mic_top + mic_h - mic_w,
            cx + mic_w // 2, mic_top + mic_h,
            fill=color, outline=""
        )

        arc_top = mic_top + mic_h - 1
        arc_r = 6
        self._canvas.create_arc(
            cx - arc_r, arc_top,
            cx + arc_r, arc_top + arc_r * 2,
            start=0, extent=180,
            style=tk.ARC, outline=color, width=2
        )

        stand_y = arc_top + arc_r + 1
        self._canvas.create_line(cx, stand_y, cx, h - 2, fill=color, width=2)
        self._canvas.create_line(cx - 4, h - 2, cx + 4, h - 2, fill=color, width=2)

        if self._state == "recording":
            pulse = abs(math.sin(time.time() * 3)) * 0.4 + 0.6
            glow_r = int(14 * pulse)
            self._canvas.create_oval(
                cx - glow_r, cy - glow_r,
                cx + glow_r, cy + glow_r,
                outline="#66ff66", width=2
            )

    def _draw_menu_dots(self):
        """Draw menu dots (3 vertical dots) - Windows Voice Typing style."""
        if not self._drag_canvas:
            return

        self._drag_canvas.delete("all")

        w = 20
        h = self._tiny_height - 4
        cx = w // 2
        dot_r = 2
        dot_gap = 6
        start_y = h // 2 - dot_gap

        color = "#777777"  # Lighter dots

        for i in range(3):
            y = start_y + i * dot_gap
            self._drag_canvas.create_oval(
                cx - dot_r, y - dot_r,
                cx + dot_r, y + dot_r,
                fill=color, outline=""
            )

    def _save_position_and_clear_ui(self):
        """Save window position and destroy current UI elements."""
        self._pos_x = self._root.winfo_x()
        self._pos_y = self._root.winfo_y()

        if self._main_container:
            self._main_container.destroy()
            self._main_container = None
        self._canvas = None
        self._drag_canvas = None
        self._tiny_gear = None
        self._timer_label = None
        self._status_label = None
        self._preview_text = None
        self._gear_btn = None
        self._separator_canvas = None
        self._wave_bars = []
        self._idle_line = None

    def _animate_to_size(self, target_w: int, target_h: int, steps: int = 8, duration_ms: int = 120, callback=None):
        """Animate window resize from current size to target size.

        Args:
            target_w: Target width.
            target_h: Target height.
            steps: Number of animation steps.
            duration_ms: Total animation duration in milliseconds.
            callback: Function to call after animation completes.
        """
        if not self._root:
            if callback:
                callback()
            return

        current_w = self._root.winfo_width()
        current_h = self._root.winfo_height()

        # Calculate step deltas
        dw = (target_w - current_w) / steps
        dh = (target_h - current_h) / steps
        interval = duration_ms // steps

        def step(i):
            if not self._root or i >= steps:
                # Final position
                if self._root:
                    self._root.geometry(f"{target_w}x{target_h}+{self._pos_x}+{self._pos_y}")
                if callback:
                    callback()
                return

            # Interpolate size
            new_w = int(current_w + dw * (i + 1))
            new_h = int(current_h + dh * (i + 1))
            self._root.geometry(f"{new_w}x{new_h}+{self._pos_x}+{self._pos_y}")
            self._root.after(interval, lambda: step(i + 1))

        step(0)

    def _switch_to_tiny(self):
        """Switch to tiny mode with smooth animation."""
        if self._hidden:
            return
        if self._mode_switching:
            self._pending_mode = self.MODE_TINY
            return
        if self._mode == self.MODE_TINY:
            return

        self._mode_switching = True
        self._pending_mode = None
        self._mode = self.MODE_TINY
        self._save_position_and_clear_ui()

        # Restore tiny position (where user last placed the tiny overlay)
        if self._tiny_pos is not None:
            self._pos_x, self._pos_y = self._tiny_pos

        # Callback to build UI and apply visual effects
        def after_anim():
            if not self._root:
                self._mode_switching = False
                return
            self._build_tiny_ui()
            self._root.update()
            self._apply_rounded_corners()
            self._enable_shadow()
            self._mode_switching = False
            pending, self._pending_mode = self._pending_mode, None
            if pending == self.MODE_NORMAL and not self._hidden:
                self._switch_to_normal()
            elif not self._hidden:
                self._apply_state(self._state)

        # Animate to new size at restored position
        self._animate_to_size(self._tiny_width, self._tiny_height, callback=after_anim)

    def _switch_to_normal(self):
        """Switch to normal mode with smart directional expansion."""
        if self._hidden:
            return
        if self._mode_switching:
            self._pending_mode = self.MODE_NORMAL
            return
        if self._mode == self.MODE_NORMAL:
            return

        self._mode_switching = True
        self._pending_mode = None

        # Save tiny position BEFORE switching modes
        self._tiny_pos = (self._root.winfo_x(), self._root.winfo_y())

        self._mode = self.MODE_NORMAL

        # Calculate smart expansion position BEFORE clearing UI
        new_x, new_y = self._calculate_expansion_position(
            self._normal_width, self._normal_height
        )

        self._save_position_and_clear_ui()

        # Update position for smart expansion
        self._pos_x = new_x
        self._pos_y = new_y

        # Animate to new size, then build UI
        def after_anim():
            if not self._root:
                self._mode_switching = False
                return
            self._build_normal_ui()
            self._mode_switching = False
            pending, self._pending_mode = self._pending_mode, None
            if pending == self.MODE_TINY and self._state == "ready" and not self._hidden:
                self._switch_to_tiny()
            elif not self._hidden:
                self._apply_state(self._state)

        self._animate_to_size(self._normal_width, self._normal_height, callback=after_anim)

    def _on_gear_click(self, event):
        """Handle gear button click with debounce."""
        # Debounce rapid clicks (500ms)
        now = time.time()
        if now - self._last_gear_click < 0.5:
            return
        self._last_gear_click = now

        if self.on_settings:
            self.on_settings()

    def _start_drag(self, event):
        """Start dragging the window."""
        self._drag_x = event.x
        self._drag_y = event.y
        self._drag_moved = False

    def _on_drag(self, event):
        """Move the window during drag; persistence happens on release."""
        x = self._root.winfo_x() + event.x - self._drag_x
        y = self._root.winfo_y() + event.y - self._drag_y
        self._root.geometry(f"+{x}+{y}")
        self._drag_moved = True

    def _on_drag_release(self, _event=None):
        """Persist overlay position on mouse-up if the overlay moved."""
        if self._drag_moved:
            self._drag_moved = False
            if self._root and not self._hidden:
                curr = (self._root.winfo_x(), self._root.winfo_y())
                if self._mode == self.MODE_TINY:
                    self._tiny_pos = curr
                else:
                    # User moved the expanded overlay; collapse in place rather
                    # than jumping back to an older pre-drag tiny coordinate.
                    self._tiny_pos = None
            self._save_overlay_position_now()

    def _on_preview_drag_start(self, event):
        self._start_drag(event)
        return "break"

    def _on_preview_drag_motion(self, event):
        self._on_drag(event)
        return "break"

    def _on_preview_drag_release(self, event):
        self._on_drag_release(event)
        return "break"

    def _render_live_preview(self) -> None:
        """Render committed + tentative live transcript preview in normal mode."""
        widget = self._preview_text
        if widget is None or self._mode == self.MODE_TINY:
            return
        try:
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            if self._live_committed or self._live_tentative:
                if self._live_committed:
                    widget.insert("end", self._live_committed, "committed")
                if self._live_tentative:
                    sep = " " if self._live_committed else ""
                    widget.insert("end", f"{sep}{self._live_tentative}", "tentative")
                widget.see("end")
            elif self._state == "recording" and (
                self._config is None or self._config.engine.live_typing
            ):
                widget.insert("end", "Listening...", "placeholder")
            widget.configure(state="disabled")
        except Exception:
            logger.debug("Failed to render live transcript preview", exc_info=True)

    def _init_waveform_items(self) -> None:
        """Create the 32 waveform bar items and idle center line once."""
        if not self._canvas:
            return
        self._canvas.delete("all")
        num_bars = 32
        bar_width = 4
        bar_gap = 2
        total_width = num_bars * bar_width + (num_bars - 1) * bar_gap
        start_x = (270 - total_width) // 2
        center_y = 16

        self._idle_line = self._canvas.create_line(
            start_x, center_y, start_x + total_width, center_y,
            fill="#333333", width=1,
        )
        self._wave_bars = []
        for i in range(num_bars):
            x = start_x + i * (bar_width + bar_gap)
            bar_id = self._canvas.create_rectangle(
                x, center_y - 1, x + bar_width, center_y + 2,
                fill=self._bar_color_idle, outline="",
            )
            self._wave_bars.append(bar_id)

    def _draw_waveform(self, idle: bool = False):
        """Update audio waveform bars in place (32 frequency bands)."""
        if not self._canvas or self._mode == self.MODE_TINY:
            return

        if len(self._wave_bars) != 32:
            self._init_waveform_items()

        num_bars = 32
        bar_width = 4
        bar_gap = 2
        total_width = num_bars * bar_width + (num_bars - 1) * bar_gap
        start_x = (270 - total_width) // 2
        center_y = 16  # Shifted down to compensate for visual cropping at bottom
        max_height = 12  # Max extension in each direction

        if self._idle_line is not None:
            self._canvas.itemconfig(self._idle_line, state="normal" if idle else "hidden")

        for i in range(num_bars):
            x = start_x + i * (bar_width + bar_gap)
            bar_id = self._wave_bars[i]

            if idle:
                height = 1
                color = self._bar_color_idle
            else:
                level = self._audio_levels[i]
                height = max(1, int(level * max_height))

                if self._state == "recording":
                    intensity = min(1.0, level * 1.5)
                    r = int(0x33 + (0x88 - 0x33) * intensity)
                    g = int(0x88 + (0xff - 0x88) * intensity)
                    b = int(0x33 + (0x55 - 0x33) * intensity)
                    color = f"#{r:02x}{g:02x}{b:02x}"
                else:
                    color = self._bar_color_active

            self._canvas.coords(
                bar_id,
                x, center_y - height,
                x + bar_width, center_y + height + 1,
            )
            self._canvas.itemconfig(bar_id, fill=color)

    def _update_timer(self):
        """Update the recording timer display."""
        if not self._timer_label:
            return

        if self._state == "recording" and self._record_start_time > 0:
            elapsed = time.time() - self._record_start_time
            mins = int(elapsed // 60)
            secs = int(elapsed % 60)
            tenths = int((elapsed % 1) * 10)
            self._timer_label.config(text=f"{mins:02d}:{secs:02d}.{tenths}")
        elif self._state == "transcribing":
            self._timer_label.config(text="...")
        else:
            self._timer_label.config(text="00:00.0")

    def _animate(self):
        """Animation loop for waveform."""
        if not self._running:
            return

        # Skip animation when idle - save CPU
        if self._state not in ("recording", "transcribing"):
            return

        if self._mode == self.MODE_TINY:
            # Tiny mode animation (redraw mic for pulse effect)
            if self._state in ("recording", "transcribing"):
                self._draw_tiny_mic()
                self._animation_id = self._root.after(50, self._animate)
            return

        if self._state == "recording":
            # Get real FFT spectrum bands from microphone
            spectrum = [0.0] * 32
            if self._get_audio_spectrum:
                try:
                    spectrum = self._get_audio_spectrum()
                except Exception:
                    pass

            # Update bars with real spectrum data - each bar is independent
            for i in range(32):
                band = spectrum[i] if spectrum and i < len(spectrum) else 0.0
                # Smooth transition: 70% new, 30% old for responsive feel
                self._audio_levels[i] = 0.7 * band + 0.3 * self._audio_levels[i]
                # Clamp to valid range
                self._audio_levels[i] = max(0.03, min(1.0, self._audio_levels[i]))

            self._draw_waveform(idle=False)
            self._update_timer()
            self._animation_id = self._root.after(ANIMATION_FRAME_MS, self._animate)

        elif self._state == "transcribing":
            # Gentle pulsing for transcribing state
            t = time.time() * 1.5
            self._audio_levels = [
                0.25 + 0.25 * abs(math.sin(t + i * 0.1)) for i in range(32)
            ]
            self._draw_waveform(idle=False)
            self._update_timer()
            self._animation_id = self._root.after(50, self._animate)

        else:
            self._draw_waveform(idle=True)
            self._update_timer()

    def set_state(self, state: str):
        """Update the overlay state (thread-safe).

        Args:
            state: One of 'ready', 'recording', 'transcribing', 'error'
        """
        # Put state in queue - will be processed by main thread
        try:
            self._state_queue.put_nowait(state)
        except Exception:
            pass

    def set_live_text(self, committed: str, tentative: str = "") -> None:
        """Queue a live transcript preview update (thread-safe, deduplicated)."""
        pair = (committed or "", tentative or "")
        if pair == self._last_queued_live:
            return
        self._last_queued_live = pair
        try:
            self._state_queue.put_nowait(("live_text", pair[0], pair[1]))
        except Exception:
            pass

    def process_queue(self):
        """Process pending state and live preview updates (call from main thread)."""
        try:
            while True:
                item = self._state_queue.get_nowait()
                if isinstance(item, tuple) and item and item[0] == "live_text":
                    self._live_committed = item[1]
                    self._live_tentative = item[2]
                    if not self._hidden:
                        self._render_live_preview()
                else:
                    self._apply_state(item)
        except queue.Empty:
            pass

    def _apply_state(self, state: str):
        """Apply state change (must be called from main thread)."""
        if not self._root:
            return

        prev_state = self._state
        self._state = state

        # Cancel any running animation and pending auto-collapse timer
        if self._animation_id:
            self._root.after_cancel(self._animation_id)
            self._animation_id = None
        if self._collapse_id:
            self._root.after_cancel(self._collapse_id)
            self._collapse_id = None

        # While hidden off-screen (+32000,+32000), track state and timer only;
        # never resize/animate or the geometry update teleports onto the screen.
        if state == "recording" and prev_state != "recording":
            self._live_committed = ""
            self._live_tentative = ""
            self._last_queued_live = ("", "")

        if self._hidden:
            if state == "recording" and prev_state != "recording":
                self._record_start_time = time.time()
            elif state not in ("recording", "transcribing"):
                self._record_start_time = 0
            return

        # Auto-expand from tiny mode when recording starts
        if state == "recording" and self._mode == self.MODE_TINY:
            self._switch_to_normal()

        if self._mode == self.MODE_TINY:
            # Just update the mic icon
            self._draw_tiny_mic()
            if state in ("recording", "transcribing"):
                self._animate()
            return

        if state == "recording":
            if prev_state != "recording":
                self._record_start_time = time.time()
            if self._status_label:
                self._status_label.config(text="Recording", fg=self._green)
            if self._timer_label:
                self._timer_label.config(fg="#ffffff")
            self._render_live_preview()
            self._animate()

        elif state == "transcribing":
            if self._status_label:
                self._status_label.config(text="Transcribing", fg=self._amber)
            if self._timer_label:
                self._timer_label.config(fg=self._timer_color)
            self._render_live_preview()
            self._animate()

        elif state == "error":
            if self._status_label:
                self._status_label.config(text="Error", fg=self._red)
            if self._timer_label:
                self._timer_label.config(fg=self._timer_color)
            self._draw_waveform(idle=True)
            self._update_timer()
            self._render_live_preview()

        else:  # ready
            if self._status_label:
                self._status_label.config(text="Ready", fg=self._status_color)
            if self._timer_label:
                self._timer_label.config(fg=self._timer_color)
            self._record_start_time = 0
            self._draw_waveform(idle=True)
            self._update_timer()
            self._render_live_preview()
            # Auto-collapse to tiny mode after 2 seconds in ready state
            if prev_state in ("recording", "transcribing") and self._mode == self.MODE_NORMAL:
                self._collapse_id = self._root.after(2000, self._auto_collapse_to_tiny)

    def _auto_collapse_to_tiny(self):
        """Auto-collapse to tiny mode if still in ready state."""
        self._collapse_id = None
        if self._state == "ready" and self._mode == self.MODE_NORMAL:
            self._live_committed = ""
            self._live_tentative = ""
            self._last_queued_live = ("", "")
            self._switch_to_tiny()

    def show(self):
        """Show and start the overlay (must be called from main thread)."""
        logger.info("Overlay.show() called")
        self._running = True
        self._hidden = False
        self._create_window()
        logger.info("Overlay window created, root=%s", self._root)
        self.set_state("ready")
        # Start in tiny mode - will expand when recording starts
        self._root.after(100, self._switch_to_tiny)
        logger.info("Overlay show complete, scheduled tiny mode switch")

    def unhide(self):
        """Unhide a hidden overlay."""
        if self._root:
            self._hidden = False
            self._root.deiconify()
            # Restore position within virtual multi-monitor bounds
            v_left, v_top, v_right, v_bottom = _get_virtual_screen_bounds(self._root)
            x = max(v_left, min(self._pos_x, v_right - 50))
            y = max(v_top, min(self._pos_y, v_bottom - 50))
            if self._mode == self.MODE_TINY:
                self._root.geometry(f"{self._tiny_width}x{self._tiny_height}+{x}+{y}")
            else:
                self._root.geometry(f"{self._normal_width}x{self._normal_height}+{x}+{y}")
            self._root.lift()
            self._apply_state(self._state)

    def reset_position(self):
        """Reset overlay to center-screen position."""
        if not self._root:
            return
        screen_w = self._root.winfo_screenwidth()
        screen_h = self._root.winfo_screenheight()

        if self._mode == self.MODE_TINY:
            w, h = self._tiny_width, self._tiny_height
        else:
            w, h = self._normal_width, self._normal_height

        x = (screen_w - w) // 2
        y = screen_h - h - 100

        self._pos_x = x
        self._pos_y = y
        self._tiny_pos = None
        self._root.geometry(f"{w}x{h}+{x}+{y}")

        # Save reset position
        if self._config:
            self._config.ui.overlay_position = [x, y]
            try:
                self._config.save()
            except Exception:
                pass

    def hide(self):
        """Hide the overlay by moving off-screen.

        Note: We don't use withdraw() because a withdrawn window doesn't pump
        Windows messages. Moving off-screen keeps the window 'visible' to Windows
        so it continues to process messages for dialogs.
        """
        if self._root:
            # Save current on-screen position before hiding
            curr_x = self._root.winfo_x()
            curr_y = self._root.winfo_y()
            if curr_x < 30000 and curr_y < 30000:
                self._pos_x = curr_x
                self._pos_y = curr_y
            self._hidden = True
            # Move off-screen instead of withdraw (keeps message pump active)
            self._root.geometry("+32000+32000")

    def _close(self):
        """Close (minimize to tiny) the overlay.

        Note: We don't use withdraw() because a hidden window doesn't pump
        Windows messages, which breaks dialogs in windowed mode. Instead,
        we switch to tiny mode so there's still a visible window.
        """
        # Switch to tiny mode instead of hiding completely
        # This keeps a visible window for Windows message pumping
        if self._mode != self.MODE_TINY:
            self._switch_to_tiny()
        if self.on_close:
            self.on_close()

    def run(self):
        """Run the tkinter main loop."""
        if self._root:
            self._root.mainloop()


# For testing
if __name__ == "__main__":
    import sys

    def on_settings():
        print("Settings clicked!")

    overlay = STTOverlay(on_settings=on_settings)
    overlay.show()

    # Demo: cycle through states
    def demo_cycle():
        overlay.set_state("recording")
        overlay._root.after(5000, lambda: overlay.set_state("transcribing"))
        overlay._root.after(7000, lambda: overlay.set_state("ready"))
        overlay._root.after(9000, demo_cycle)

    if len(sys.argv) > 1 and sys.argv[1] == "--demo":
        overlay._root.after(500, demo_cycle)

    if len(sys.argv) > 1 and sys.argv[1] == "--tiny":
        overlay._root.after(500, overlay._switch_to_tiny)

    overlay.run()
