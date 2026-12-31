"""Full settings dialog for CLD."""

import logging
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from cld.config import Config, GIGAAM_LANGUAGES
from cld.model_manager import DEFAULT_GIGAAM_MODEL, ModelManager, get_models
from cld.recorder import AudioRecorder
from cld.runtime import apply_dark_title_bar
from cld.ui.hardware import GPUDeviceInfo, detect_hardware, enumerate_gpus
from cld.ui.key_scanner import KEY_DISPLAY_NAMES, KeyCapture, KeyScanner

logger = logging.getLogger(__name__)


class SettingsDialog:
    """Full settings dialog with all configuration options."""

    _DEFAULT_DEVICE = "System default"
    _LIVE_MODE_LABELS = {
        "stable": "Stable words (no backspaces)",
        "inplace": "Instant preview (in-place)",
    }

    def __init__(
        self,
        parent: Optional[tk.Tk] = None,
        config: Optional[Config] = None,
        on_save: Optional[Callable[[Config], None]] = None,
        on_hotkey_suppress: Optional[Callable[[], None]] = None,
        on_hotkey_restore: Optional[Callable[[], None]] = None,
    ):
        self._parent = parent
        self._config = (config or Config.load()).validate()
        self._on_save = on_save
        self._on_hotkey_suppress = on_hotkey_suppress
        self._on_hotkey_restore = on_hotkey_restore
        self._window: Optional[tk.Toplevel] = None
        self._temp_root: Optional[tk.Tk] = None

        self._canvas: Optional[tk.Canvas] = None
        self._scrollbar: Optional[ttk.Scrollbar] = None
        self._content: Optional[tk.Frame] = None
        self._content_window: Optional[int] = None
        self._icon_photo = None

        self._bg = "#1a1a1a"
        self._surface = "#242424"
        self._border = "#333333"
        self._text = "#ffffff"
        self._text_dim = "#888888"
        self._accent = "#4a9eff"
        self._green = "#66ff66"

        self._key_label: Optional[tk.Label] = None
        self._models_status_label: Optional[tk.Label] = None
        self._language_var: Optional[tk.StringVar] = None
        self._language_combo: Optional[ttk.Combobox] = None
        self._live_var: Optional[tk.BooleanVar] = None
        self._live_cb: Optional[tk.Checkbutton] = None
        self._live_mode_var: Optional[tk.StringVar] = None
        self._live_mode_combo: Optional[ttk.Combobox] = None

        self._force_cpu_var: Optional[tk.BooleanVar] = None
        self._force_cpu_cb: Optional[tk.Checkbutton] = None
        self._gpu_device_var: Optional[tk.StringVar] = None
        self._gpu_combo: Optional[ttk.Combobox] = None
        self._gpu_devices: list[GPUDeviceInfo] = []
        self._hw_info = None

    def show(self):
        """Show the settings dialog."""
        if self._window:
            self._window.lift()
            self._window.focus_force()
            return

        if self._parent:
            self._window = tk.Toplevel(self._parent)
        else:
            self._temp_root = tk.Tk()
            self._temp_root.withdraw()
            self._window = tk.Toplevel(self._temp_root)

        self._window.title("CLD Settings")
        self._window.configure(bg=self._bg)
        self._window.resizable(True, True)
        self._window.minsize(380, 350)

        width, height = 420, 440
        if self._parent:
            try:
                self._parent.attributes("-topmost", False)
            except Exception:
                pass

        screen_w = self._window.winfo_screenwidth()
        screen_h = self._window.winfo_screenheight()
        x = (screen_w - width) // 2
        y = (screen_h - height) // 2
        self._window.geometry(f"{width}x{height}+{x}+{y}")

        apply_dark_title_bar(self._window)
        self._set_window_icon()
        self._configure_styles()

        container = tk.Frame(self._window, bg=self._bg)
        container.pack(fill=tk.BOTH, expand=True, padx=16, pady=16)

        self._canvas = tk.Canvas(container, bg=self._bg, highlightthickness=0)
        self._scrollbar = ttk.Scrollbar(
            container, orient="vertical", command=self._canvas.yview, style="Dark.Vertical.TScrollbar"
        )
        self._content = tk.Frame(self._canvas, bg=self._bg)
        self._content.bind(
            "<Configure>", lambda e: self._canvas.configure(scrollregion=self._canvas.bbox("all"))
        )
        self._content_window = self._canvas.create_window(
            (0, 0), window=self._content, anchor="nw", width=width - 56
        )
        self._canvas.configure(yscrollcommand=self._scrollbar.set)

        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._scrollbar.pack_forget()
        self._window.bind("<Configure>", self._on_window_resize)

        content = self._content
        self._build_activation_section(content)
        self._build_engine_section(content)
        self._build_models_section(content)
        self._build_hardware_section(content)
        self._build_output_section(content)
        self._build_recording_section(content)
        self._sync_live_typing_state()

        btn_frame = tk.Frame(self._window, bg=self._bg)
        btn_frame.pack(fill=tk.X, padx=16, pady=(0, 16))

        tk.Button(
            btn_frame,
            text="Cancel",
            font=("Segoe UI", 10),
            bg=self._surface,
            fg=self._text,
            activebackground=self._border,
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=8,
            cursor="hand2",
            command=self._cancel,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Button(
            btn_frame,
            text="Save",
            font=("Segoe UI Semibold", 10),
            bg=self._accent,
            fg=self._text,
            activebackground="#3a8eef",
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=8,
            cursor="hand2",
            command=self._save,
        ).pack(side=tk.RIGHT)

        self._window.bind("<Escape>", lambda e: self._cancel())
        self._window.protocol("WM_DELETE_WINDOW", self._cancel)

        self._window.update_idletasks()
        self._window.update()

        if self._parent:
            try:
                if self._parent.winfo_exists() and self._parent.winfo_viewable():
                    self._window.transient(self._parent)
            except tk.TclError:
                pass
        self._window.grab_set()
        self._window.focus_force()

        self._window.after(50, lambda: apply_dark_title_bar(self._window))
        self._window.after(100, self._on_window_resize)

    def _set_window_icon(self) -> None:
        try:
            from PIL import Image, ImageTk
            from cld.ui import get_app_icon_path

            icon_path = get_app_icon_path()
            if icon_path.exists():
                icon_img = Image.open(icon_path)
                self._icon_photo = ImageTk.PhotoImage(icon_img)
                self._window.iconphoto(True, self._icon_photo)
        except Exception as exc:
            logger.debug("Failed to set window icon: %s", exc)

    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")

        style.configure(
            "Dark.TCombobox",
            fieldbackground=self._surface,
            background=self._surface,
            foreground=self._text,
            arrowcolor=self._text,
            selectbackground=self._accent,
            selectforeground=self._text,
            padding=4,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", self._surface), ("disabled", self._border)],
            selectbackground=[("readonly", self._accent)],
            selectforeground=[("readonly", self._text)],
            background=[("active", self._border), ("pressed", self._accent)],
        )

        self._window.option_add("*TCombobox*Listbox.background", self._surface)
        self._window.option_add("*TCombobox*Listbox.foreground", self._text)
        self._window.option_add("*TCombobox*Listbox.selectBackground", self._accent)
        self._window.option_add("*TCombobox*Listbox.selectForeground", self._text)

        style.configure(
            "Dark.Vertical.TScrollbar",
            background=self._accent,
            troughcolor=self._bg,
            bordercolor=self._bg,
            arrowcolor=self._text,
            gripcount=0,
        )
        style.map(
            "Dark.Vertical.TScrollbar",
            background=[("active", "#5aaeef"), ("pressed", "#3a8eef")],
        )

        style.configure(
            "Dark.Horizontal.TScale",
            background=self._bg,
            troughcolor=self._surface,
            sliderlength=20,
        )

    def _build_section(self, parent: tk.Frame, title: str) -> tk.Frame:
        frame = tk.Frame(parent, bg=self._bg)
        frame.pack(fill=tk.X, pady=(0, 16))

        tk.Label(
            frame,
            text=title,
            font=("Segoe UI Semibold", 11),
            fg=self._accent,
            bg=self._bg,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        content = tk.Frame(frame, bg=self._surface)
        content.pack(fill=tk.X)
        return content

    def _build_activation_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Activation")

        key_row = tk.Frame(section, bg=self._surface)
        key_row.pack(fill=tk.X, padx=12, pady=8)

        tk.Label(
            key_row,
            text="Activation Key",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        tk.Button(
            key_row,
            text="Change",
            font=("Segoe UI", 9),
            bg=self._border,
            fg=self._text,
            activebackground=self._accent,
            activeforeground=self._text,
            bd=0,
            padx=10,
            pady=2,
            cursor="hand2",
            command=self._change_key,
        ).pack(side=tk.RIGHT)

        key_display = KEY_DISPLAY_NAMES.get(
            self._config.activation.key, self._config.activation.key
        )
        self._key_label = tk.Label(
            key_row,
            text=f"{key_display} ({self._config.activation.scancode})",
            font=("Consolas", 10),
            fg=self._green,
            bg=self._surface,
        )
        self._key_label.pack(side=tk.RIGHT, padx=(0, 12))

        mod_row = tk.Frame(section, bg=self._surface)
        mod_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            mod_row,
            text="Modifiers",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        mod_checks = tk.Frame(mod_row, bg=self._surface)
        mod_checks.pack(side=tk.RIGHT)

        current_mods = self._config.activation.modifiers or []
        self._ctrl_var = tk.BooleanVar(value="ctrl" in current_mods)
        self._shift_var = tk.BooleanVar(value="shift" in current_mods)
        self._alt_var = tk.BooleanVar(value="alt" in current_mods)

        for text, var in [("Ctrl", self._ctrl_var), ("Shift", self._shift_var), ("Alt", self._alt_var)]:
            tk.Checkbutton(
                mod_checks,
                text=text,
                variable=var,
                bg=self._surface,
                fg=self._text,
                activebackground=self._surface,
                activeforeground=self._text,
                selectcolor=self._accent,
                highlightthickness=0,
                bd=0,
                font=("Segoe UI", 9),
            ).pack(side=tk.LEFT, padx=(4, 0))

        mode_row = tk.Frame(section, bg=self._surface)
        mode_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            mode_row,
            text="Mode",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._mode_var = tk.StringVar(value=self._config.activation.mode)
        mode_values = ["toggle", "push_to_talk"]
        mode_combo = ttk.Combobox(
            mode_row,
            textvariable=self._mode_var,
            values=mode_values,
            state="readonly",
            width=15,
            style="Dark.TCombobox",
        )
        mode_combo.pack(side=tk.RIGHT)
        if self._config.activation.mode in mode_values:
            mode_combo.current(mode_values.index(self._config.activation.mode))

        enabled_row = tk.Frame(section, bg=self._surface)
        enabled_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            enabled_row,
            text="Hotkey Enabled",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._enabled_var = tk.BooleanVar(value=self._config.activation.enabled)
        tk.Checkbutton(
            enabled_row,
            variable=self._enabled_var,
            bg=self._surface,
            fg=self._text,
            activebackground=self._surface,
            activeforeground=self._text,
            selectcolor=self._accent,
            highlightthickness=0,
            bd=0,
        ).pack(side=tk.RIGHT)

    def _build_engine_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Speech Recognition")

        model_row = tk.Frame(section, bg=self._surface)
        model_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            model_row,
            text="Model",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)
        tk.Label(
            model_row,
            text="GigaAM Multilingual v2 (Q5_K_M)",
            font=("Consolas", 9),
            fg=self._green,
            bg=self._surface,
        ).pack(side=tk.RIGHT)

        lang_row = tk.Frame(section, bg=self._surface)
        lang_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            lang_row,
            text="Language",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)
        self._language_var = tk.StringVar(value=self._config.engine.language)
        self._language_combo = ttk.Combobox(
            lang_row,
            textvariable=self._language_var,
            values=list(GIGAAM_LANGUAGES),
            state="readonly",
            width=18,
            style="Dark.TCombobox",
        )
        self._language_combo.pack(side=tk.RIGHT)
        if self._config.engine.language in GIGAAM_LANGUAGES:
            self._language_combo.current(list(GIGAAM_LANGUAGES).index(self._config.engine.language))

        live_row = tk.Frame(section, bg=self._surface)
        live_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            live_row,
            text="Type while speaking",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)
        self._live_var = tk.BooleanVar(value=self._config.engine.live_typing)
        self._live_cb = tk.Checkbutton(
            live_row,
            variable=self._live_var,
            command=self._sync_live_typing_state,
            bg=self._surface,
            fg=self._text,
            activebackground=self._surface,
            activeforeground=self._text,
            selectcolor=self._accent,
            highlightthickness=0,
            bd=0,
        )
        self._live_cb.pack(side=tk.RIGHT)

        live_mode_row = tk.Frame(section, bg=self._surface)
        live_mode_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            live_mode_row,
            text="Live Typing Style",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)
        mode_labels = list(self._LIVE_MODE_LABELS.values())
        current_label = self._LIVE_MODE_LABELS.get(
            self._config.engine.live_typing_mode,
            self._LIVE_MODE_LABELS["stable"],
        )
        self._live_mode_var = tk.StringVar(value=current_label)
        self._live_mode_combo = ttk.Combobox(
            live_mode_row,
            textvariable=self._live_mode_var,
            values=mode_labels,
            state="readonly",
            width=26,
            style="Dark.TCombobox",
        )
        self._live_mode_combo.pack(side=tk.RIGHT)
        if current_label in mode_labels:
            self._live_mode_combo.current(mode_labels.index(current_label))

        note_row = tk.Frame(section, bg=self._surface)
        note_row.pack(fill=tk.X, padx=12, pady=(0, 8))
        tk.Label(
            note_row,
            text="21 languages auto-detected (Ukrainian not supported) + Silero VAD",
            font=("Segoe UI", 9),
            fg=self._text_dim,
            bg=self._surface,
        ).pack(side=tk.LEFT)

    def _build_models_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Model Files")

        self._models_status_label = tk.Label(
            section,
            text="",
            font=("Segoe UI", 9),
            fg=self._text_dim,
            bg=self._surface,
            justify="left",
            anchor="w",
            wraplength=340,
        )
        self._models_status_label.pack(fill=tk.X, padx=12, pady=(8, 4))

        btn_row = tk.Frame(section, bg=self._surface)
        btn_row.pack(fill=tk.X, padx=12, pady=(0, 10))

        tk.Button(
            btn_row,
            text="Download / Verify...",
            font=("Segoe UI", 9),
            bg=self._border,
            fg=self._text,
            activebackground=self._accent,
            activeforeground=self._text,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._download_selected_model,
        ).pack(side=tk.LEFT)

        self._refresh_models_status()

    def _refresh_models_status(self):
        if not self._models_status_label:
            return
        try:
            mm = ModelManager()
            lines = []
            for name, info in get_models("gigaam").items():
                installed = mm.is_model_available(name, verify_hash=False)
                mark = "✓" if installed else "-"
                size = info.get("size", "?")
                status = "installed" if installed else "not installed"
                lines.append(f"{mark} {name} - {size} ({status})")
            text = "\n".join(lines)
        except Exception as exc:
            logger.debug("refresh models status failed: %s", exc)
            text = ""
        self._models_status_label.config(text=text)

    def _download_selected_model(self):
        from cld.ui.model_dialog import ModelSetupDialog

        try:
            ModelSetupDialog(
                model_manager=ModelManager(),
                model_name=DEFAULT_GIGAAM_MODEL,
                engine="gigaam",
                persist_config=False,
                parent=self._window,
            ).show()
        except Exception as exc:
            logger.error("Model download dialog failed: %s", exc, exc_info=True)
        try:
            if self._window:
                self._window.grab_set()
        except tk.TclError:
            pass
        self._refresh_models_status()

    def _build_hardware_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Hardware")

        if self._hw_info is None:
            self._hw_info = detect_hardware()
        hw_info = self._hw_info
        self._gpu_devices = enumerate_gpus()

        cpu_row = tk.Frame(section, bg=self._surface)
        cpu_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            cpu_row,
            text="Force CPU Only",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._force_cpu_var = tk.BooleanVar(value=self._config.engine.force_cpu)
        self._force_cpu_cb = tk.Checkbutton(
            cpu_row,
            variable=self._force_cpu_var,
            command=self._on_force_cpu_change,
            bg=self._surface,
            fg=self._text,
            activebackground=self._surface,
            activeforeground=self._text,
            selectcolor=self._accent,
            highlightthickness=0,
            bd=0,
        )
        self._force_cpu_cb.pack(side=tk.RIGHT)

        if self._gpu_devices or hw_info.has_gpu:
            gpu_row = tk.Frame(section, bg=self._surface)
            gpu_row.pack(fill=tk.X, padx=12, pady=8)

            tk.Label(
                gpu_row,
                text="GPU Device",
                font=("Segoe UI", 10),
                fg=self._text,
                bg=self._surface,
            ).pack(side=tk.LEFT)

            values = ["Auto-select"] + [self._shorten_gpu_name(d.name) for d in self._gpu_devices]
            self._gpu_device_var = tk.StringVar()
            if self._config.engine.gpu_device == -1:
                self._gpu_device_var.set("Auto-select")
            elif 0 <= self._config.engine.gpu_device < len(self._gpu_devices):
                self._gpu_device_var.set(
                    self._shorten_gpu_name(self._gpu_devices[self._config.engine.gpu_device].name)
                )
            else:
                self._gpu_device_var.set("Auto-select")

            self._gpu_combo = ttk.Combobox(
                gpu_row,
                textvariable=self._gpu_device_var,
                values=values,
                state="disabled" if self._force_cpu_var.get() else "readonly",
                width=28,
                style="Dark.TCombobox",
            )
            self._gpu_combo.pack(side=tk.RIGHT)
            self._gpu_combo.bind("<<ComboboxSelected>>", self._on_gpu_change)

        backend = hw_info.gpu_backend or "CPU"
        info_row = tk.Frame(section, bg=self._surface)
        info_row.pack(fill=tk.X, padx=12, pady=(0, 8))
        self._backend_info_label = tk.Label(
            info_row,
            text=self._get_backend_info_text(backend),
            font=("Segoe UI", 9),
            fg=self._text_dim,
            bg=self._surface,
        )
        self._backend_info_label.pack(side=tk.LEFT)

    def _shorten_gpu_name(self, name: str) -> str:
        short = name
        for prefix in (
            "NVIDIA GeForce ",
            "NVIDIA ",
            "GeForce ",
            "AMD Radeon ",
            "AMD ",
            "Radeon ",
            "Intel(R) ",
            "Intel ",
            "(TM)",
            "(R)",
            " Graphics",
        ):
            short = short.replace(prefix, "")
        return short.strip()

    def _get_backend_info_text(self, backend: str) -> str:
        if self._force_cpu_var and self._force_cpu_var.get():
            return "Backend: CPU (forced)"
        gpu_idx = self._get_selected_gpu_index()
        if gpu_idx == -1:
            if self._gpu_devices:
                return f"Backend: {backend} | {self._gpu_devices[0].name} (auto)"
            return f"Backend: {backend}"
        if 0 <= gpu_idx < len(self._gpu_devices):
            return f"Backend: {backend} | {self._gpu_devices[gpu_idx].name}"
        return f"Backend: {backend}"

    def _sync_live_typing_state(self) -> None:
        if self._live_cb is not None:
            self._live_cb.config(state="normal")
        if self._live_mode_combo is not None:
            live_on = bool(self._live_var and self._live_var.get())
            self._live_mode_combo.config(state="readonly" if live_on else "disabled")

    def _on_force_cpu_change(self):
        if self._gpu_combo:
            self._gpu_combo.config(
                state="disabled" if self._force_cpu_var.get() else "readonly"
            )
        self._update_backend_info()
        self._sync_live_typing_state()

    def _on_gpu_change(self, event=None):
        self._update_backend_info()

    def _update_backend_info(self):
        if not hasattr(self, "_backend_info_label") or not self._backend_info_label:
            return
        backend = (self._hw_info.gpu_backend or "CPU") if self._hw_info else "CPU"
        self._backend_info_label.config(text=self._get_backend_info_text(backend))

    def _get_selected_gpu_index(self) -> int:
        if not self._gpu_device_var:
            return -1
        val = self._gpu_device_var.get()
        if val == "Auto-select":
            return -1
        for dev in self._gpu_devices:
            if self._shorten_gpu_name(dev.name) == val:
                return dev.index
        return -1

    def _build_output_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Output")

        mode_row = tk.Frame(section, bg=self._surface)
        mode_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            mode_row,
            text="Output Mode",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._output_mode_var = tk.StringVar(value=self._config.output.mode)
        ttk.Combobox(
            mode_row,
            textvariable=self._output_mode_var,
            values=["auto", "injection", "clipboard"],
            state="readonly",
            width=15,
            style="Dark.TCombobox",
        ).pack(side=tk.RIGHT)

        sound_row = tk.Frame(section, bg=self._surface)
        sound_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            sound_row,
            text="Sound Effects",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._sound_var = tk.BooleanVar(value=self._config.output.sound_effects)
        tk.Checkbutton(
            sound_row,
            variable=self._sound_var,
            bg=self._surface,
            fg=self._text,
            activebackground=self._surface,
            activeforeground=self._text,
            selectcolor=self._accent,
            highlightthickness=0,
            bd=0,
        ).pack(side=tk.RIGHT)

    def _build_recording_section(self, parent: tk.Frame):
        section = self._build_section(parent, "Recording")

        dev_row = tk.Frame(section, bg=self._surface)
        dev_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            dev_row,
            text="Input Device",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        devices = [d["name"] for d in AudioRecorder().get_devices()]
        self._input_device_var = tk.StringVar(
            value=self._config.recording.input_device or self._DEFAULT_DEVICE
        )
        ttk.Combobox(
            dev_row,
            textvariable=self._input_device_var,
            values=[self._DEFAULT_DEVICE] + devices,
            state="readonly",
            width=28,
            style="Dark.TCombobox",
        ).pack(side=tk.RIGHT)

        dur_row = tk.Frame(section, bg=self._surface)
        dur_row.pack(fill=tk.X, padx=12, pady=8)
        tk.Label(
            dur_row,
            text="Max Duration",
            font=("Segoe UI", 10),
            fg=self._text,
            bg=self._surface,
        ).pack(side=tk.LEFT)

        self._duration_var = tk.IntVar(value=self._config.recording.max_seconds)
        dur_label = tk.Label(
            dur_row,
            text=f"{self._config.recording.max_seconds}s",
            font=("Consolas", 10),
            fg=self._green,
            bg=self._surface,
            width=5,
        )
        dur_label.pack(side=tk.RIGHT)

        def update_dur_label(val):
            dur_label.config(text=f"{int(float(val))}s")
            self._duration_var.set(int(float(val)))

        ttk.Scale(
            dur_row,
            from_=10,
            to=600,
            variable=self._duration_var,
            orient="horizontal",
            length=150,
            command=update_dur_label,
            style="Dark.Horizontal.TScale",
        ).pack(side=tk.RIGHT, padx=(0, 8))

    def _on_window_resize(self, event=None):
        if not self._window or not self._canvas or not self._content:
            return
        new_width = self._window.winfo_width() - 56
        if new_width > 0:
            self._canvas.itemconfig(self._content_window, width=new_width)
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))
        if self._content.winfo_reqheight() > self._canvas.winfo_height():
            self._scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        else:
            self._scrollbar.pack_forget()

    def _change_key(self):
        def on_capture(capture: Optional[KeyCapture]):
            if capture and self._key_label:
                self._config.activation.key = capture.key
                self._config.activation.scancode = capture.scancode
                self._key_label.config(text=f"{capture.display_name} ({capture.scancode})")
                k = capture.key.lower()
                if k in ("ctrl", "ctrl_l", "ctrl_r") and self._ctrl_var:
                    self._ctrl_var.set(False)
                elif k in ("shift", "shift_l", "shift_r") and self._shift_var:
                    self._shift_var.set(False)
                elif k in ("alt", "alt_l", "alt_r", "alt_gr") and self._alt_var:
                    self._alt_var.set(False)

        def on_scanning_end():
            if self._on_hotkey_restore:
                self._on_hotkey_restore()
            if self._window:
                try:
                    self._window.grab_set()
                    self._window.focus_force()
                except tk.TclError:
                    pass

        scanner = KeyScanner(
            parent=self._window,
            on_capture=on_capture,
            on_cancel=lambda: None,
            on_scanning_start=self._on_hotkey_suppress,
            on_scanning_end=on_scanning_end,
        )
        scanner.show()

    def _save(self):
        self._config.activation.mode = self._mode_var.get()
        self._config.activation.enabled = self._enabled_var.get()

        modifiers = []
        if self._ctrl_var.get():
            modifiers.append("ctrl")
        if self._shift_var.get():
            modifiers.append("shift")
        if self._alt_var.get():
            modifiers.append("alt")
        self._config.activation.modifiers = modifiers

        self._config.engine.type = "gigaam"
        self._config.engine.model = DEFAULT_GIGAAM_MODEL
        if self._language_var:
            self._config.engine.language = self._language_var.get()
        self._config.engine.live_typing = bool(self._live_var and self._live_var.get())
        if self._live_mode_var:
            selected_label = self._live_mode_var.get()
            label_to_key = {v: k for k, v in self._LIVE_MODE_LABELS.items()}
            self._config.engine.live_typing_mode = label_to_key.get(selected_label, "stable")
        self._config.engine.force_cpu = bool(self._force_cpu_var and self._force_cpu_var.get())
        self._config.engine.gpu_device = self._get_selected_gpu_index()

        self._config.output.mode = self._output_mode_var.get()
        self._config.output.sound_effects = self._sound_var.get()

        self._config.recording.max_seconds = self._duration_var.get()
        device = self._input_device_var.get()
        self._config.recording.input_device = "" if device == self._DEFAULT_DEVICE else device

        self._config.validate()
        if self._on_save:
            self._on_save(self._config)
        self._close()

    def _cancel(self):
        self._close()

    def _close(self):
        if self._window:
            if self._parent:
                try:
                    self._parent.attributes("-topmost", True)
                except Exception:
                    pass
            try:
                self._window.grab_release()
                self._window.destroy()
            except Exception:
                pass
            self._window = None

            if self._temp_root:
                try:
                    self._temp_root.destroy()
                except Exception:
                    pass
                self._temp_root = None

    def bring_to_front(self) -> bool:
        win = self._window
        if win is None:
            return False
        try:
            win.lift()
            win.focus_force()
            return True
        except tk.TclError:
            return False

    def pump(self) -> bool:
        target = self._temp_root if self._temp_root is not None else self._window
        if target is None:
            return False
        try:
            target.update()
            return True
        except tk.TclError:
            return False

    def is_visible(self) -> bool:
        return self._window is not None

    def get_window(self):
        return self._window


def show_settings(
    parent: Optional[tk.Tk] = None,
    config: Optional[Config] = None,
    on_save: Optional[Callable[[Config], None]] = None,
):
    dialog = SettingsDialog(parent=parent, config=config, on_save=on_save)
    dialog.show()
