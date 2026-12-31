"""Model setup dialog for CLD - download and verify GigaAM Multilingual v2."""

import logging
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from cld.model_manager import (
    DEFAULT_GIGAAM_MODEL,
    GIGAAM_MODELS,
    ModelManager,
    get_models,
    get_spec,
    has_spec,
)
from cld.runtime import apply_dark_title_bar

logger = logging.getLogger(__name__)


class ModelSetupDialog:
    """Dialog for first-run GigaAM model download and verification."""

    def __init__(
        self,
        model_manager: ModelManager,
        model_name: str = DEFAULT_GIGAAM_MODEL,
        parent: Optional[tk.Tk] = None,
        on_success: Optional[Callable[[], None]] = None,
        on_exit: Optional[Callable[[], None]] = None,
        engine: str = "gigaam",
        persist_config: bool = True,
    ):
        self._manager = model_manager
        self._model_name = model_name or DEFAULT_GIGAAM_MODEL
        self._parent = parent
        self._on_success = on_success
        self._on_exit = on_exit
        self._engine = "gigaam"
        self._persist_config = persist_config
        self.selected_model: Optional[str] = None

        self._window: Optional[tk.Tk] = None
        self._root: Optional[tk.Tk] = None
        self._download_thread: Optional[threading.Thread] = None
        self._result: Optional[bool] = None
        self._hw_info: Optional[dict] = None

        self._ui_queue: "queue.Queue" = queue.Queue()
        self._ui_pump_id: Optional[str] = None

        self._bg = "#1a1a1a"
        self._surface = "#242424"
        self._border = "#333333"
        self._text = "#ffffff"
        self._text_dim = "#888888"
        self._accent = "#4a9eff"
        self._green = "#66ff66"
        self._red = "#ff6666"
        self._yellow = "#ffcc00"

        self._container: Optional[tk.Frame] = None
        self._icon_photo = None
        self._progress_frame: Optional[tk.Frame] = None
        self._progress_bar: Optional[ttk.Progressbar] = None
        self._progress_label: Optional[tk.Label] = None
        self._model_var: Optional[tk.StringVar] = None
        self._info_label: Optional[tk.Label] = None
        self._download_btn: Optional[tk.Button] = None
        self._manual_btn: Optional[tk.Button] = None
        self._exit_btn: Optional[tk.Button] = None
        self._is_downloading: bool = False

    def _post_to_ui(self, callback) -> None:
        self._ui_queue.put(callback)

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                cb = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                cb()
            except Exception:
                logger.exception("Queued UI callback failed")
        if self._window is not None:
            try:
                self._ui_pump_id = self._window.after(30, self._drain_ui_queue)
            except tk.TclError:
                self._ui_pump_id = None

    def show(self) -> bool:
        """Show the dialog and block until resolved."""
        self._detect_hardware()

        if self._parent is None:
            self._root = tk.Tk()
            self._window = self._root
        else:
            self._root = None
            self._window = tk.Toplevel(self._parent)
            self._window.transient(self._parent)

        self._window.title("CLD - Model Setup")
        self._window.configure(bg=self._bg)
        self._window.resizable(False, False)
        self._window.attributes("-toolwindow", True)

        self._ui_pump_id = self._window.after(30, self._drain_ui_queue)

        width, height = 540, 520
        screen_w = self._window.winfo_screenwidth()
        screen_h = self._window.winfo_screenheight()
        x = (screen_w - width) // 2
        y = (screen_h - height) // 2
        self._window.geometry(f"{width}x{height}+{x}+{y}")

        apply_dark_title_bar(self._window)
        self._set_window_icon()
        self._configure_styles()
        self._build_ui()

        self._window.protocol("WM_DELETE_WINDOW", self._on_exit_click)
        self._window.bind("<Escape>", lambda e: self._on_exit_click())

        self._window.deiconify()
        self._window.lift()
        self._window.attributes("-topmost", True)
        self._window.update()
        self._window.attributes("-topmost", False)
        self._window.grab_set()
        self._window.focus_force()

        if self._root:
            self._root.mainloop()
        else:
            self._window.wait_window()

        return self._result is True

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

    def _detect_hardware(self) -> None:
        try:
            from cld.ui.hardware import detect_hardware

            hw = detect_hardware()
            self._hw_info = {
                "has_gpu": hw.has_gpu,
                "gpu_name": hw.gpu_name,
                "gpu_backend": hw.gpu_backend,
                "ram_gb": hw.ram_gb,
                "cpu_cores": hw.cpu_cores,
                "backend": hw.recommendation,
            }
        except Exception as exc:
            logger.warning("Hardware detection failed: %s", exc)
            self._hw_info = {
                "has_gpu": False,
                "gpu_name": None,
                "gpu_backend": None,
                "ram_gb": None,
                "cpu_cores": os.cpu_count() or 1,
                "backend": "CPU",
            }

    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Dark.Horizontal.TProgressbar",
            troughcolor=self._surface,
            background=self._accent,
            bordercolor=self._border,
            lightcolor=self._accent,
            darkcolor=self._accent,
            thickness=8,
        )

    def _build_ui(self):
        self._container = tk.Frame(self._window, bg=self._bg)
        self._container.pack(fill=tk.BOTH, expand=True, padx=24, pady=24)

        tk.Label(
            self._container,
            text="Welcome to CLD",
            font=("Segoe UI Semibold", 16),
            fg=self._text,
            bg=self._bg,
        ).pack(anchor="w", pady=(0, 12))

        tk.Label(
            self._container,
            text="Local voice dictation running entirely on your PC.\n"
                 "Audio stays in memory and never leaves your machine.\n\n"
                 "Download the GigaAM Multilingual v2 model once to get started.",
            font=("Segoe UI", 10),
            fg=self._text_dim,
            bg=self._bg,
            justify="left",
            wraplength=490,
        ).pack(anchor="w", pady=(0, 16))

        hw_frame = tk.Frame(self._container, bg=self._surface)
        hw_frame.pack(fill=tk.X, pady=(0, 16))
        hw_inner = tk.Frame(hw_frame, bg=self._surface)
        hw_inner.pack(fill=tk.X, padx=16, pady=12)

        tk.Label(
            hw_inner,
            text="Detected Hardware",
            font=("Segoe UI Semibold", 10),
            fg=self._accent,
            bg=self._surface,
        ).pack(anchor="w", pady=(0, 6))

        hw_lines = [f"CPU: {self._hw_info['cpu_cores']} cores"]
        if self._hw_info.get("ram_gb"):
            hw_lines.append(f"RAM: {self._hw_info['ram_gb']:.1f} GB")
        if self._hw_info.get("gpu_name"):
            hw_lines.append(f"GPU: {self._hw_info['gpu_name']} ({self._hw_info['gpu_backend']})")

        tk.Label(
            hw_inner,
            text="\n".join(hw_lines),
            font=("Segoe UI", 9),
            fg=self._text,
            bg=self._surface,
            justify="left",
        ).pack(anchor="w", pady=(0, 6))

        tk.Label(
            hw_inner,
            text=f"Active compute backend: {self._hw_info['backend']}",
            font=("Segoe UI Semibold", 9),
            fg=self._green,
            bg=self._surface,
        ).pack(anchor="w")

        model_frame = tk.Frame(self._container, bg=self._surface)
        model_frame.pack(fill=tk.X, pady=(0, 16))
        model_inner = tk.Frame(model_frame, bg=self._surface)
        model_inner.pack(fill=tk.X, padx=16, pady=12)

        model_names = list(get_models("gigaam").keys())
        if self._model_name not in model_names and model_names:
            self._model_name = model_names[0]
        self._model_var = tk.StringVar(value=self._model_name)

        tk.Label(
            model_inner,
            text=f"Model: {self._model_name}",
            font=("Segoe UI Semibold", 10),
            fg=self._accent,
            bg=self._surface,
        ).pack(anchor="w", pady=(0, 8))

        self._info_label = tk.Label(
            model_inner,
            text="",
            font=("Segoe UI", 9),
            fg=self._text_dim,
            bg=self._surface,
            wraplength=440,
            justify="left",
        )
        self._info_label.pack(anchor="w")
        self._update_model_info()

        self._progress_frame = tk.Frame(self._container, bg=self._bg)
        self._progress_bar = ttk.Progressbar(
            self._progress_frame,
            mode="indeterminate",
            style="Dark.Horizontal.TProgressbar",
            length=490,
        )
        self._progress_bar.pack(fill=tk.X, pady=(0, 4))

        self._progress_label = tk.Label(
            self._progress_frame,
            text="",
            font=("Consolas", 9),
            fg=self._text_dim,
            bg=self._bg,
        )
        self._progress_label.pack(anchor="w")

        self._btn_frame = tk.Frame(self._container, bg=self._bg)
        self._btn_frame.pack(fill=tk.X, pady=(16, 0))

        self._exit_btn = tk.Button(
            self._btn_frame,
            text="Exit",
            font=("Segoe UI", 10),
            bg=self._surface,
            fg=self._text,
            activebackground=self._border,
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=10,
            cursor="hand2",
            command=self._on_exit_click,
        )
        self._exit_btn.pack(side=tk.RIGHT, padx=(8, 0))

        self._manual_btn = tk.Button(
            self._btn_frame,
            text="Manual Download",
            font=("Segoe UI", 10),
            bg=self._surface,
            fg=self._text,
            activebackground=self._border,
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=10,
            cursor="hand2",
            command=self._on_manual_click,
        )
        self._manual_btn.pack(side=tk.RIGHT, padx=(8, 0))

        self._download_btn = tk.Button(
            self._btn_frame,
            text="Download Now",
            font=("Segoe UI Semibold", 10),
            bg=self._accent,
            fg=self._text,
            activebackground="#3a8eef",
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=10,
            cursor="hand2",
            command=self._on_download_click,
        )
        self._download_btn.pack(side=tk.RIGHT)

    def _update_model_info(self):
        info = get_spec("gigaam", self._model_name) if has_spec("gigaam", self._model_name) else None
        if info and self._info_label:
            text = f"{info['description']}\n"
            text += f"Download: {info.get('size', '?')} | RAM: {info['ram']} | CPU: {info['cores']}+ cores"
            _compatible, warning = self._manager.check_hardware_compatibility(self._model_name)
            if warning:
                text += f"\n{warning}"
            self._info_label.config(text=text)

    def _on_download_click(self):
        if self._is_downloading:
            return
        self._is_downloading = True

        self._progress_frame.pack(fill=tk.X, pady=(0, 16), before=self._btn_frame)
        self._progress_bar.config(mode="indeterminate")
        self._progress_bar.start(10)
        self._progress_label.config(text="Starting download...", fg=self._text_dim)

        self._download_btn.config(state=tk.DISABLED, text="Downloading...")
        self._manual_btn.config(state=tk.DISABLED)

        def download():
            def progress_callback(downloaded, total, speed):
                if total > 0:
                    pct = (downloaded / total) * 100
                    text = (
                        f"{downloaded / (1024*1024):.1f} / {total / (1024*1024):.1f} MiB "
                        f"({pct:.0f}%) - {speed:.1f} MiB/s"
                    )
                else:
                    pct = -1
                    text = f"{downloaded / (1024*1024):.1f} MiB downloaded"
                self._post_to_ui(lambda p=pct, t=text: self._update_progress(p, t))

            success, error = self._manager.download_model(self._model_name, progress_callback)
            self._post_to_ui(lambda s=success, e=error: self._on_download_complete(s, e))

        self._download_thread = threading.Thread(target=download, daemon=True)
        self._download_thread.start()

    def _update_progress(self, percent: float, text: str):
        if percent >= 0:
            self._progress_bar.stop()
            self._progress_bar.config(mode="determinate", value=percent)
        self._progress_label.config(text=text)

    def _on_download_complete(self, success: bool, error: str):
        self._is_downloading = False
        self._progress_bar.stop()

        if success:
            valid, verr = self._manager.validate_model(self._model_name)
            if valid:
                self._progress_bar.config(mode="determinate", value=100)
                self._progress_label.config(text="Download complete and SHA-256 verified!", fg=self._green)
                self.selected_model = self._model_name
                if self._persist_config:
                    try:
                        from cld.config import Config

                        config = Config.load()
                        config.engine.model = self._model_name
                        config.save()
                    except Exception as exc:
                        logger.warning("Failed to save model selection: %s", exc)
                self._result = True
                self._window.after(500, self._close)
                return
            error = verr or "Validation failed"

        self._progress_label.config(text=f"Error: {error}", fg=self._red)
        self._download_btn.config(state=tk.NORMAL, text="Retry")
        self._manual_btn.config(state=tk.NORMAL)

    def _on_manual_click(self):
        manual_win = tk.Toplevel(self._window)
        manual_win.title("Manual Download Instructions")
        manual_win.configure(bg=self._bg)
        manual_win.resizable(False, False)
        manual_win.attributes("-toolwindow", True)

        width, height = 560, 460
        parent_x = self._window.winfo_x()
        parent_y = self._window.winfo_y()
        parent_w = self._window.winfo_width()
        x = parent_x + (parent_w - width) // 2
        y = parent_y + 30
        manual_win.geometry(f"{width}x{height}+{x}+{y}")

        apply_dark_title_bar(manual_win)
        manual_win.transient(self._window)
        manual_win.grab_set()
        manual_win.after(50, lambda: apply_dark_title_bar(manual_win))

        container = tk.Frame(manual_win, bg=self._bg)
        container.pack(fill=tk.BOTH, expand=True, padx=24, pady=24)

        tk.Label(
            container,
            text="Manual Download Instructions",
            font=("Segoe UI Semibold", 14),
            fg=self._text,
            bg=self._bg,
        ).pack(anchor="w", pady=(0, 12))

        step1_frame = tk.Frame(container, bg=self._surface)
        step1_frame.pack(fill=tk.X, pady=(0, 12))
        step1_inner = tk.Frame(step1_frame, bg=self._surface)
        step1_inner.pack(fill=tk.X, padx=16, pady=12)

        tk.Label(
            step1_inner,
            text="Step 1: Download from Hugging Face",
            font=("Segoe UI Semibold", 10),
            fg=self._accent,
            bg=self._surface,
        ).pack(anchor="w", pady=(0, 6))

        url = self._manager.get_download_url(self._model_name) or ""
        url_label = tk.Label(
            step1_inner,
            text=url,
            font=("Consolas", 8),
            fg=self._accent,
            bg=self._surface,
            wraplength=480,
            justify="left",
            cursor="hand2",
        )
        url_label.pack(anchor="w", pady=(0, 6))

        def copy_url():
            manual_win.clipboard_clear()
            manual_win.clipboard_append(url)
            manual_win.update()
            url_label.config(text="Copied to clipboard!")
            manual_win.after(1500, lambda: url_label.config(text=url))

        url_label.bind("<Button-1>", lambda e: copy_url())
        tk.Button(
            step1_inner,
            text="Copy URL",
            font=("Segoe UI", 9),
            bg=self._border,
            fg=self._text,
            activebackground=self._accent,
            activeforeground=self._text,
            bd=0,
            padx=12,
            pady=4,
            cursor="hand2",
            command=copy_url,
        ).pack(anchor="w")

        model_file = GIGAAM_MODELS.get(self._model_name, {}).get("file", f"{self._model_name}.gguf")
        folder_path = str(self._manager._models_dir)

        step2_frame = tk.Frame(container, bg=self._surface)
        step2_frame.pack(fill=tk.X, pady=(0, 12))
        step2_inner = tk.Frame(step2_frame, bg=self._surface)
        step2_inner.pack(fill=tk.X, padx=16, pady=12)

        tk.Label(
            step2_inner,
            text="Step 2: Save the GGUF file into your CLD models folder",
            font=("Segoe UI Semibold", 10),
            fg=self._accent,
            bg=self._surface,
        ).pack(anchor="w", pady=(0, 6))

        tk.Label(
            step2_inner,
            text=f"File name: {model_file}\nDestination folder:",
            font=("Segoe UI", 9),
            fg=self._text_dim,
            bg=self._surface,
            justify="left",
        ).pack(anchor="w", pady=(0, 4))

        folder_label = tk.Label(
            step2_inner,
            text=folder_path,
            font=("Consolas", 8),
            fg=self._yellow,
            bg=self._surface,
            wraplength=480,
            justify="left",
        )
        folder_label.pack(anchor="w", pady=(0, 6))

        def copy_path():
            manual_win.clipboard_clear()
            manual_win.clipboard_append(folder_path)
            manual_win.update()
            folder_label.config(text="Copied to clipboard!")
            manual_win.after(1500, lambda: folder_label.config(text=folder_path))

        folder_label.bind("<Button-1>", lambda e: copy_path())
        tk.Button(
            step2_inner,
            text="Copy Folder Path",
            font=("Segoe UI", 9),
            bg=self._border,
            fg=self._text,
            activebackground=self._accent,
            activeforeground=self._text,
            bd=0,
            padx=12,
            pady=4,
            cursor="hand2",
            command=copy_path,
        ).pack(anchor="w")

        tk.Button(
            container,
            text="Close",
            font=("Segoe UI", 10),
            bg=self._surface,
            fg=self._text,
            activebackground=self._border,
            activeforeground=self._text,
            bd=0,
            padx=20,
            pady=10,
            cursor="hand2",
            command=manual_win.destroy,
        ).pack(side=tk.RIGHT)

    def _on_exit_click(self):
        self._result = False
        self._close()
        if self._on_exit:
            self._on_exit()

    def _close(self):
        if self._ui_pump_id and self._window:
            try:
                self._window.after_cancel(self._ui_pump_id)
            except Exception:
                pass
            self._ui_pump_id = None

        if self._window:
            try:
                self._window.grab_release()
                self._window.destroy()
            except Exception:
                pass
            self._window = None

        if self._root:
            try:
                self._root.quit()
            except Exception:
                pass
            self._root = None

        if self._result is True and self._on_success:
            self._on_success()
