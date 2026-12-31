"""Runtime daemon service for CLD."""

from __future__ import annotations

import copy
import logging
import os
import queue
import re
import threading
import time
from collections import deque
from dataclasses import asdict
from typing import Callable, Optional

from cld.config import Config
from cld.engine_factory import build_engine
from cld.engines import STTEngine
from cld.errors import EngineError, HotkeyError, RecorderError
from cld.hotkey import HotkeyListener
from cld.keyboard import _output_via_clipboard, live_typer, output_text, release_modifiers
from cld.recorder import AudioRecorder, RecorderConfig
from cld.runtime import apply_dark_title_bar
from cld.sounds import play_sound
from cld.vad import VadGate, has_speech
from cld.window import get_active_window, WindowInfo
from cld.model_manager import ModelManager

import numpy as np
import tkinter as tk

# Optional UI imports
try:
    from cld.ui.overlay import STTOverlay
    _OVERLAY_AVAILABLE = True
except ImportError:
    _OVERLAY_AVAILABLE = False

try:
    from cld.ui.tray import TrayIcon, is_tray_available
    _TRAY_AVAILABLE = is_tray_available()
except ImportError:
    _TRAY_AVAILABLE = False

try:
    from cld.ui.settings_popup import SettingsPopup
    from cld.ui.settings_dialog import SettingsDialog
    _SETTINGS_AVAILABLE = True
except ImportError:
    _SETTINGS_AVAILABLE = False

try:
    from cld.ui.model_dialog import ModelSetupDialog
    _MODEL_DIALOG_AVAILABLE = True
except ImportError:
    _MODEL_DIALOG_AVAILABLE = False


# Non-speech stage directions / blank tokens emitted by Whisper on noise or pauses.
_BRACKET_OR_STAR_TOKEN_RE = re.compile(r"^(?:\[[^\[\]]+\]|\*[^*]+\*)$")
_PAREN_STAGE_DIRECTION_RE = re.compile(
    r"^\(\s*(?:"
    r"blank[_ ]audio|music|applause|laughter|laughs|laughing|inaudible|silence|"
    r"sigh|sighs|sighing|cough|coughs|coughing|clears throat|cheering|static|"
    r"wind|noise|background noise|bell|beep|buzz|click|footsteps|groans|gasps|"
    r"sniffs|panting|yawning|humming|whistling|singing|foreign language|"
    r"speaking [a-z ]+"
    r")\s*\)[.,!?]*$",
    re.IGNORECASE,
)


# Shorter recordings are accidental taps and give no text.
_MIN_RECORDING_S = 0.2


def _is_non_speech_chunk(token: str) -> bool:
    stripped = token.strip()
    if not stripped:
        return True
    core = stripped.rstrip(".,!?;:")
    return bool(
        _BRACKET_OR_STAR_TOKEN_RE.match(core)
        or _PAREN_STAGE_DIRECTION_RE.match(stripped)
    )


def _speech_only(text: str) -> str:
    """Return transcribed speech, stripping non-speech tokens and punctuation-only hallucinations."""
    text = text.strip()
    if not text:
        return ""
    if _is_non_speech_chunk(text):
        return ""

    # Strip leading/trailing bracketed/asterisk/stage-direction annotations
    # (including repeated sequences like "[BLANK_AUDIO] [BLANK_AUDIO]").
    tokens = re.findall(r"\[[^\[\]]+\]|\([^()]+\)|\*[^*]+\*|\S+", text)
    while tokens and _is_non_speech_chunk(tokens[0]):
        tokens.pop(0)
    while tokens and _is_non_speech_chunk(tokens[-1]):
        tokens.pop()

    cleaned = " ".join(t.strip() for t in tokens if t.strip()).strip()
    # Reject lone punctuation hallucinations such as "." or "..." with no alphanumeric content.
    if not any(ch.isalnum() for ch in cleaned):
        return ""
    return cleaned


class STTDaemon:
    """Main daemon that coordinates all STT components."""

    def __init__(
        self,
        config: Optional[Config] = None,
        enable_overlay: bool = False,
        enable_tray: bool = True,
    ):
        """Initialize the daemon.

        Args:
            config: Configuration, or load from file if None.
            enable_overlay: Whether to show the GUI overlay.
            enable_tray: Whether to show the system tray icon.
        """
        self.config = (config or Config.load()).validate()
        self._running = False
        self._recording = False
        self._enable_overlay = enable_overlay and _OVERLAY_AVAILABLE
        self._enable_tray = enable_tray and _TRAY_AVAILABLE

        # Components
        self._recorder: Optional[AudioRecorder] = None
        self._engine: Optional[STTEngine] = None
        self._hotkey: Optional[HotkeyListener] = None
        self._overlay: Optional[STTOverlay] = None
        self._tray: Optional[TrayIcon] = None
        self._settings_popup: Optional[SettingsPopup] = None
        self._settings_dialog: Optional[SettingsDialog] = None

        # Recording state
        self._record_start_time: float = 0.0
        self._warned_max_recording: bool = False
        self._original_window: Optional[WindowInfo] = None
        # Type while speaking: the queue the recording in progress feeds its live thread.
        self._live_queue: Optional[queue.Queue] = None

        # Threading - use RLock to avoid deadlocks in nested callbacks
        self._lock = threading.RLock()
        # Transcription state protected by dedicated lock for thread-safety
        self._transcription_lock = threading.Lock()
        self._is_transcribing: bool = False
        self._logger = logging.getLogger(__name__)

        # Queue for callbacks that must run in main thread (e.g., tkinter dialogs)
        self._main_thread_queue: queue.Queue[Callable[[], None]] = queue.Queue()

        # Power state tracking
        self._suspended = False
        self._last_resume_time = 0.0  # Monotonic timestamp of last resume
        self._overlay_recreate_attempts = 0
        # Resume recovery runs on a worker thread so a slow Vulkan model
        # reload can't wedge the main loop (and with it the tray menu
        # callback queue + Ctrl+Shift+Space hotkey listener restart).
        self._resume_lock = threading.Lock()
        self._resume_in_progress = False
        self._last_setup_selected_model: Optional[str] = None

    def _init_components(self) -> bool:
        """Initialize all components.

        Returns:
            True if all components initialized successfully.
        """
        try:
            self._recorder = AudioRecorder(
                RecorderConfig(
                    sample_rate=self.config.sample_rate,
                    max_recording_seconds=self.config.max_recording_seconds,
                    device=self.config.recording.input_device or None,
                )
            )
            if not self._recorder.is_available():
                # Check for sounddevice import error
                from cld.recorder import get_sounddevice_import_error
                import_err = get_sounddevice_import_error()
                if import_err:
                    raise RecorderError(f"sounddevice import failed: {import_err}")
                raise RecorderError("No audio input device available")

            self._engine = build_engine(self.config)
            if not self._engine.is_available():
                raise EngineError(
                    "STT engine not available. Run setup to install dependencies."
                )

            self._hotkey = HotkeyListener(
                hotkey=self.config.hotkey,
                on_start=self._on_recording_start,
                on_stop=self._on_recording_stop,
                mode=self.config.mode,
            )
        except (RecorderError, EngineError, HotkeyError) as exc:
            self._logger.error("%s", exc)
            return False

        return True

    def get_audio_spectrum(self) -> list[float]:
        """Get current spectrum bands (32 floats, 0.0-1.0) for visualization."""
        if self._recorder and self._recording:
            return self._recorder.get_spectrum_bands()
        return [0.0] * 32

    def _message_to_state(self, message: str, clear: bool = False) -> str:
        """Map a status message to an overlay/tray state."""
        if "Recording" in message:
            return "recording"
        elif "Transcribing" in message:
            return "transcribing"
        elif "Ready" in message or "No speech" in message or "Too short" in message:
            return "ready"
        elif "failed" in message:
            return "error"
        elif clear:
            return "ready"
        return "ready"

    def _update_overlay_safe(self, state: str) -> None:
        """Update overlay from main thread only."""
        if self._overlay and self._overlay.has_window():
            try:
                self._overlay.set_state(state)
            except Exception:
                self._logger.debug("Failed to update overlay state", exc_info=True)

    def _set_overlay_live_text(self, committed: str, tentative: str) -> None:
        """Push live committed + tentative transcript preview to the floating overlay."""
        if self._overlay and hasattr(self._overlay, "set_live_text"):
            try:
                self._overlay.set_live_text(committed, tentative)
            except Exception:
                self._logger.debug("Failed to update overlay live preview", exc_info=True)

    def _update_tray_safe(self, state: str) -> None:
        """Update tray from main thread only."""
        if self._tray:
            try:
                tray_state_map = {
                    "ready": "ready",
                    "recording": "recording",
                    "transcribing": "processing",
                    "error": "ready",
                }
                self._tray.set_state(tray_state_map.get(state, "ready"))
            except Exception:
                self._logger.debug("Failed to update tray state", exc_info=True)

    def _print_status(self, message: str = "", clear: bool = False) -> None:
        """Print status on a single line, overwriting previous.

        Thread-safe: UI updates are queued for main thread execution.
        """
        output = "" if clear else message
        state = self._message_to_state(message, clear)

        # Queue UI updates for main thread (thread-safe for tkinter)
        if self._overlay:
            self._main_thread_queue.put(lambda s=state: self._update_overlay_safe(s))
        if self._tray:
            self._main_thread_queue.put(lambda s=state: self._update_tray_safe(s))

        # Print to console (with encoding fallback)
        try:
            print(f"\r{output:<60}\r", end="", flush=True)
        except UnicodeEncodeError:
            ascii_msg = output.encode("ascii", "replace").decode("ascii")
            print(f"\r{ascii_msg:<60}\r", end="", flush=True)

    def _on_recording_start(self):
        """Called when recording should start."""
        if self._suspended:
            self._logger.warning("Ignoring recording start during suspend/resume transition")
            return

        with self._transcription_lock:
            if self._is_transcribing:
                if self.config.sound_effects:
                    play_sound("warning")
                return

        with self._lock:
            if self._recording:
                return

            self._recording = True
            self._record_start_time = time.monotonic()
            self._warned_max_recording = False

            # Capture the active window
            self._original_window = get_active_window()

            # Start recording; with live typing the recording also feeds a live thread.
            self._live_queue = self._start_live() if self.config.engine.live_typing else None
            if self._recorder and self._recorder.start(live_queue=self._live_queue):
                self._print_status("● Recording...")
                if self.config.sound_effects:
                    play_sound("start")
            else:
                self._logger.error("Audio recorder failed to start")
                self._recording = False
                self._end_live(None)
                if self.config.sound_effects:
                    play_sound("error")

    def _start_live(self) -> Optional[queue.Queue]:
        """Start typing while the user speaks. None means transcribe after the recording as
        usual: output goes to the clipboard, the engine can't stream in its configuration,
        or no window takes the text."""
        if self.config.output_mode == "clipboard" or self._engine is None:
            return None
        stream = self._engine.open_stream(self.config.sample_rate)
        if stream is None:
            return None
        typer = live_typer(self._original_window)
        if typer is None:
            # Nothing to type into; close the stream cleanly off the hotkey thread.
            if hasattr(stream, "close"):
                stream.close()
            else:
                threading.Thread(target=stream.finish, daemon=True).start()
            return None
        # The hotkey is still down: held for push-to-talk, or just pressed in toggle mode. Its
        # modifiers must not turn the typed text into shortcuts (keyboard._VK_MASK).
        if self._hotkey and self.config.activation.mode == "push_to_talk":
            self._hotkey.suppress_repeats = True
        self._release_modifiers()
        live: queue.Queue = queue.Queue()
        threading.Thread(target=self._live_loop, args=(live, stream, typer, self._original_window),
                         name="cld-live", daemon=True).start()
        return live

    def _release_modifiers(self) -> None:
        try:
            release_modifiers()
        except OSError:
            self._logger.warning("Could not release the held keys", exc_info=True)

    def _end_live(self, audio: Optional[np.ndarray]) -> None:
        """End the live thread of the recording that just stopped. With the recording's
        audio it types the final text; with None (suspend, shutdown, failed start) it just
        stops. The recorder is already stopped, so no chunk follows this."""
        live, self._live_queue = self._live_queue, None
        if self._hotkey:
            self._hotkey.suppress_repeats = False
        if live is None:
            return
        if audio is not None:
            # In toggle mode the key that stopped the recording is still down.
            self._release_modifiers()
            with self._transcription_lock:
                self._is_transcribing = True
            self._print_status("◐ Transcribing...")
        live.put(("end", audio))

    @staticmethod
    def _apply_typer_update(typer, text: str, append_only: bool) -> None:
        """Invoke typer.update with append_only when supported (compatible with test doubles)."""
        try:
            typer.update(text, append_only=append_only)
        except TypeError:
            typer.update(text)

    def _live_loop(self, live: queue.Queue, stream, typer, window_info: Optional[WindowInfo]) -> None:
        """Feed the recording to the stream as it arrives and keep the typed text in step."""
        typing = True
        stable_mode = getattr(self.config.engine, "live_typing_mode", "stable") == "stable"
        vad_gate = VadGate(self.config.sample_rate)
        # Keep ~500 ms of rolling audio before VAD triggers so speech onset is never clipped,
        # while preventing silent holds from feeding room noise into live decoding.
        pre_speech: deque[np.ndarray] = deque(maxlen=8)
        self._set_overlay_live_text("", "")
        try:
            while True:
                items = [live.get()]
                while not live.empty():
                    items.append(live.get_nowait())
                if typing and hasattr(typer, "poll_caret_guard"):
                    try:
                        typer.poll_caret_guard()
                    except Exception:
                        self._logger.debug("Caret guard poll failed", exc_info=True)
                chunks = [c for c in items if not isinstance(c, tuple)]
                if chunks and stream is not None:
                    feed_parts: list[np.ndarray] = []
                    for c in chunks:
                        if vad_gate.speech_detected:
                            feed_parts.append(c)
                        else:
                            pre_speech.append(c)
                            if vad_gate.accept(c):
                                feed_parts.extend(pre_speech)
                                pre_speech.clear()
                    if feed_parts:
                        try:
                            raw_committed, raw_tentative = stream.feed(np.concatenate(feed_parts))
                        except Exception:
                            self._logger.exception("Live transcription failed; transcribing after the recording")
                            if hasattr(stream, "close"):
                                stream.close()
                            stream = None
                        else:
                            committed = _speech_only(raw_committed)
                            tentative = _speech_only(raw_tentative)
                            self._set_overlay_live_text(committed, tentative)
                            if typing:
                                editor_text = (
                                    committed
                                    if stable_mode
                                    else " ".join(p for p in (committed, tentative) if p)
                                )
                                if editor_text or not stable_mode:
                                    try:
                                        self._apply_typer_update(
                                            typer, editor_text, append_only=stable_mode
                                        )
                                    except OSError as e:
                                        self._logger.warning("Live typing stopped: %s", e)
                                        typing = False
                if isinstance(items[-1], tuple):
                    break
            audio = items[-1][1]
            if audio is None:
                if stream is not None and hasattr(stream, "close"):
                    stream.close()
                self._set_overlay_live_text("", "")
                return
            too_short = len(audio) < int(_MIN_RECORDING_S * self.config.sample_rate)
            speech_present = not too_short and (
                vad_gate.flush() or has_speech(audio, self.config.sample_rate)
            )
            if not speech_present:
                if stream is not None and hasattr(stream, "close"):
                    stream.close()
                text = ""
            elif stream is not None:
                text = _speech_only(stream.finish())
            else:
                text = _speech_only(self._engine.transcribe(audio, self.config.sample_rate))
            self._set_overlay_live_text(text, "")
            self._logger.info("Live typing final text: %r", text)
            if typing:
                try:
                    self._apply_typer_update(typer, text, append_only=stable_mode)
                except OSError as e:
                    self._logger.warning("Final live typing failed: %s", e)
                    typing = False
            if not text:
                self._print_status("○ Too short" if too_short else "○ No speech detected")
                if self.config.sound_effects:
                    play_sound("warning")
            elif typing:
                self._print_status("✓ Ready")
                if self.config.sound_effects:
                    play_sound("complete")
            elif typer.typed:
                # Part of the text is in a window that lost the focus; don't type the rest elsewhere.
                _output_via_clipboard(text, self.config, paste=False)
                self._notify("The window lost the focus while CLD typed; the text is on the clipboard.")
                self._print_status("✓ Ready")
            elif output_text(text, window_info, self.config):
                self._print_status("✓ Ready")
            else:
                self._print_status("✗ Output failed")
        except Exception:
            self._logger.exception("Live typing failed")
            self._print_status(clear=True)
        finally:
            with self._transcription_lock:
                self._is_transcribing = False

    def _on_recording_stop(self):
        """Called when recording should stop."""
        audio = None
        window_info = None
        with self._lock:
            if not self._recording:
                return

            self._recording = False

            # Stop recording
            if self._recorder:
                audio = self._recorder.stop()
            window_info = self._original_window

            if self.config.sound_effects:
                play_sound("stop")

            if self._live_queue is not None:
                self._end_live(audio if audio is not None else np.zeros(0, np.float32))
                return

        # Check if we have audio to transcribe
        # Minimum 200ms recording to filter accidental taps (but allow short words)
        min_samples = int(_MIN_RECORDING_S * self.config.sample_rate)

        if audio is not None and len(audio) >= min_samples:
            with self._transcription_lock:
                if self._is_transcribing:
                    if self.config.sound_effects:
                        play_sound("warning")
                    return
                self._is_transcribing = True
            self._print_status("◐ Transcribing...")
            threading.Thread(
                target=self._do_transcription,
                args=(audio, window_info),
                daemon=True,
            ).start()
        elif audio is not None and len(audio) > 0:
            # Too short - likely accidental tap
            self._logger.debug("Recording too short (%d samples, need %d)", len(audio), min_samples)
            self._print_status("○ Too short")
            if self.config.sound_effects:
                play_sound("warning")
        else:
            if self.config.sound_effects:
                play_sound("warning")
            self._print_status(clear=True)

    def _do_transcription(self, audio, window_info: Optional[WindowInfo]) -> None:
        """Perform transcription in background thread."""
        try:
            if not self._engine:
                return

            if not has_speech(audio, self.config.sample_rate):
                self._logger.debug("Silero VAD detected no speech; skipping transcription")
                self._print_status("○ No speech detected")
                if self.config.sound_effects:
                    play_sound("warning")
                return

            text = _speech_only(self._engine.transcribe(audio, self.config.sample_rate))
            self._logger.debug("Transcription result: %r", text)

            if text:
                self._logger.info("Outputting text: %r to window: %s", text, window_info)
                if not output_text(text, window_info, self.config):
                    self._logger.warning("Failed to output transcription")
                    self._print_status("✗ Output failed")
                    if self.config.sound_effects:
                        play_sound("error")
                else:
                    self._print_status("✓ Ready")
            else:
                self._print_status("○ No speech detected")
                if self.config.sound_effects:
                    play_sound("warning")
        except (KeyboardInterrupt, SystemExit):
            # Cleanup before re-raising to ensure state is consistent
            with self._transcription_lock:
                self._is_transcribing = False
            raise
        except Exception:
            self._logger.exception("Transcription failed")
            self._print_status(clear=True)
        finally:
            with self._transcription_lock:
                self._is_transcribing = False

    def _check_max_recording_time(self):
        """Check if max recording time has been reached."""
        if not self._recording:
            return

        elapsed = time.monotonic() - self._record_start_time
        max_seconds = self.config.max_recording_seconds

        if max_seconds > 30 and not self._warned_max_recording and elapsed >= max_seconds - 30:
            self._warned_max_recording = True
            if self.config.sound_effects:
                play_sound("warning")

        # Auto-stop at max
        if elapsed >= max_seconds:
            self._on_recording_stop()

    def _on_settings_click(self):
        """Called when overlay gear button is clicked."""
        if not _SETTINGS_AVAILABLE or not self._overlay or not self._overlay.has_window():
            return

        # Toggle popup visibility
        if self._settings_popup and self._settings_popup.is_visible():
            self._settings_popup.hide()
        else:
            self._settings_popup = SettingsPopup(
                parent=self._overlay.get_root(),
                config=self.config,
                on_settings_click=self._on_full_settings_click,
                on_change=self._on_config_change,
                on_hide_overlay=self._on_hide_overlay,
            )
            self._settings_popup.show()

    def _show_settings_dialog(self):
        """Show the full settings dialog (singleton - only one instance)."""
        self._logger.info("_show_settings_dialog called")
        if not _SETTINGS_AVAILABLE:
            self._logger.warning("Settings not available")
            return

        # Check if dialog already visible (singleton pattern)
        if self._settings_dialog and self._settings_dialog.is_visible():
            self._logger.info("Settings dialog already open, bringing to front")
            self._settings_dialog.bring_to_front()
            return

        parent = self._overlay.get_root() if self._overlay else None
        self._logger.info("Creating SettingsDialog with parent=%s", parent)
        try:
            # Hand the dialog a DEEP COPY of the config. It mutates that copy
            # and returns it via on_save; the daemon performs the transaction
            # and persists. A failed engine switch can therefore never corrupt
            # the live self.config.
            self._settings_dialog = SettingsDialog(
                parent=parent,
                config=copy.deepcopy(self.config),
                on_save=self._on_config_change,
                on_hotkey_suppress=self._suppress_hotkey,
                on_hotkey_restore=self._restore_hotkey,
            )
            self._settings_dialog.show()
            self._logger.info("SettingsDialog shown")
        except Exception as e:
            self._logger.error("Failed to show settings dialog: %s", e, exc_info=True)

    def _suppress_hotkey(self):
        """Temporarily stop the hotkey listener (for key scanning)."""
        if self._hotkey and self._hotkey.is_running():
            self._logger.info("Suppressing hotkey listener for key scanning")
            self._hotkey.stop()

    def _restore_hotkey(self):
        """Restore the hotkey listener after key scanning if activation is enabled."""
        if self._hotkey and not self._hotkey.is_running() and self.config.activation.enabled:
            self._logger.info("Restoring hotkey listener")
            self._hotkey.start()

    def _on_full_settings_click(self):
        """Called when 'All Settings' is clicked in popup."""
        self._show_settings_dialog()

    def _on_hide_overlay(self):
        """Called when 'Hide Overlay' is clicked in popup."""
        if self._settings_popup and self._settings_popup.is_visible():
            self._settings_popup.hide()
        if self._overlay:
            self._overlay.hide()
            if self._tray:
                self._tray.set_overlay_visible(False)

    def _on_tray_settings_click(self):
        """Called when 'Settings' is clicked in tray menu."""
        # Schedule on main thread since tkinter requires main thread
        self._logger.info("Tray Settings clicked, queueing settings dialog")
        self._main_thread_queue.put(self._show_settings_dialog)
        self._logger.info("Settings dialog queued, queue size: %d", self._main_thread_queue.qsize())

    def _on_config_change(self, new_config: Config):
        """Apply a configuration change transactionally.

        If the engine config changed (type/model/language or Whisper hardware
        flags), the new engine is built and loaded FIRST; only on success do
        we swap ``_engine``, unload the old one, and persist the new config.
        On any failure the old engine and old config stay active (nothing is
        persisted, ``_engine`` is never left unloaded).

        Non-engine changes (hotkey, output, recording) are adopted + persisted
        directly. The hotkey listener is always restarted with the now-active
        config.
        """
        self._logger.info("Configuration change requested")
        new_config = new_config.validate()
        old_device = self.config.recording.input_device
        hotkey_changed = (
            self.config.hotkey != new_config.hotkey
            or self.config.mode != new_config.mode
            or self.config.activation.enabled != new_config.activation.enabled
        )
        engine_changed = self._engine_config_differs(self.config, new_config)

        # Cancel any active recording before replacing the engine or hotkey listener
        # so push-to-talk release events cannot get orphaned on the old listener.
        if (hotkey_changed or engine_changed) and self._recording:
            with self._lock:
                if self._recording:
                    self._recording = False
                    if self._recorder:
                        self._recorder.stop()
                    self._end_live(None)
                    self._print_status("✓ Ready")

        if engine_changed:
            if not self._switch_engine(new_config):
                # Keep old engine + old config. Restart hotkey with the still
                # unchanged config so the listener stays alive.
                self._logger.error(
                    "Engine switch failed; keeping previous engine and config"
                )
                self._print_status("Engine switch failed")
                self._notify("Engine switch failed - kept the previous engine.", "CLD")
                self._restart_hotkey()
                return
            # _switch_engine set self._engine, self.config, updated overlay, and persisted.
        else:
            self.config = new_config
            if self._overlay:
                self._overlay.set_config(self.config)
            new_config.save()

        if self._recorder:
            self._recorder.set_max_recording_seconds(self.config.max_recording_seconds)
            if self.config.recording.input_device != old_device:
                # Move the pre-roll stream, and a recording in progress, to the new
                # microphone. prime() only opens a stream if none is running.
                self._recorder.switch_device(self.config.recording.input_device or None)
                if not self._recorder.prime():
                    self._logger.warning("Failed to prime audio on the new input device")

        self._restart_hotkey()

    @staticmethod
    def _engine_config_differs(old: Config, new: Config) -> bool:
        """True if any engine-affecting field changed (requires rebuild)."""
        old_d = asdict(old.engine)
        new_d = asdict(new.engine)
        for live_only_key in ("live_typing", "live_typing_mode"):
            old_d.pop(live_only_key, None)
            new_d.pop(live_only_key, None)
        return old_d != new_d

    def _restart_hotkey(self) -> None:
        """Recreate the hotkey listener from the active config."""
        if not self._hotkey:
            return
        self._hotkey.stop()
        self._hotkey = HotkeyListener(
            hotkey=self.config.hotkey,
            on_start=self._on_recording_start,
            on_stop=self._on_recording_stop,
            mode=self.config.mode,
        )
        if self.config.activation.enabled:
            self._hotkey.start()

    _ENGINE_LABELS = {"gigaam": "GigaAM v2"}

    def _notify(self, message: str, title: str = "CLD") -> None:
        """Best-effort tray balloon. No-op if the tray isn't up.

        TrayIcon.notify already swallows backend errors, so no guard here.
        """
        if self._tray is not None:
            self._tray.notify(message, title)

    def _switch_engine(self, new_config: Config) -> bool:
        """Build + load the new engine, then swap, unload old, and persist.

        Returns True on success. On any failure the previous engine stays
        loaded and active and nothing is persisted.
        """
        engine_type = new_config.engine.type
        model_name = new_config.engine.model

        # 1. Ensure the new engine's model is installed; offer download first.
        mm = ModelManager()
        if not mm.is_engine_model_available(engine_type, model_name):
            self._logger.info(
                "Model %s/%s not installed; offering setup dialog", engine_type, model_name
            )
            self._last_setup_selected_model = None
            if not self._show_model_setup_dialog(
                mm, engine=engine_type, model_name=model_name, persist=False,
                parent=self._active_tk_parent(),
            ):
                self._logger.warning("Model not installed; aborting engine switch")
                return False
            chosen = self._last_setup_selected_model
            if chosen and chosen != model_name:
                model_name = chosen
                new_config.engine.model = chosen
                new_config = new_config.validate()

        # 2. Build the new engine.
        try:
            new_engine = build_engine(new_config)
        except Exception:
            self._logger.exception("build_engine failed during switch")
            return False
        if not new_engine.is_available():
            err = new_engine.get_last_error() if hasattr(new_engine, "get_last_error") else None
            self._logger.error("New engine not available: %s", err)
            return False

        # 3. Load the new engine BEFORE touching the running one.
        try:
            if not new_engine.load_model():
                err = (
                    new_engine.get_last_error()
                    if hasattr(new_engine, "get_last_error") else None
                )
                self._logger.error("New engine failed to load: %s", err)
                return False
        except Exception:
            self._logger.exception("New engine load_model raised during switch")
            return False

        # 4. Commit: swap, unload old, persist new config.
        old_engine = self._engine
        self._engine = new_engine
        self.config = new_config
        if self._overlay:
            self._overlay.set_config(self.config)
        if old_engine is not None and hasattr(old_engine, "unload_model"):
            try:
                old_engine.unload_model()
            except Exception:
                self._logger.debug("Old engine unload failed", exc_info=True)
        new_config.save()
        self._logger.info("Engine switched to %s/%s and config persisted",
                          engine_type, model_name)
        self._print_status("✓ Ready")
        # Visible confirmation - the switch is otherwise silent when the model
        # was already on disk (no download dialog shown).
        label = self._ENGINE_LABELS.get(engine_type, engine_type)
        self._notify(f"Now using {label}  ·  {model_name}", "CLD engine switched")
        return True

    def _on_tray_show_overlay(self):
        """Show the overlay from tray menu."""
        def do_show():
            if self._overlay:
                self._overlay._running = True  # Resume animation
                self._overlay.reset_position()  # Reset to center on show
                self._overlay.unhide()
                if self._tray:
                    self._tray.set_overlay_visible(True)
        self._main_thread_queue.put(do_show)

    def _on_tray_hide_overlay(self):
        """Hide the overlay from tray menu."""
        def do_hide():
            if self._settings_popup and self._settings_popup.is_visible():
                self._settings_popup.hide()
            if self._overlay:
                self._overlay.hide()
                if self._tray:
                    self._tray.set_overlay_visible(False)
        self._main_thread_queue.put(do_hide)

    def _on_tray_exit(self):
        """Exit the application from tray menu."""
        self._running = False

    def _on_tray_about_click(self):
        """Called when 'About CLD' is clicked in tray menu."""
        self._logger.info("Tray About clicked, queueing about dialog")
        self._main_thread_queue.put(self._show_about_dialog)

    def _show_about_dialog(self):
        """Show the about dialog (must run in main thread)."""
        self._logger.info("_show_about_dialog called")
        try:
            import webbrowser
            from PIL import Image, ImageTk
            from cld.ui import get_app_icon_path

            parent = self._overlay.get_root() if self._overlay else None

            # Colors (dark theme)
            bg = "#1a1a1a"
            text = "#ffffff"
            text_dim = "#888888"
            accent = "#4a9eff"

            # Create dialog as Toplevel (uses existing Tk root)
            # Need a valid parent for Toplevel to avoid orphan Tk() window
            temp_root = None
            if parent:
                dialog = tk.Toplevel(parent)
            else:
                # No parent - create hidden temp root
                temp_root = tk.Tk()
                temp_root.withdraw()
                dialog = tk.Toplevel(temp_root)

            dialog.title("About CLD")
            dialog.configure(bg=bg)
            dialog.resizable(False, False)

            # Size and center
            width, height = 360, 300
            x = (dialog.winfo_screenwidth() - width) // 2
            y = (dialog.winfo_screenheight() - height) // 2
            dialog.geometry(f"{width}x{height}+{x}+{y}")

            # Toolwindow style (no minimize/maximize)
            dialog.attributes("-toolwindow", True)
            dialog.attributes("-topmost", True)

            # Set dark title bar on Windows 10/11
            apply_dark_title_bar(dialog)

            # Set window icon
            icon_path = get_app_icon_path()
            icon_photo = None
            logo_photo = None
            if icon_path.exists():
                try:
                    icon_img = Image.open(icon_path)
                    icon_photo = ImageTk.PhotoImage(icon_img)
                    dialog.iconphoto(True, icon_photo)

                    # Also prepare logo for display (64x64)
                    logo_img = icon_img.resize((64, 64), Image.Resampling.LANCZOS)
                    logo_photo = ImageTk.PhotoImage(logo_img)
                except Exception as e:
                    self._logger.warning("Failed to load icon: %s", e)

            # Content
            content = tk.Frame(dialog, bg=bg)
            content.pack(fill=tk.BOTH, expand=True, padx=20, pady=20)

            # Display logo if available
            if logo_photo:
                logo_label = tk.Label(content, image=logo_photo, bg=bg)
                logo_label.image = logo_photo  # Keep reference
                logo_label.pack(pady=(0, 12))

            # Title
            tk.Label(
                content,
                text="ClaudeCli-Dictate (CLD)",
                font=("Segoe UI Semibold", 14),
                fg=text,
                bg=bg,
            ).pack(pady=(0, 8))

            # Version
            from cld import __version__
            tk.Label(
                content,
                text=f"Version {__version__}",
                font=("Segoe UI", 10),
                fg=text_dim,
                bg=bg,
            ).pack()

            # Description
            tk.Label(
                content,
                text="Local multilingual speech-to-text\nPowered by GigaAM v2 and Silero VAD",
                font=("Segoe UI", 10),
                fg=text_dim,
                bg=bg,
                justify=tk.CENTER,
            ).pack(pady=(8, 12))

            # Author
            tk.Label(
                content,
                text="Author: MarvinFS (2026)",
                font=("Segoe UI", 10),
                fg=text,
                bg=bg,
            ).pack()

            # GitHub link - clickable "View on GitHub" text
            def open_github(event=None):
                """Open GitHub URL in browser."""
                try:
                    webbrowser.open("https://github.com/MarvinFS/CLD")
                except Exception as ex:
                    self._logger.error("Failed to open URL: %s", ex)

            link = tk.Label(
                content,
                text="View on GitHub",
                font=("Segoe UI", 10, "underline"),
                fg=accent,
                bg=bg,
                cursor="hand2",
            )
            link.pack(pady=(4, 0))
            link.bind("<Button-1>", open_github)
            link.bind("<Enter>", lambda e: link.config(fg="#6cb5ff"))  # Lighter on hover
            link.bind("<Leave>", lambda e: link.config(fg=accent))

            # Close handler that cleans up temp_root
            def close_dialog():
                dialog.destroy()
                if temp_root:
                    temp_root.destroy()

            # Close on Escape
            dialog.bind("<Escape>", lambda e: close_dialog())
            dialog.protocol("WM_DELETE_WINDOW", close_dialog)

            # Focus the dialog
            dialog.focus_force()

            self._logger.info("About dialog shown")
        except Exception as e:
            self._logger.error("Failed to show about dialog: %s", e, exc_info=True)

    def _on_overlay_close(self):
        """Called when overlay is closed (hidden) by user."""
        # Overlay is just hidden, not destroyed - keep the reference
        if self._tray:
            self._tray.set_overlay_visible(False)

    def _on_power_suspend(self):
        """Called when system is about to suspend (sleep/hibernate).

        Cleanly shuts down audio and hotkey components that will break
        across a sleep/wake cycle.
        """
        self._logger.info("System suspending, shutting down components")
        self._suspended = True

        # Cancel active recording if any
        with self._lock:
            if self._recording:
                self._recording = False
                if self._recorder:
                    self._recorder.stop()
                self._end_live(None)

        # Shut down audio stream cleanly before sleep
        if self._recorder:
            self._recorder.shutdown()

        # Stop hotkey listener (pynput listener breaks across sleep)
        if self._hotkey:
            self._hotkey.stop()

        # Unload whisper model to free Vulkan/GPU resources before sleep.
        # GPU handles (Vulkan device, memory, command buffers) become
        # corrupted across sleep/wake and cause native segfaults.
        if self._engine and hasattr(self._engine, 'unload_model'):
            self._engine.unload_model()

    def _start_shutdown_ipc(self) -> None:
        """Start the background thread that listens for `cld stop` IPC.

        Two channels supported:
          * Named pipe ``\\\\.\\pipe\\CLD-<scope>-shutdown`` - preferred
            because it doesn't poll the filesystem.
          * Sentinel file at LOCALAPPDATA/CLD/daemon.shutdown - filesystem
            fallback, polled at 1 Hz.
        """
        from cld.daemon import (
            SHUTDOWN_PIPE_NAME,
            get_shutdown_flag_path,
        )

        def _serve_pipe() -> None:
            if os.name != "nt":
                return
            import ctypes
            from ctypes import wintypes

            PIPE_ACCESS_DUPLEX = 0x00000003
            PIPE_TYPE_MESSAGE = 0x00000004
            PIPE_READMODE_MESSAGE = 0x00000002
            PIPE_WAIT = 0x00000000
            PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
            PIPE_UNLIMITED_INSTANCES = 255
            INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

            kernel32 = ctypes.windll.kernel32
            CreateNamedPipeW = kernel32.CreateNamedPipeW
            CreateNamedPipeW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                wintypes.DWORD, wintypes.LPVOID,
            ]
            CreateNamedPipeW.restype = wintypes.HANDLE
            ConnectNamedPipe = kernel32.ConnectNamedPipe
            ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
            ConnectNamedPipe.restype = wintypes.BOOL
            DisconnectNamedPipe = kernel32.DisconnectNamedPipe
            DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
            DisconnectNamedPipe.restype = wintypes.BOOL
            ReadFile = kernel32.ReadFile
            ReadFile.argtypes = [
                wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
            ]
            ReadFile.restype = wintypes.BOOL
            CloseHandle = kernel32.CloseHandle
            CloseHandle.argtypes = [wintypes.HANDLE]
            CloseHandle.restype = wintypes.BOOL

            while self._running:
                handle = CreateNamedPipeW(
                    SHUTDOWN_PIPE_NAME,
                    PIPE_ACCESS_DUPLEX,
                    PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT
                    | PIPE_REJECT_REMOTE_CLIENTS,
                    PIPE_UNLIMITED_INSTANCES,
                    512, 512, 0, None,
                )
                if not handle or handle == INVALID_HANDLE_VALUE:
                    self._logger.debug("CreateNamedPipeW failed; sleeping")
                    time.sleep(1.0)
                    continue
                try:
                    # ConnectNamedPipe blocks until a client connects.
                    ConnectNamedPipe(handle, None)
                    buf = (ctypes.c_char * 64)()
                    read = wintypes.DWORD(0)
                    ReadFile(handle, buf, 64, ctypes.byref(read), None)
                    msg = buf.raw[: read.value].decode("utf-8", "replace").strip()
                    if msg.lower().startswith("shutdown"):
                        self._logger.info("Shutdown received via IPC pipe")
                        self._running = False
                        break
                finally:
                    try:
                        DisconnectNamedPipe(handle)
                    except OSError:
                        pass
                    try:
                        CloseHandle(handle)
                    except OSError:
                        pass

        def _watch_flag_file() -> None:
            flag = get_shutdown_flag_path()
            # Clear any stale flag from a previous run.
            try:
                if flag.exists():
                    flag.unlink()
            except OSError:
                pass
            while self._running:
                try:
                    if flag.exists():
                        self._logger.info("Shutdown sentinel detected at %s", flag)
                        try:
                            flag.unlink()
                        except OSError:
                            pass
                        self._running = False
                        return
                except OSError:
                    pass
                time.sleep(1.0)

        threading.Thread(target=_serve_pipe, name="cld-ipc-pipe", daemon=True).start()
        threading.Thread(target=_watch_flag_file, name="cld-ipc-flag", daemon=True).start()

    def _on_power_resume(self):
        """Called when system resumes from sleep/hibernate.

        Dispatches the heavy recovery work to a background thread so the
        main loop keeps draining ``_main_thread_queue`` (tray menu actions,
        Exit) while a slow Vulkan model reload runs. Previously this ran
        inline and could pin the main loop for 10+ seconds, during which
        every tray menu click looked broken.
        """
        now = time.monotonic()
        if now - self._last_resume_time < 10.0:
            self._logger.debug("Ignoring duplicate power resume (%.1fs since last)", now - self._last_resume_time)
            return
        self._last_resume_time = now

        with self._resume_lock:
            if self._resume_in_progress:
                self._logger.debug("Resume worker already running, skipping new trigger")
                return
            self._resume_in_progress = True

        self._logger.info("System resumed from sleep, dispatching recovery worker")
        threading.Thread(
            target=self._do_power_resume,
            name="cld-resume-worker",
            daemon=True,
        ).start()

    def _do_power_resume(self):
        """Run resume recovery on a worker thread. See _on_power_resume."""
        self._suspended = True
        try:
            # If suspend callback was missed (common - Windows suspends before
            # tkinter processes messages), cancel any recording and free stale
            # GPU/Vulkan handles before re-initializing components.
            with self._lock:
                if self._recording:
                    self._recording = False
                    if self._recorder:
                        self._recorder.stop()
                    self._end_live(None)

            if self._engine and hasattr(self._engine, 'unload_model'):
                try:
                    self._engine.unload_model()
                except Exception:
                    self._logger.error("unload_model failed during resume", exc_info=True)

            # 1. Audio recovery: shutdown old handles, wait for PortAudio, re-prime
            if self._recorder:
                try:
                    self._recorder.shutdown()
                    time.sleep(0.5)  # Let PortAudio release device handles
                    if not self._recorder.prime():
                        self._logger.warning("Failed to re-prime audio after resume; will retry on next recording")
                except Exception:
                    self._logger.error("Audio recovery failed during resume", exc_info=True)

            # 2. Reload STT model BEFORE re-enabling hotkeys so immediate post-wake
            # dictation finds a live engine and never races model reload.
            if self._engine and hasattr(self._engine, 'load_model'):
                try:
                    self._logger.info("Reloading STT model after resume")
                    if not self._engine.load_model():
                        self._logger.error("Failed to reload STT model after resume")
                except Exception:
                    self._logger.error("Model reload failed during resume", exc_info=True)

            # 3. Hotkey recovery: restart pynput listener, then probe it.
            # Honour config.activation.enabled here so toggling the setting
            # off doesn't get silently re-enabled on every wake.
            if self._hotkey:
                try:
                    self._hotkey.stop()
                    if not self.config.activation.enabled:
                        self._logger.info("Hotkey stays stopped after resume (activation.enabled=False)")
                    else:
                        started = self._hotkey.start()
                        if not started or not self._hotkey.is_running():
                            self._logger.warning("Hotkey listener not alive after restart, recreating")
                            try:
                                self._hotkey = HotkeyListener(
                                    hotkey=self.config.hotkey,
                                    on_start=self._on_recording_start,
                                    on_stop=self._on_recording_stop,
                                    mode=self.config.mode,
                                )
                                self._hotkey.start()
                                if not self._hotkey.is_running():
                                    self._logger.error("Recreated hotkey listener also not alive")
                            except Exception:
                                self._logger.error("Failed to recreate hotkey listener", exc_info=True)
                except Exception:
                    self._logger.error("Hotkey recovery failed during resume", exc_info=True)

            # 4. Tray recovery - hardened stop()/start() now force-removes
            # ghost icons via Shell_NotifyIcon(NIM_DELETE) even when
            # pystray's mainloop thread is wedged.
            if self._tray:
                try:
                    self._tray.restart()
                except Exception:
                    self._logger.error("Tray restart failed during resume", exc_info=True)

            # 5. Reset overlay recreation counter
            self._overlay_recreate_attempts = 0

            # 6. Accept new recordings and update status
            self._suspended = False
            self._print_status("Ready")
            self._logger.info("Resume recovery complete")
        finally:
            self._suspended = False
            with self._resume_lock:
                self._resume_in_progress = False

    def _active_model_name(self, engine: Optional[str] = None) -> str:
        """Resolve the active model name."""
        return self.config.engine.model

    def _active_tk_parent(self):
        """Find a live Tk window to parent a nested dialog to.

        Prefer the open settings dialog (the engine switch is driven from it),
        then the overlay root. Returns None when nothing is up (first run),
        in which case the model dialog creates its own root - safe because no
        other Tk root exists yet.
        """
        if self._settings_dialog is not None:
            try:
                win = self._settings_dialog.get_window()
                if win is not None:
                    return win
            except Exception:
                pass
        if self._overlay is not None:
            try:
                return self._overlay.get_root()
            except Exception:
                pass
        return None

    def _show_model_setup_dialog(
        self,
        model_manager: ModelManager,
        engine: Optional[str] = None,
        model_name: Optional[str] = None,
        persist: bool = True,
        parent=None,
    ) -> bool:
        """Show the engine-aware model setup dialog.

        Args:
            model_manager: ModelManager instance.
            engine: Engine to install for (defaults to current config engine).
            model_name: Model to install (defaults to active model for engine).
            persist: If True (first-run) the dialog persists the selected model
                to config. If False (transactional switch) it must NOT persist;
                the daemon persists after the new engine loads.

        Returns:
            True if the model is ready, False if user cancelled / failed.
        """
        if not _MODEL_DIALOG_AVAILABLE:
            return False

        engine = engine or self.config.engine.type
        if model_name is None:
            model_name = self._active_model_name(engine)

        dialog = ModelSetupDialog(
            model_manager=model_manager,
            model_name=model_name,
            engine=engine,
            persist_config=persist,
            parent=parent,
        )
        ok = dialog.show()
        self._last_setup_selected_model = dialog.selected_model
        return ok

    def _print_manual_download_instructions(self, model_manager: ModelManager) -> None:
        """Print manual download instructions to console (engine-aware)."""
        from cld.model_manager import get_models

        engine = self.config.engine.type
        model_name = self._active_model_name(engine)
        print("\n" + "=" * 60, flush=True)
        print("MODEL SETUP REQUIRED", flush=True)
        print("=" * 60, flush=True)
        print(f"\nModel '{model_name}' ({engine}) is not installed.", flush=True)
        print("\nDownload manually from:", flush=True)
        for name, info in get_models(engine).items():
            url = model_manager.get_engine_download_url(engine, name)
            print(f"  {name} ({info.get('size', '?')}): {url}", flush=True)
        print(f"\nModels are cached in: {model_manager._models_dir}", flush=True)
        print("=" * 60 + "\n", flush=True)

    def _try_recreate_overlay(self):
        """Attempt to recreate the overlay after it was destroyed.

        Limited to 3 attempts to avoid infinite recreation loops.
        """
        if not self._enable_overlay:
            return
        if self._overlay_recreate_attempts >= 3:
            self._logger.warning("Overlay recreation limit reached, continuing headless")
            return

        self._overlay_recreate_attempts += 1
        self._logger.info("Attempting overlay recreation (attempt %d/3)", self._overlay_recreate_attempts)
        time.sleep(1)

        try:
            self._overlay = STTOverlay(
                on_close=self._on_overlay_close,
                on_settings=self._on_settings_click,
                get_audio_spectrum=self.get_audio_spectrum,
                config=self.config,
                on_power_resume=self._on_power_resume,
                on_power_suspend=self._on_power_suspend,
            )
            self._overlay.show()
            self._overlay_recreate_attempts = 0
            self._logger.info("Overlay recreated successfully")
        except Exception:
            self._logger.warning("Overlay recreation failed", exc_info=True)
            self._overlay = None

    def run(self):
        """Run the daemon main loop."""
        print(f"Hotkey: {self.config.hotkey}", flush=True)
        print(f"Engine: {self.config.engine.type}", flush=True)
        print(f"Mode: {self.config.mode}", flush=True)
        print(f"Overlay: {self._enable_overlay}", flush=True)
        print(f"Tray: {self._enable_tray}", flush=True)

        if not self._init_components():
            raise SystemExit(1)

        # Check model availability before loading (engine-aware)
        model_manager = ModelManager()  # ModelManager.__init__ calls setup_model_cache()
        engine_type = self.config.engine.type
        model_name = self._active_model_name(engine_type)

        if not model_manager.is_engine_model_available(engine_type, model_name):
            print(f"Model '{model_name}' ({engine_type}) not found, showing setup dialog...", flush=True)

            # Try to show GUI dialog (even without --overlay flag)
            try:
                if self._show_model_setup_dialog(model_manager, engine=engine_type, model_name=model_name):
                    # Model installed successfully, reload config to get selected model
                    self.config = Config.load()
                    # Reinitialize engine with new model
                    self._engine = build_engine(self.config)
                    print("Model setup complete.", flush=True)
                else:
                    # User chose to exit
                    print("Model setup cancelled by user.", flush=True)
                    raise SystemExit(1)
            except Exception as e:
                # GUI failed - show manual instructions in console
                self._logger.warning("Could not show model dialog: %s", e)
                self._print_manual_download_instructions(model_manager)
                raise SystemExit(1)

        # Load the model
        print("Loading STT model...", flush=True)
        if not self._engine.load_model():
            print("ERROR: Failed to load STT model", flush=True)
            raise SystemExit(1)

        print("Model loaded. Ready for voice input.", flush=True)

        # Prime the audio recorder for low-latency recording
        # This starts the pre-roll buffer to capture audio before hotkey press
        if self._recorder:
            if not self._recorder.prime():
                self._logger.warning("Failed to prime audio recorder; may miss first syllables")

        # Start hotkey listener only if activation is enabled in config.
        # Previously the daemon always started the listener regardless of the
        # config flag, so toggling "Hotkey enabled" off in the UI had no
        # effect until the next manual restart of the host process.
        if self.config.activation.enabled:
            if not self._hotkey.start():
                self._logger.error("Failed to start hotkey listener")
                raise SystemExit(1)
        else:
            self._logger.info("Hotkey listener not started (activation.enabled=False)")

        self._running = True

        # Start IPC shutdown listener so `cld stop` can ask the daemon to
        # exit gracefully without taskkill interrupting transcription /
        # config writes.
        self._start_shutdown_ipc()

        # Create tray icon if enabled
        if self._enable_tray:
            try:
                self._tray = TrayIcon(
                    on_show_overlay=self._on_tray_show_overlay,
                    on_hide_overlay=self._on_tray_hide_overlay,
                    on_settings=self._on_tray_settings_click,
                    on_exit=self._on_tray_exit,
                    on_about=self._on_tray_about_click,
                    show_overlay_item=self._enable_overlay,
                    overlay_visible=bool(self._enable_overlay and self.config.ui.show_on_startup),
                )
                self._tray.start()
            except Exception as e:
                self._logger.warning("Failed to create tray icon: %s", e)
                self._tray = None

        # Create overlay if enabled
        if self._enable_overlay:
            try:
                self._overlay = STTOverlay(
                    on_close=self._on_overlay_close,
                    on_settings=self._on_settings_click,
                    get_audio_spectrum=self.get_audio_spectrum,
                    config=self.config,
                    on_power_resume=self._on_power_resume,
                    on_power_suspend=self._on_power_suspend,
                )
                self._overlay.show()
                # Honour config.ui.show_on_startup: when False, build the
                # overlay (so it can still be summoned via the tray menu)
                # but keep it hidden on launch.
                if not self.config.ui.show_on_startup:
                    try:
                        self._overlay.hide()
                        if self._tray is not None:
                            self._tray.set_overlay_visible(False)
                    except Exception:
                        self._logger.debug("Could not honour show_on_startup", exc_info=True)
            except Exception as e:
                self._logger.warning("Failed to create overlay: %s", e)
                self._overlay = None

        # Handle shutdown signals
        def shutdown(signum, frame):
            self._logger.info("Shutting down...")
            self._running = False

        try:
            import signal

            signal.signal(signal.SIGINT, shutdown)
            signal.signal(signal.SIGTERM, shutdown)
        except Exception:
            self._logger.debug("Signal handlers unavailable", exc_info=True)

        # Main loop
        last_loop_time = time.monotonic()
        try:
            while self._running:
                # Time-gap based sleep detection (fallback when overlay can't
                # receive WM_POWERBROADCAST, e.g. after overlay destruction)
                now = time.monotonic()
                gap = now - last_loop_time
                last_loop_time = now
                if gap > 5.0 and not self._suspended:
                    self._logger.info("Detected time gap of %.1fs, likely sleep/wake - triggering recovery", gap)
                    self._on_power_resume()

                self._check_max_recording_time()

                # Process main thread callbacks (e.g., settings dialogs from tray)
                while True:
                    try:
                        callback = self._main_thread_queue.get_nowait()
                        self._logger.info("Processing queued callback: %s", callback.__name__ if hasattr(callback, '__name__') else callback)
                        callback()
                        self._logger.info("Callback completed successfully")
                    except queue.Empty:
                        break
                    except Exception as e:
                        self._logger.error("Main thread callback failed: %s", e, exc_info=True)

                # Update overlay if active
                if self._overlay and self._overlay.has_window():
                    try:
                        self._overlay.process_queue()  # Process any pending state updates
                        root = self._overlay.get_root()
                        if root:
                            root.update()
                    except tk.TclError:
                        # Window was destroyed - cleanup and attempt recreation
                        self._logger.debug("Overlay window closed (TclError)")
                        if self._overlay:
                            try:
                                self._overlay.destroy()
                            except Exception:
                                pass
                        self._overlay = None
                        self._try_recreate_overlay()
                    except Exception:
                        self._logger.debug("Overlay update failed", exc_info=True)
                        if self._overlay:
                            try:
                                self._overlay.destroy()
                            except Exception:
                                pass
                        self._overlay = None
                        self._try_recreate_overlay()

                # Update settings dialog if active (has its own temp_root).
                # `pump()` returns False when the underlying window is gone,
                # so we drop our reference cleanly.
                if self._settings_dialog and self._settings_dialog.is_visible():
                    try:
                        if not self._settings_dialog.pump():
                            self._settings_dialog = None
                    except Exception:
                        self._logger.debug("Settings dialog update failed", exc_info=True)

                time.sleep(0.016 if (self._overlay or self._settings_dialog) else 0.1)
        finally:
            self.stop()

    def stop(self):
        """Stop the daemon."""
        self._running = False

        if self._recorder:
            if self._recording:
                self._recorder.stop()
                self._end_live(None)
            self._recorder.shutdown()  # Fully stop the primed audio stream

        if self._hotkey:
            self._hotkey.stop()

        if self._overlay:
            try:
                self._overlay.destroy()
            except Exception:
                self._logger.debug("Overlay destroy failed during stop", exc_info=True)
            self._overlay = None

        if self._tray:
            self._tray.stop()

        if self._engine and hasattr(self._engine, "unload_model"):
            try:
                self._engine.unload_model(wait_timeout=2.0)
            except TypeError:
                try:
                    self._engine.unload_model()
                except Exception:
                    self._logger.debug("Engine unload failed during stop", exc_info=True)
            except Exception:
                self._logger.debug("Engine unload failed during stop", exc_info=True)

        self._logger.info("CLD daemon stopped.")
