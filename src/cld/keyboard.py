"""Keyboard output: direct injection or clipboard fallback."""

import ctypes
from ctypes import wintypes
import json
import logging
import os
import sys
import time
from typing import Optional

try:
    from pynput.keyboard import Controller, Key
    _PYNPUT_AVAILABLE = True
    _PYNPUT_IMPORT_ERROR: Exception | None = None
except Exception as exc:
    Controller = None
    Key = None
    _PYNPUT_AVAILABLE = False
    _PYNPUT_IMPORT_ERROR = exc

from cld.config import Config
from cld.sounds import play_sound
from cld.window import WindowInfo, restore_focus, focus_window_by_hwnd

# Global keyboard controller
_keyboard: Optional[Controller] = None
_injection_capable: Optional[bool] = None
_injection_checked_at: Optional[float] = None
_injection_cache_ttl = 300.0
_logger = logging.getLogger(__name__)
_pynput_warned = False

# Text goes out through SendInput with KEYEVENTF_UNICODE. pynput's type() sends
# any character that CLD's own keyboard layout reaches without modifiers as a
# virtual key, and the target window maps that key through its layout: with
# Russian active, "." arrives as "ю" and "," as "б".
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_VK_BACK = 0x08
# dwExtraInfo on every key event CLD sends, so CLD's hotkey listener can tell them from the user's.
CLD_INPUT_TAG = 0x434C44  # "CLD"
# Live typing types while the hotkey (right Alt by default) is down: held for push-to-talk,
# pressed to start or stop in toggle mode. A held Alt turns typed characters into Alt
# shortcuts. release_modifiers() lifts the modifiers for the target window. Before an Alt
# or Win key-up it taps a mask key, as AutoHotkey does, so Windows doesn't take the release
# for a lone tap that opens the menu bar or the Start menu. vkE8 is unassigned, and
# AutoHotkey's A_MenuMaskKey docs suggest it as a mask key with few side effects.
_VK_MASK = 0xE8
_MODIFIER_VKS = (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)  # L/R Shift, Ctrl, Alt, Win
_ALT_WIN_VKS = {0xA4, 0xA5, 0x5B, 0x5C}
_EXTENDED_VKS = {0xA3, 0xA5, 0x5B, 0x5C}  # right Ctrl, right Alt, Win keys
_MOUSE_BUTTON_VKS = (0x01, 0x02, 0x04)  # L, R, M mouse buttons for in-window caret guard
_GA_ROOT = 2

# Chunk large SendInput bursts into <= 32-event batches (~16 chars/backspaces) with brief
# pacing so Windows' input queue and third-party WH_KEYBOARD_LL hooks (AutoHotkey,
# PowerToys, software KVMs) never drop characters.
_SENDINPUT_BATCH_EVENTS = 32
_SENDINPUT_PACING_S = 0.006
_TRAILING_PUNCT = ".,!?;:"


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):  # only here so the union has INPUT's real size
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


if sys.platform == "win32":
    ctypes.windll.user32.GetForegroundWindow.argtypes = []
    ctypes.windll.user32.GetForegroundWindow.restype = wintypes.HWND
    ctypes.windll.user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
    ctypes.windll.user32.SendInput.restype = wintypes.UINT
    ctypes.windll.user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    ctypes.windll.user32.MapVirtualKeyW.restype = wintypes.UINT
    ctypes.windll.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    ctypes.windll.user32.GetAsyncKeyState.restype = ctypes.c_short
    ctypes.windll.user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    ctypes.windll.user32.GetCursorPos.restype = wintypes.BOOL
    ctypes.windll.user32.WindowFromPoint.argtypes = [wintypes.POINT]
    ctypes.windll.user32.WindowFromPoint.restype = wintypes.HWND
    ctypes.windll.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    ctypes.windll.user32.GetAncestor.restype = wintypes.HWND

_ALT_WIN_KEY_NAMES = {"alt", "alt_l", "alt_r", "alt_gr", "cmd", "cmd_l", "cmd_r", "win", "meta"}


def _hotkey_has_alt_or_win(config: Config) -> bool:
    """True when the configured hotkey involves Alt or Win (which can activate app menus)."""
    key = (config.activation.key or "").lower()
    mods = {m.lower() for m in (config.activation.modifiers or [])}
    return key in _ALT_WIN_KEY_NAMES or bool(mods & _ALT_WIN_KEY_NAMES)


def _send_input(events) -> int:
    return ctypes.windll.user32.SendInput(len(events), events, ctypes.sizeof(_INPUT))


def _send_keys(keys) -> None:
    """Send (vk, scan, flags) key events in paced SendInput batches, tagged as CLD's own."""
    if not keys:
        return
    n = len(keys)
    batch_limit = max(4, _SENDINPUT_BATCH_EVENTS - (_SENDINPUT_BATCH_EVENTS % 2))
    start = 0
    total_sent = 0
    while start < n:
        end = min(start + batch_limit, n)
        if end < n:
            # Never split a key-down from its matching key-up.
            if not (keys[end - 1][2] & _KEYEVENTF_KEYUP) and end > start + 1:
                end -= 1
            # Never split a UTF-16 high surrogate (0xD800..0xDBFF) from its low surrogate.
            last_vk, last_scan, last_flags = keys[end - 1]
            if (
                last_vk == 0
                and (last_flags & _KEYEVENTF_UNICODE)
                and 0xD800 <= last_scan <= 0xDBFF
                and end - start > 2
            ):
                end -= 2

        chunk = keys[start:end]
        events = (_INPUT * len(chunk))()
        for event, (vk, scan, flags) in zip(events, chunk):
            event.type = _INPUT_KEYBOARD
            event.ki.wVk, event.ki.wScan, event.ki.dwFlags = vk, scan, flags
            event.ki.dwExtraInfo = CLD_INPUT_TAG
        sent = _send_input(events)
        total_sent += sent
        if sent != len(chunk):
            # Windows blocked the input (e.g. an elevated target window via UIPI).
            raise OSError(f"SendInput delivered {total_sent} of {n} key events")
        start = end
        if start < n and _SENDINPUT_PACING_S > 0:
            time.sleep(_SENDINPUT_PACING_S)


def _unicode_keys(text: str) -> list:
    """Key events that type text as Unicode, so the target's keyboard layout can't change it."""
    units = memoryview(text.encode("utf-16-le")).cast("H")
    return [(0, unit, _KEYEVENTF_UNICODE | up) for unit in units for up in (0, _KEYEVENTF_KEYUP)]


def _vk_key(vk: int, flags: int = 0) -> tuple:
    extended = _KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
    return (vk, ctypes.windll.user32.MapVirtualKeyW(vk, 0), flags | extended)


def _type_unicode(text: str) -> None:
    """Type text as Unicode key events."""
    _send_keys(_unicode_keys(text))


def release_modifiers() -> None:
    """Release the modifier keys the user holds, for the focused window (see _VK_MASK)."""
    user32 = ctypes.windll.user32
    held = [vk for vk in _MODIFIER_VKS if user32.GetAsyncKeyState(vk) & 0x8000]
    keys = [_vk_key(_VK_MASK), _vk_key(_VK_MASK, _KEYEVENTF_KEYUP)] if _ALT_WIN_VKS & set(held) else []
    keys += [_vk_key(vk, _KEYEVENTF_KEYUP) for vk in held]
    if keys:
        _send_keys(keys)


def _click_targets_hwnd(target_hwnd: int) -> bool:
    """Return True if the mouse cursor currently points inside ``target_hwnd``."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    try:
        if user32.GetCursorPos(ctypes.byref(pt)):
            hit = user32.WindowFromPoint(pt)
            if hit:
                root = user32.GetAncestor(hit, _GA_ROOT) or hit
                return int(root) == int(target_hwnd)
    except Exception:
        pass
    fg = user32.GetForegroundWindow()
    return bool(fg and int(fg) == int(target_hwnd))


class LiveTyper:
    """Keeps the text typed into one window aligned with a live streaming hypothesis.

    - ``append_only=False`` ("inplace" mode): backspaces over only the changed tail of
      the active segment and types the updated characters.
    - ``append_only=True`` ("stable" mode): strictly append-only (0 ``VK_BACK`` events),
      safe for terminals, TUIs, Vim, SSH, and IDE autocomplete.
    - Polls physical mouse clicks so clicking elsewhere inside the *same* editor window
      detaches the already-typed prefix instead of backspacing over surrounding text.
    """

    def __init__(self, hwnd: int):
        self.hwnd = hwnd
        self.typed = ""
        self._logical_typed = ""
        self._detached_text = ""
        self._detached_words = 0
        self._last_full_text = ""
        self._mouse_down: set[int] = set()
        self._init_mouse_guard()

    def _init_mouse_guard(self) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        for vk in _MOUSE_BUTTON_VKS:
            state = user32.GetAsyncKeyState(vk)
            if state & 0x8000:
                self._mouse_down.add(vk)

    def poll_caret_guard(self) -> bool:
        """Detect an in-window mouse click that moved the caret and detach prior text."""
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        clicked = False
        for vk in _MOUSE_BUTTON_VKS:
            state = user32.GetAsyncKeyState(vk)
            is_down = bool(state & 0x8000)
            was_pressed = bool(state & 0x0001)
            if (is_down or was_pressed) and vk not in self._mouse_down:
                clicked = True
            if is_down:
                self._mouse_down.add(vk)
            else:
                self._mouse_down.discard(vk)

        if clicked and (self.typed or self._logical_typed) and _click_targets_hwnd(self.hwnd):
            self.detach_at_caret()
            return True
        return False

    def detach_at_caret(self) -> None:
        """Freeze already-typed words at the old caret so new speech types cleanly at the new caret."""
        base = self._last_full_text or self._logical_typed or self.typed
        self._detached_text = base
        self._detached_words = len(base.split())
        self.typed = ""
        self._logical_typed = ""

    def _active_tail(self, full_text: str) -> str:
        if not self._detached_text and self._detached_words == 0:
            return full_text
        if self._detached_text and full_text.startswith(self._detached_text):
            return full_text[len(self._detached_text) :].lstrip()
        words = full_text.split()
        if len(words) <= self._detached_words:
            return ""
        return " ".join(words[self._detached_words :])

    def update(self, text: str, append_only: bool = False) -> None:
        self.poll_caret_guard()
        target = self._active_tail(text)

        if append_only:
            self._update_append_only(text, target)
            return

        if target == self.typed:
            self._last_full_text = text
            return
        if ctypes.windll.user32.GetForegroundWindow() != self.hwnd:
            raise OSError("the target window lost the focus")
        # One backspace per BMP code point; dictated speech consists of BMP text.
        keep = len(os.path.commonprefix([self.typed, target]))
        back = [
            _vk_key(_VK_BACK, up)
            for _ in range(len(self.typed) - keep)
            for up in (0, _KEYEVENTF_KEYUP)
        ]
        _send_keys(back + _unicode_keys(target[keep:]))
        self.typed = target
        self._logical_typed = target
        self._last_full_text = text

    def _update_append_only(self, full_text: str, target: str) -> None:
        if target == self._logical_typed:
            self._last_full_text = full_text
            return

        delta = ""
        new_logical = self._logical_typed
        if target.startswith(self._logical_typed):
            delta = target[len(self._logical_typed) :]
            new_logical = target
        else:
            old_words = self._logical_typed.split()
            new_words = target.split()
            punct = ""
            if old_words and len(new_words) >= len(old_words):
                prev_last = old_words[-1]
                aligned = new_words[len(old_words) - 1]
                if aligned[-1:] in _TRAILING_PUNCT and prev_last[-1:] not in _TRAILING_PUNCT:
                    punct = aligned[-1]
            if len(new_words) > len(old_words):
                tail_words = " ".join(new_words[len(old_words) :])
                combined_prefix = self.typed + punct
                sep = " " if combined_prefix and not combined_prefix.endswith(" ") else ""
                delta = f"{punct}{sep}{tail_words}"
                new_logical = target
            elif len(new_words) == len(old_words) and punct:
                delta = punct
                new_logical = target
            else:
                self._last_full_text = full_text
                return

        if not delta:
            self._logical_typed = new_logical
            self._last_full_text = full_text
            return
        if ctypes.windll.user32.GetForegroundWindow() != self.hwnd:
            raise OSError("the target window lost the focus")
        _send_keys(_unicode_keys(delta))
        self.typed += delta
        self._logical_typed = new_logical
        self._last_full_text = full_text


def get_keyboard() -> Controller:
    """Get the global keyboard controller."""
    global _keyboard
    if not _PYNPUT_AVAILABLE:
        raise RuntimeError("pynput unavailable; keyboard injection disabled")
    if _keyboard is None:
        _keyboard = Controller()
    return _keyboard


def _warn_pynput_missing() -> None:
    global _pynput_warned
    if _pynput_warned:
        return
    message = "pynput unavailable; falling back to clipboard output"
    if _PYNPUT_IMPORT_ERROR:
        message = f"{message} ({_PYNPUT_IMPORT_ERROR})"
    _logger.warning(message)
    _pynput_warned = True


def _read_claude_code_window() -> Optional[int]:
    """Read Claude Code window handle from statusline's window.json.

    The statusline.ps1 script writes its terminal window handle to this file,
    allowing CLD to auto-focus Claude Code CLI for text injection.

    Returns:
        Window handle (hwnd) as int, or None if unavailable/stale.
    """
    window_file = Config.get_config_dir() / "window.json"
    if not window_file.exists():
        return None

    try:
        with open(window_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        # Check staleness (30 second threshold)
        age = time.time() - data.get("timestamp", 0)
        if age > 30:
            _logger.debug("Claude Code window handle stale (%.1fs old)", age)
            return None

        hwnd = int(data.get("hwnd", 0))
        return hwnd if hwnd else None
    except Exception:
        _logger.debug("Failed to read Claude Code window handle", exc_info=True)
        return None


def _dismiss_hotkey_modifiers(config: Config) -> None:
    """Safely mask and lift held Alt/Win modifiers without sending Escape."""
    if _hotkey_has_alt_or_win(config):
        try:
            release_modifiers()
        except OSError:
            _logger.debug("Could not release modifiers before output", exc_info=True)


def test_injection() -> bool:
    """Check whether keyboard injection is available in this environment.

    Avoids injecting synthetic Shift keystrokes (which can trigger Alt+Shift
    keyboard-layout switches or interfere with active user input). UIPI
    blocking on elevated target windows is detected per-window by ``_send_keys``
    checking ``SendInput``'s return count and falling back to clipboard.

    Returns:
        True if keyboard controller initialization succeeds, False otherwise.
    """
    global _injection_capable, _injection_checked_at
    now = time.monotonic()
    if (
        _injection_capable is not None
        and _injection_checked_at is not None
        and now - _injection_checked_at < _injection_cache_ttl
    ):
        return _injection_capable

    if not _PYNPUT_AVAILABLE:
        _warn_pynput_missing()
        _injection_capable = False
        _injection_checked_at = now
        return _injection_capable

    try:
        get_keyboard()
        _injection_capable = True
        _injection_checked_at = now
        return _injection_capable
    except Exception:
        _injection_capable = False
        _injection_checked_at = now
        return _injection_capable


def live_typer(window_info: Optional[WindowInfo]) -> Optional[LiveTyper]:
    """Focus the window output goes to, picked as _output_via_injection picks it, and
    return a LiveTyper bound to it; None when there is no window to type into."""
    hwnd = _read_claude_code_window()
    if hwnd and focus_window_by_hwnd(hwnd):
        return LiveTyper(hwnd)
    if restore_focus(window_info):
        return LiveTyper(int(window_info.window_id))
    return None


def output_text(
    text: str,
    window_info: Optional[WindowInfo] = None,
    config: Optional[Config] = None,
) -> bool:
    """Output transcribed text using the best available method.

    Args:
        text: The text to output.
        window_info: Optional window to restore focus to before typing.
        config: Configuration (uses default if not provided).

    Returns:
        True if text was output successfully, False otherwise.
    """
    if config is None:
        config = Config.load().validate()

    # Determine output mode
    mode = config.output_mode
    if mode == "auto":
        mode = "injection" if test_injection() else "clipboard"
        _logger.debug("Output mode auto-selected: %s", mode)

    if mode == "injection":
        if not _PYNPUT_AVAILABLE:
            _warn_pynput_missing()
            return _output_via_clipboard(text, config, window_info)
        return _output_via_injection(text, window_info, config)
    else:
        return _output_via_clipboard(text, config, window_info)


def _output_via_injection(
    text: str,
    window_info: Optional[WindowInfo],
    config: Config,
) -> bool:
    """Output text by simulating keyboard input.

    Args:
        text: The text to type.
        window_info: Window to restore focus to before typing.
        config: Configuration.

    Returns:
        True if successful, False otherwise.
    """
    try:
        if not _PYNPUT_AVAILABLE:
            _warn_pynput_missing()
            return _output_via_clipboard(text, config, window_info)

        # Try Claude Code window first (from statusline's window.json)
        claude_hwnd = _read_claude_code_window()
        if claude_hwnd:
            _logger.debug("Attempting to focus Claude Code window (hwnd=%d)", claude_hwnd)
            if focus_window_by_hwnd(claude_hwnd):
                _dismiss_hotkey_modifiers(config)
                _type_unicode(text)
                if config.sound_effects:
                    play_sound("complete")
                return True
            _logger.debug("Claude Code focus failed; falling back to original window")

        # If no window was captured, fall back to clipboard
        if window_info is None:
            _logger.info("No target window captured; using clipboard")
            return _output_via_clipboard(text, config, window_info)

        # Restore focus to original window
        if not restore_focus(window_info):
            _logger.warning("Focus restore failed; falling back to clipboard")
            return _output_via_clipboard(text, config, window_info)

        # Mask and lift any held Alt/Win modifiers so they cannot activate menu bars.
        _dismiss_hotkey_modifiers(config)

        # Type the text
        _type_unicode(text)

        if config.sound_effects:
            play_sound("complete")

        return True
    except Exception:
        # Fall back to copy-only clipboard: when SendInput failed due to UIPI
        # (elevated target window), sending Ctrl+V would also be silently
        # blocked and the clipboard-restore timer would then wipe the text.
        _logger.warning("Injection failed; falling back to clipboard", exc_info=True)
        return _output_via_clipboard(text, config, paste=False)


def _output_via_clipboard(
    text: str,
    config: Config,
    window_info: Optional[WindowInfo] = None,
    paste: bool = True,
) -> bool:
    """Output text via the clipboard, optionally pasting into target window.

    Behaviour:
      * ``text`` is copied to the clipboard.
      * If a target window is available AND pynput is available AND
        ``paste=True``, focus is restored and ``Ctrl+V`` is sent so the
        text actually lands in the user's app instead of just sitting on
        the clipboard. The previous clipboard contents are restored after
        a short delay so the paste doesn't permanently clobber whatever
        the user had copied.
      * If pasting isn't possible, falls back to copy-only (the prior
        behaviour) so users at least don't lose the transcription.

    Args:
        text: The text to output.
        config: Configuration.
        window_info: Original window to restore focus to before pasting.
        paste: If False, skip the auto-paste step (copy-only mode).

    Returns:
        True if the text was at least copied to the clipboard.
    """
    try:
        try:
            import pyperclip
        except ImportError:
            _logger.error("pyperclip not installed; clipboard output unavailable")
            return False

        # Save existing clipboard so we can restore it once the paste lands.
        previous: Optional[str] = None
        try:
            previous = pyperclip.paste()
        except Exception:
            previous = None

        pyperclip.copy(text)
        _logger.info("Text copied to clipboard (%d chars)", len(text))

        pasted = False
        if paste and _PYNPUT_AVAILABLE:
            target_hwnd = _read_claude_code_window()
            focused = False
            if target_hwnd and focus_window_by_hwnd(target_hwnd):
                focused = True
            elif window_info is not None and restore_focus(window_info):
                focused = True
            if focused:
                try:
                    kb = get_keyboard()
                    # Mask and lift any held Alt/Win modifiers without sending Escape.
                    _dismiss_hotkey_modifiers(config)
                    with kb.pressed(Key.ctrl):
                        kb.press("v")
                        kb.release("v")
                    pasted = True
                except Exception:
                    _logger.warning("Clipboard paste failed; text remains on clipboard", exc_info=True)

        if config.sound_effects:
            play_sound("complete")

        # Restore the user's previous clipboard once Windows has had a
        # moment to deliver the paste, unless the user copied something newer
        # in the meantime. If we didn't paste, leave our text on the clipboard.
        if pasted and previous is not None and previous != text:
            def _restore_clipboard() -> None:
                try:
                    time.sleep(0.4)
                    if pyperclip.paste() == text:
                        pyperclip.copy(previous)
                except Exception:
                    _logger.debug("Failed to restore previous clipboard", exc_info=True)
            import threading
            threading.Thread(target=_restore_clipboard, name="cld-clip-restore", daemon=True).start()

        return True
    except Exception:
        if config.sound_effects:
            play_sound("error")
        _logger.warning("Clipboard output failed", exc_info=True)
        return False
