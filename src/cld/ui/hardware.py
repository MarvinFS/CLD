"""Hardware detection for STT configuration and Vulkan GPU selection."""

import logging
import os
from dataclasses import dataclass
from typing import List, Optional

from cld.model_manager import DEFAULT_GIGAAM_MODEL, get_models

logger = logging.getLogger(__name__)


@dataclass
class GPUDeviceInfo:
    """Information about a single Vulkan GPU device."""

    index: int
    name: str


@dataclass
class HardwareInfo:
    """Hardware capability summary."""

    has_cuda: bool = False
    has_vulkan: bool = False
    gpu_name: Optional[str] = None
    cpu_cores: int = 1
    ram_gb: Optional[float] = None
    recommended_engine: str = "gigaam"
    recommended_model: str = DEFAULT_GIGAAM_MODEL

    @property
    def has_gpu(self) -> bool:
        return self.has_vulkan or self.has_cuda

    @property
    def gpu_backend(self) -> Optional[str]:
        if self.has_vulkan:
            return "Vulkan"
        if self.has_cuda:
            return "CUDA"
        return None

    @property
    def recommendation(self) -> str:
        return "Vulkan GPU" if self.has_gpu else "CPU"

    @property
    def summary(self) -> str:
        if self.has_gpu and self.gpu_name:
            backend = f" ({self.gpu_backend})" if self.gpu_backend else ""
            return f"{self.gpu_name}{backend}"
        return f"CPU ({self.cpu_cores} cores)"


def enumerate_gpus() -> List[GPUDeviceInfo]:
    """Return Vulkan GPUs registered with transcribe-cpp."""
    try:
        from cld.engines.gigaam import get_vulkan_devices

        return [GPUDeviceInfo(index=idx, name=name) for idx, name in get_vulkan_devices()]
    except Exception as exc:
        logger.debug("Vulkan GPU enumeration failed: %s", exc)
        return []


def detect_hardware() -> HardwareInfo:
    """Detect CPU, RAM, and Vulkan GPU capabilities."""
    info = HardwareInfo()

    try:
        info.cpu_cores = os.cpu_count() or 1
    except Exception:
        pass

    try:
        import psutil

        info.ram_gb = psutil.virtual_memory().total / (1024**3)
    except Exception:
        pass

    try:
        from cld.engines.gigaam import get_vulkan_devices, is_vulkan_supported

        info.has_vulkan = is_vulkan_supported()
        vulkan_devices = get_vulkan_devices()
        if vulkan_devices:
            info.gpu_name = vulkan_devices[0][1]
    except Exception as exc:
        logger.debug("GigaAM backend detection failed: %s", exc)

    return info


def get_available_models(engine: str = "gigaam") -> list[tuple[str, str]]:
    """Return available models as ``(model_key, display_label)`` tuples."""
    return [
        (name, f"{name} ({spec.get('size', '?')})")
        for name, spec in get_models(engine).items()
    ]
