"""STT engine construction and validation."""

from cld.config import Config
from cld.engines import STTEngine
from cld.engines.gigaam import GigaAMEngine, is_gpu_supported
from cld.errors import EngineError


def build_engine(config: Config) -> STTEngine:
    """Create the GigaAM engine instance from ``config``."""
    if config.engine.type != "gigaam":
        raise EngineError(f"Unknown engine '{config.engine.type}'")

    use_gpu = False if config.engine.force_cpu else None
    gpu_device = config.engine.gpu_device
    if gpu_device == -1 and use_gpu is not False and is_gpu_supported():
        gpu_device = 0

    return GigaAMEngine(
        model_name=config.engine.model,
        language=config.engine.language,
        use_gpu=use_gpu,
        gpu_device=gpu_device,
    )
