"""Configuration management for CLD."""

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from cld.model_manager import DEFAULT_GIGAAM_MODEL, GIGAAM_MODELS

logger = logging.getLogger(__name__)

# Configuration schema version for migrations
CONFIG_VERSION = 2

# GigaAM Multilingual v2 supported language codes ("auto" + 21 ISO codes).
# Note: GigaAM Multilingual v2 does NOT include Ukrainian ("uk").
GIGAAM_LANGUAGES = (
    "auto",
    "ru",
    "en",
    "ro",
    "de",
    "es",
    "fr",
    "it",
    "nl",
    "pl",
    "pt",
    "be",
    "kk",
    "uz",
    "ky",
    "az",
    "hy",
    "ka",
    "tg",
    "tk",
    "tt",
    "ba",
)

LIVE_TYPING_MODES = ("stable", "inplace")


@dataclass
class ActivationConfig:
    """Activation key settings."""

    key: str = "alt_r"  # Right Alt (AltGr); left Alt keeps opening app menus
    scancode: int = 56  # Scancode is informational only; matching uses key name
    modifiers: list = field(default_factory=list)
    mode: Literal["push_to_talk", "toggle"] = "push_to_talk"
    enabled: bool = True


@dataclass
class EngineConfig:
    """STT engine settings (GigaAM Multilingual v2 on transcribe-cpp)."""

    type: Literal["gigaam"] = "gigaam"
    model: str = DEFAULT_GIGAAM_MODEL
    language: str = "auto"  # "auto" or any code in GIGAAM_LANGUAGES
    force_cpu: bool = False  # Force CPU-only mode even when a Vulkan GPU is present
    gpu_device: int = -1  # -1 = auto-select first Vulkan GPU, 0/1/... = explicit GPU
    live_typing: bool = True  # Type while speaking (Vulkan GPU and CPU)
    live_typing_mode: Literal["stable", "inplace"] = "stable"  # "stable" (0 backspaces) or "inplace"


@dataclass
class OutputConfig:
    """Output settings."""

    mode: Literal["injection", "clipboard", "auto"] = "auto"
    sound_effects: bool = True


@dataclass
class RecordingConfig:
    """Recording settings."""

    max_seconds: int = 300
    sample_rate: int = 16000
    input_device: str = ""  # Input device name ("" = system default)


@dataclass
class UIConfig:
    """UI settings."""

    overlay_position: list = field(default_factory=lambda: [960, 1000])
    show_on_startup: bool = True


@dataclass
class Config:
    """CLD configuration."""

    version: int = CONFIG_VERSION
    activation: ActivationConfig = field(default_factory=ActivationConfig)
    engine: EngineConfig = field(default_factory=EngineConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    ui: UIConfig = field(default_factory=UIConfig)

    @property
    def hotkey(self) -> str:
        """Build hotkey string from activation key and modifiers."""
        special_keys = {
            "alt", "alt_l", "alt_r", "alt_gr",
            "ctrl", "ctrl_l", "ctrl_r",
            "shift", "shift_l", "shift_r",
            "cmd", "cmd_l", "cmd_r", "win", "meta",
            "space", "tab", "enter", "return", "esc", "escape",
            "backspace", "delete", "insert", "home", "end",
            "page_up", "page_down", "caps_lock", "num_lock", "scroll_lock",
            "print_screen", "pause",
            "up", "down", "left", "right",
            "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
        }

        parts = [f"<{mod}>" for mod in self.activation.modifiers]
        key = self.activation.key.lower()
        if key in special_keys:
            parts.append(f"<{key}>")
        else:
            parts.append(self.activation.key)
        return "+".join(parts)

    @property
    def mode(self) -> str:
        return "toggle" if self.activation.mode == "toggle" else "push-to-talk"

    @property
    def model_name(self) -> str:
        return self.engine.model

    @property
    def sample_rate(self) -> int:
        return self.recording.sample_rate

    @property
    def max_recording_seconds(self) -> int:
        return self.recording.max_seconds

    @property
    def output_mode(self) -> str:
        return self.output.mode

    @property
    def sound_effects(self) -> bool:
        return self.output.sound_effects

    @classmethod
    def get_config_dir(cls) -> Path:
        """Get the configuration directory path (%LOCALAPPDATA%\\CLD on Windows)."""
        override = os.environ.get("CLD_CONFIG_DIR")
        if override:
            raw_path = Path(override).expanduser()
            if not raw_path.is_absolute():
                logger.warning("CLD_CONFIG_DIR must be absolute path, ignoring: %s", override)
            else:
                override_path = raw_path.resolve()
                system_root = os.environ.get("SYSTEMROOT", "C:\\Windows")
                is_system_dir = False
                for sd in [Path(system_root)]:
                    try:
                        override_path.relative_to(sd.resolve())
                        is_system_dir = True
                        break
                    except ValueError:
                        pass
                if is_system_dir:
                    logger.warning("CLD_CONFIG_DIR cannot be system directory, ignoring: %s", override)
                else:
                    override_path.mkdir(parents=True, exist_ok=True)
                    return override_path

        local_app_data = os.environ.get("LOCALAPPDATA")
        config_dir = Path(local_app_data) / "CLD" if local_app_data else Path.home() / ".cld"
        config_dir.mkdir(parents=True, exist_ok=True)
        return config_dir

    @classmethod
    def get_config_path(cls) -> Path:
        return cls.get_config_dir() / "settings.json"

    @classmethod
    def load(cls) -> "Config":
        config_path = cls.get_config_path()
        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return cls._from_dict(data)
            except Exception:
                logger.exception("Failed to load config; using defaults")
                return cls()
        return cls()

    @classmethod
    def _from_dict(cls, data: dict) -> "Config":
        """Create Config from dictionary, migrating legacy Whisper/Nemotron fields."""
        config = cls()

        if not isinstance(data, dict):
            logger.warning("Config root is not a dict; using all defaults")
            return config.validate()

        act = data.get("activation")
        if isinstance(act, dict):
            config.activation = ActivationConfig(
                key=act.get("key", config.activation.key),
                scancode=act.get("scancode", config.activation.scancode),
                modifiers=act.get("modifiers", config.activation.modifiers),
                mode=act.get("mode", config.activation.mode),
                enabled=act.get("enabled", config.activation.enabled),
            )
        elif act is not None:
            logger.warning("Invalid 'activation' section (type %s); using defaults", type(act).__name__)

        eng = data.get("engine")
        if isinstance(eng, dict):
            force_cpu = eng.get("force_cpu", False)
            if not force_cpu and eng.get("device") == "cpu":
                force_cpu = True
            # Migrate legacy nemotron_language if compatible with GigaAM
            language = eng.get("language", eng.get("nemotron_language", config.engine.language))
            config.engine = EngineConfig(
                type=eng.get("type", config.engine.type),
                model=eng.get("model", config.engine.model),
                language=language,
                force_cpu=force_cpu,
                gpu_device=eng.get("gpu_device", config.engine.gpu_device),
                live_typing=eng.get("live_typing", config.engine.live_typing),
                live_typing_mode=eng.get("live_typing_mode", config.engine.live_typing_mode),
            )
        elif eng is not None:
            logger.warning("Invalid 'engine' section (type %s); using defaults", type(eng).__name__)

        out = data.get("output")
        if isinstance(out, dict):
            config.output = OutputConfig(
                mode=out.get("mode", config.output.mode),
                sound_effects=out.get("sound_effects", config.output.sound_effects),
            )
        elif out is not None:
            logger.warning("Invalid 'output' section (type %s); using defaults", type(out).__name__)

        rec = data.get("recording")
        if isinstance(rec, dict):
            config.recording = RecordingConfig(
                max_seconds=rec.get("max_seconds", config.recording.max_seconds),
                sample_rate=rec.get("sample_rate", config.recording.sample_rate),
                input_device=rec.get("input_device", config.recording.input_device),
            )
        elif rec is not None:
            logger.warning("Invalid 'recording' section (type %s); using defaults", type(rec).__name__)

        ui = data.get("ui")
        if isinstance(ui, dict):
            config.ui = UIConfig(
                overlay_position=ui.get("overlay_position", config.ui.overlay_position),
                show_on_startup=ui.get("show_on_startup", config.ui.show_on_startup),
            )
        elif ui is not None:
            logger.warning("Invalid 'ui' section (type %s); using defaults", type(ui).__name__)

        return config.validate()

    def to_dict(self) -> dict:
        return {
            "version": CONFIG_VERSION,
            "activation": asdict(self.activation),
            "engine": asdict(self.engine),
            "output": asdict(self.output),
            "recording": asdict(self.recording),
            "ui": asdict(self.ui),
        }

    def save(self) -> bool:
        """Save configuration atomically with inter-process file locking."""
        config_path = self.get_config_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = config_path.with_suffix(config_path.suffix + ".lock")

        lock_fh = None
        locked = False
        try:
            try:
                lock_fh = open(lock_path, "a+b")
            except OSError as exc:
                logger.debug("Could not open config lock file %s: %s", lock_path, exc)

            if lock_fh is not None:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                        else:  # pragma: no cover
                            import fcntl

                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        time.sleep(0.05)

            temp_file = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w",
                    delete=False,
                    dir=str(config_path.parent),
                    encoding="utf-8",
                    suffix=".json",
                ) as handle:
                    temp_file = Path(handle.name)
                    json.dump(self.to_dict(), handle, indent=2)

                delays = [0.1, 0.2, 0.4]
                for attempt, delay in enumerate(delays):
                    try:
                        os.replace(temp_file, config_path)
                        return True
                    except (PermissionError, OSError):
                        if attempt < len(delays) - 1:
                            time.sleep(delay)
                        else:
                            raise
                return False
            except Exception:
                logger.exception("Failed to save config")
                return False
            finally:
                if temp_file and temp_file.exists():
                    try:
                        temp_file.unlink()
                    except OSError:
                        pass
        finally:
            if lock_fh is not None:
                if locked:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:  # pragma: no cover
                            import fcntl

                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    lock_fh.close()
                except OSError:
                    pass

    def validate(self) -> "Config":
        """Validate and normalize configuration values."""
        self.version = CONFIG_VERSION

        if not isinstance(self.activation.key, str) or not self.activation.key.strip():
            self.activation.key = ActivationConfig.key
            self.activation.scancode = ActivationConfig.scancode
        else:
            key_aliases = {
                "left_windows": "cmd_l",
                "left windows": "cmd_l",
                "left_win": "cmd_l",
                "left win": "cmd_l",
                "right_windows": "cmd_r",
                "right windows": "cmd_r",
                "right_win": "cmd_r",
                "right win": "cmd_r",
                "windows": "cmd",
                "win": "cmd",
                "meta": "cmd",
            }
            norm_key = self.activation.key.strip().lower()
            if norm_key in key_aliases:
                self.activation.key = key_aliases[norm_key]

        if self.activation.mode not in ("push_to_talk", "toggle"):
            logger.warning("Invalid mode '%s'; defaulting to 'push_to_talk'", self.activation.mode)
            self.activation.mode = "push_to_talk"

        self.activation.enabled = bool(self.activation.enabled)

        mod_aliases = {
            "ctrl": "ctrl",
            "shift": "shift",
            "alt": "alt",
            "alt_gr": "alt",
            "cmd": "cmd",
            "meta": "cmd",
            "win": "cmd",
        }
        mod_families = {
            "ctrl": {"ctrl", "ctrl_l", "ctrl_r"},
            "shift": {"shift", "shift_l", "shift_r"},
            "alt": {"alt", "alt_l", "alt_r", "alt_gr"},
            "cmd": {"cmd", "cmd_l", "cmd_r", "win", "meta"},
        }
        key_lower = self.activation.key.lower()
        redundant_family = next(
            (fam for fam, members in mod_families.items() if key_lower in members),
            None,
        )

        if not isinstance(self.activation.modifiers, list):
            self.activation.modifiers = []
        else:
            filtered: list[str] = []
            for m in self.activation.modifiers:
                if not isinstance(m, str) or m.lower() not in mod_aliases:
                    continue
                canonical = mod_aliases[m.lower()]
                if canonical == redundant_family:
                    continue
                if canonical not in filtered:
                    filtered.append(canonical)
            self.activation.modifiers = filtered

        try:
            self.activation.scancode = max(0, int(self.activation.scancode))
        except (TypeError, ValueError):
            self.activation.scancode = 0

        # Migrate legacy "whisper"/"nemotron" configs to "gigaam".
        if self.engine.type != "gigaam":
            logger.info("Migrating engine type %r -> 'gigaam'", self.engine.type)
            self.engine.type = "gigaam"

        if not isinstance(self.engine.model, str) or self.engine.model not in GIGAAM_MODELS:
            self.engine.model = DEFAULT_GIGAAM_MODEL

        if not isinstance(self.engine.language, str) or self.engine.language not in GIGAAM_LANGUAGES:
            self.engine.language = "auto"

        self.engine.force_cpu = bool(self.engine.force_cpu)
        self.engine.live_typing = bool(self.engine.live_typing)
        if (
            not isinstance(self.engine.live_typing_mode, str)
            or self.engine.live_typing_mode not in LIVE_TYPING_MODES
        ):
            self.engine.live_typing_mode = "stable"
        try:
            gpu_device = int(self.engine.gpu_device)
        except (TypeError, ValueError):
            gpu_device = -1
        if gpu_device < -1 or gpu_device > 15:
            gpu_device = -1
        self.engine.gpu_device = gpu_device

        if self.output.mode not in ("injection", "clipboard", "auto"):
            self.output.mode = "auto"
        self.output.sound_effects = bool(self.output.sound_effects)

        try:
            self.recording.max_seconds = int(self.recording.max_seconds)
        except (TypeError, ValueError):
            self.recording.max_seconds = 300
        self.recording.max_seconds = max(1, min(600, self.recording.max_seconds))

        if self.recording.sample_rate != 16000:
            self.recording.sample_rate = 16000
        if not isinstance(self.recording.input_device, str):
            self.recording.input_device = ""

        pos = self.ui.overlay_position
        if (
            not isinstance(pos, list)
            or len(pos) != 2
            or not all(isinstance(v, (int, float)) for v in pos)
        ):
            self.ui.overlay_position = [960, 1000]
        else:
            self.ui.overlay_position = [int(pos[0]), int(pos[1])]
        self.ui.show_on_startup = bool(self.ui.show_on_startup)

        return self
