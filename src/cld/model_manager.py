"""Model management for CLD - download, SHA-256 verification, and caching.

CLD standardizes on a single multilingual speech model:
``GigaAM Multilingual v2 e2e-RNNT`` (Q5_K_M GGUF, 556 MB), verified against a
pinned SHA-256 digest and exact byte size before activation.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_GIGAAM_MODEL = "gigaam-v2-q5_k_m"

GIGAAM_MODELS = {
    "gigaam-v2-q5_k_m": {
        "file": "gigaam-multilingual-v2-e2e-rnnt-Q5_K_M.gguf",
        "url": (
            "https://huggingface.co/handy-computer/gigaam-multilingual-v2-e2e-rnnt-gguf/"
            "resolve/main/gigaam-multilingual-v2-e2e-rnnt-Q5_K_M.gguf"
        ),
        "size": "556 MB",
        "size_bytes": 555_713_664,
        "sha256": "229689d98286bd7f17698f33b8f7c8839567d66b256e29813ad1ab601d090031",
        "ram": "1.5GB",
        "cores": 4,
        "description": (
            "GigaAM Multilingual v2 (21 languages, auto-detected, punctuated). "
            "Runs on Vulkan GPU (~0.2 s) or CPU (~0.4 s). Does not support Ukrainian."
        ),
    },
}

_REGISTRIES = {
    "gigaam": GIGAAM_MODELS,
}

METADATA_FILE = "models.json"


def get_spec(engine: str, model_name: str) -> dict:
    """Return the model specification dict for ``(engine, model_name)``."""
    try:
        registry = _REGISTRIES[engine]
    except KeyError:
        raise KeyError(f"Unknown engine: {engine!r}")
    return registry[model_name]


def has_spec(engine: str, model_name: str) -> bool:
    """True if ``(engine, model_name)`` resolves to a known model spec."""
    registry = _REGISTRIES.get(engine)
    return bool(registry) and model_name in registry


def get_models(engine: str = "gigaam") -> dict:
    """Return a copy of the model registry for ``engine``."""
    registry = _REGISTRIES.get(engine)
    return dict(registry) if registry else {}


def get_models_dir() -> Path:
    """Get CLD models directory (honors CLD_CONFIG_DIR via Config.get_config_dir)."""
    from cld.config import Config

    return Config.get_config_dir() / "models"


def setup_model_cache() -> None:
    """Ensure the models cache directory exists."""
    models_dir = get_models_dir()
    models_dir.mkdir(parents=True, exist_ok=True)


class ModelManager:
    """Manages GigaAM GGUF model download, SHA-256 verification, and disk cache."""

    def __init__(self):
        setup_model_cache()
        self._models_dir = get_models_dir()
        self._metadata_path = self._models_dir / METADATA_FILE
        self._metadata = self._load_metadata()

    def _load_metadata(self) -> dict:
        if self._metadata_path.exists():
            try:
                with open(self._metadata_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as exc:
                logger.warning("Failed to load model metadata: %s", exc)
        return {}

    def _save_metadata(self) -> None:
        tmp = self._metadata_path.with_suffix(self._metadata_path.suffix + ".tmp")
        try:
            self._models_dir.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._metadata, f, indent=2)
            os.replace(tmp, self._metadata_path)
        except Exception as exc:
            logger.warning("Failed to save model metadata: %s", exc)
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    @staticmethod
    def _download_file(
        url: str,
        dest: Path,
        progress_callback: Optional[Callable[[int, int, float], None]] = None,
        timeout: float = 30.0,
    ) -> None:
        """Stream ``url`` to ``dest`` in 1 MB chunks with a socket timeout."""
        chunk_size = 1024 * 1024
        downloaded = 0
        last_time = time.monotonic()
        last_downloaded = 0

        req = urllib.request.Request(url, headers={"User-Agent": "CLD"})
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
            content_length = resp.headers.get("Content-Length")
            total_size = int(content_length) if content_length and content_length.isdigit() else -1
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_time >= 0.5:
                    dt = now - last_time
                    speed_mbps = ((downloaded - last_downloaded) / dt) / (1024 * 1024) if dt > 0 else 0.0
                    if progress_callback:
                        progress_callback(downloaded, total_size, speed_mbps)
                    last_time = now
                    last_downloaded = downloaded
            if progress_callback and downloaded > last_downloaded:
                dt = max(time.monotonic() - last_time, 1e-6)
                speed_mbps = ((downloaded - last_downloaded) / dt) / (1024 * 1024)
                progress_callback(downloaded, total_size, speed_mbps)

    @staticmethod
    def _compute_sha256(file_path: Path) -> str:
        digest = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _get_model_path(self, model_name: str) -> Path:
        if not has_spec("gigaam", model_name):
            return self._models_dir / f"{model_name}.gguf"
        return self._models_dir / get_spec("gigaam", model_name)["file"]

    def _verify_hash(self, file_path: Path, model_name: str) -> tuple[bool, str]:
        if not has_spec("gigaam", model_name):
            return False, f"Unknown model: {model_name}"

        spec = get_spec("gigaam", model_name)
        expected_hash = spec.get("sha256")
        expected_size = spec.get("size_bytes")
        if not expected_hash or not expected_size:
            return False, f"No pinned SHA-256 for {model_name}; refusing to trust file"

        try:
            stat = file_path.stat()
        except OSError as exc:
            return False, f"Failed to stat file: {exc}"

        if stat.st_size != expected_size:
            return False, (
                f"Size mismatch for {model_name}: expected {expected_size} bytes, "
                f"got {stat.st_size} bytes"
            )

        cached = self._metadata.get(model_name) or {}
        if (
            cached.get("sha256") == expected_hash
            and cached.get("size") == stat.st_size
            and cached.get("mtime") == int(stat.st_mtime)
        ):
            return True, ""

        try:
            logger.info("Verifying SHA-256 of %s (%d bytes)...", model_name, stat.st_size)
            actual_hash = self._compute_sha256(file_path)
        except OSError as exc:
            return False, f"Failed to read file: {exc}"

        if actual_hash != expected_hash:
            return False, (
                f"SHA-256 mismatch for {model_name}: expected {expected_hash}, "
                f"got {actual_hash}"
            )

        self._metadata[model_name] = {
            "sha256": actual_hash,
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
        }
        self._save_metadata()
        return True, ""

    def is_model_available(self, model_name: str, verify_hash: bool = False) -> bool:
        if not has_spec("gigaam", model_name):
            logger.warning("Unknown model: %s", model_name)
            return False
        model_path = self._get_model_path(model_name)
        if not model_path.exists():
            return False
        if verify_hash:
            valid, _ = self._verify_hash(model_path, model_name)
            return valid
        return model_path.stat().st_size == get_spec("gigaam", model_name)["size_bytes"]

    def get_model_path(self, model_name: str) -> Optional[Path]:
        if not has_spec("gigaam", model_name):
            return None
        model_path = self._get_model_path(model_name)
        return model_path if model_path.exists() else None

    def download_model(
        self,
        model_name: str,
        progress_callback: Optional[Callable[[int, int, float], None]] = None,
    ) -> tuple[bool, str]:
        if not has_spec("gigaam", model_name):
            return False, f"Unknown model: {model_name}"

        spec = get_spec("gigaam", model_name)
        filename = spec["file"]
        url = spec["url"]
        target_path = self._models_dir / filename
        temp_path = target_path.with_suffix(target_path.suffix + ".tmp")

        self._models_dir.mkdir(parents=True, exist_ok=True)
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass

        try:
            logger.info("Downloading model: %s from %s", model_name, url)
            self._download_file(url, temp_path, progress_callback)

            ok, err = self._verify_hash(temp_path, model_name)
            if not ok:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                return False, f"Verification failed: {err}"

            os.replace(temp_path, target_path)
            try:
                stat = target_path.stat()
                self._metadata[model_name] = {
                    "sha256": spec["sha256"],
                    "size": stat.st_size,
                    "mtime": int(stat.st_mtime),
                }
                self._save_metadata()
            except Exception:
                pass

            return True, ""
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False, f"Model not found: {filename}"
            return False, f"HTTP error {exc.code}: {exc.reason}"
        except urllib.error.URLError as exc:
            return False, f"Network error: {exc.reason}"
        except OSError as exc:
            return False, f"Disk error: {exc}"
        except Exception as exc:
            logger.exception("Model download failed")
            return False, f"Download failed: {exc}"
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def validate_model(self, model_name: str) -> tuple[bool, str]:
        if not has_spec("gigaam", model_name):
            return False, f"Unknown model: {model_name}"
        model_path = self.get_model_path(model_name)
        if not model_path:
            return False, "Model not found"
        return self._verify_hash(model_path, model_name)

    def remove_model(self, model_name: str) -> tuple[bool, str]:
        if not has_spec("gigaam", model_name):
            return False, f"Unknown model: {model_name}"
        path = self._get_model_path(model_name)
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            return False, f"Failed to delete {path.name}: {exc}"
        if self._metadata.pop(model_name, None) is not None:
            self._save_metadata()
        return True, ""

    def check_cpu_capabilities(self) -> tuple[bool, list[str], list[str]]:
        """Detect x86 SIMD instruction sets via Win32 IsProcessorFeaturePresent."""
        supported: list[str] = []
        missing: list[str] = []
        if sys.platform == "win32":
            try:
                from ctypes import wintypes

                is_present = ctypes.windll.kernel32.IsProcessorFeaturePresent
                is_present.argtypes = [wintypes.DWORD]
                is_present.restype = wintypes.BOOL
                for label, feat_id in (("SSE4.1", 37), ("AVX", 39), ("AVX2", 40), ("AVX512F", 41)):
                    if is_present(feat_id):
                        supported.append(label)
                    else:
                        missing.append(label)
            except Exception:
                supported = ["SSE4.1", "AVX", "AVX2"]
        else:
            supported = ["SSE4.1", "AVX", "AVX2"]
        return True, supported, missing

    def check_hardware_compatibility(self, model_name: str) -> tuple[bool, str]:
        """Check RAM and CPU core recommendations for ``model_name``."""
        if not has_spec("gigaam", model_name):
            return False, f"Unknown model: {model_name}"

        spec = get_spec("gigaam", model_name)
        warnings: list[str] = []
        cpu_cores = os.cpu_count() or 1
        if cpu_cores < 2:
            return False, "Need at least 2 CPU cores"
        if cpu_cores < spec["cores"]:
            warnings.append(f"Model recommends {spec['cores']}+ CPU cores, you have {cpu_cores}")

        try:
            import psutil

            available_gb = psutil.virtual_memory().available / (1024**3)
            required_gb = float(spec["ram"].rstrip("GB"))
            if available_gb < required_gb:
                warnings.append(
                    f"Model needs ~{spec['ram']} RAM, ~{available_gb:.1f}GB available"
                )
        except Exception:
            pass

        return True, "; ".join(warnings)

    def get_model_info(self, model_name: str) -> Optional[dict]:
        return get_spec("gigaam", model_name) if has_spec("gigaam", model_name) else None

    def get_download_url(self, model_name: str) -> Optional[str]:
        return get_spec("gigaam", model_name)["url"] if has_spec("gigaam", model_name) else None

    # Engine-aware dispatchers kept for daemon / dialog callers.
    def is_engine_model_available(
        self, engine: str, model_name: str, verify_hash: bool = False
    ) -> bool:
        return engine == "gigaam" and self.is_model_available(model_name, verify_hash=verify_hash)

    def download_engine_model(
        self,
        engine: str,
        model_name: str,
        progress_callback: Optional[Callable[[int, int, float], None]] = None,
    ) -> tuple[bool, str]:
        if engine != "gigaam":
            return False, f"Unknown engine: {engine}"
        return self.download_model(model_name, progress_callback)

    def validate_engine_model(self, engine: str, model_name: str) -> tuple[bool, str]:
        if engine != "gigaam":
            return False, f"Unknown engine: {engine}"
        return self.validate_model(model_name)

    def remove_engine_model(self, engine: str, model_name: str) -> tuple[bool, str]:
        if engine != "gigaam":
            return False, f"Unknown engine: {engine}"
        return self.remove_model(model_name)

    def get_engine_download_url(self, engine: str, model_name: str) -> Optional[str]:
        if engine != "gigaam":
            return None
        return self.get_download_url(model_name)
