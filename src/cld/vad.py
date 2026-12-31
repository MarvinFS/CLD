"""Universal Silero VAD v6.2 speech activity gate via transcribe-cpp (MIT License).

Runs bundled ``silero-vad-v6.2-F32.gguf`` (1.18 MiB) on the native transcribe.cpp
CPU backend to filter digital silence, room noise, and mic hiss in both batch and
live-typing modes before ASR inference runs.
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Optional

import numpy as np

from cld.runtime import is_frozen as _is_frozen

_logger = logging.getLogger(__name__)
_native_logger = logging.getLogger("cld.transcribe_cpp")

_VAD_SR = 16000
_VAD_FILENAME = "silero-vad-v6.2-F32.gguf"
_SLICE_SAMPLES = 8000  # 0.5 s slices for sub-millisecond early exit on speech
VAD_FRAME_SAMPLES = 512  # 32 ms frame size emitted by Silero VAD v6.2 at 16 kHz

# Empirically calibrated on 155-clip benchmark: loudest silence/-48 dBFS noise
# peaked at p=0.1163; quietest -61 dBFS far-field speech scored p>=0.3641.
DEFAULT_SPEECH_THRESHOLD = 0.25

_DIGITAL_SILENCE_PEAK = 1e-5
_FALLBACK_SPEECH_PEAK = 1e-3

_model_lock = threading.Lock()
_vad_model: Optional[object] = None
_vad_unavailable: bool = False
_log_installed: bool = False


def install_transcribe_log_bridge() -> None:
    """Route transcribe.cpp native stderr messages to Python debug logging once."""
    global _log_installed
    if _log_installed:
        return
    with _model_lock:
        if _log_installed:
            return
        try:
            import transcribe_cpp as tc

            def _on_log(level: int, message: str) -> None:
                msg = message.strip()
                if not msg:
                    return
                if level == 3:
                    _native_logger.warning("%s", msg)
                else:
                    _native_logger.debug("%s", msg)

            tc.set_log_callback(_on_log)
            _log_installed = True
        except Exception:
            pass


def get_vad_model_path() -> Path:
    """Locate bundled ``silero-vad-v6.2-F32.gguf`` across source, wheel, and frozen builds."""
    pkg_asset = Path(__file__).resolve().parent / "assets" / _VAD_FILENAME
    if pkg_asset.exists():
        return pkg_asset

    if _is_frozen():
        exe_dir = Path(sys.executable).parent
        candidates = [
            exe_dir / "_internal" / "cld" / "assets" / _VAD_FILENAME,
            exe_dir / "cld" / "assets" / _VAD_FILENAME,
            exe_dir / "_internal" / _VAD_FILENAME,
            exe_dir / _VAD_FILENAME,
        ]
        if hasattr(sys, "_MEIPASS"):
            meipass = Path(sys._MEIPASS)
            candidates.append(meipass / "cld" / "assets" / _VAD_FILENAME)
            candidates.append(meipass / _VAD_FILENAME)
        for candidate in candidates:
            if candidate.exists():
                return candidate

    return pkg_asset


def _get_vad_model() -> Optional[object]:
    """Lazy-load the 1.18 MiB Silero VAD GGUF on CPU (~2 ms via mmap)."""
    global _vad_model, _vad_unavailable
    if _vad_model is not None:
        return _vad_model
    if _vad_unavailable:
        return None

    install_transcribe_log_bridge()

    with _model_lock:
        if _vad_model is not None:
            return _vad_model
        if _vad_unavailable:
            return None

        model_path = get_vad_model_path()
        if not model_path.exists():
            _logger.warning("Silero VAD GGUF not found at %s; using amplitude fallback", model_path)
            _vad_unavailable = True
            return None

        try:
            import transcribe_cpp as tc

            _vad_model = tc.Model(model_path, backend="cpu")
            return _vad_model
        except Exception as exc:
            _logger.warning("Silero VAD unavailable (%s); using amplitude fallback", exc)
            _vad_unavailable = True
            return None


def _prepare_pcm_16k(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    """Return 1-D contiguous 16 kHz float32 PCM with finite values."""
    pcm = np.asarray(audio, dtype=np.float32).reshape(-1)
    if pcm.size == 0:
        return pcm
    if not np.isfinite(pcm).all():
        pcm = np.nan_to_num(pcm, nan=0.0, posinf=0.0, neginf=0.0)
    if sample_rate != _VAD_SR and sample_rate > 0:
        step = sample_rate / _VAD_SR
        idx = np.arange(0.0, float(pcm.size), step)
        pcm = np.interp(idx, np.arange(pcm.size, dtype=np.float64), pcm).astype(np.float32)
    return np.ascontiguousarray(pcm, dtype=np.float32)


def has_speech(
    audio: np.ndarray,
    sample_rate: int = _VAD_SR,
    threshold: float = DEFAULT_SPEECH_THRESHOLD,
) -> bool:
    """Return True if ``audio`` contains human speech above ``threshold``.

    Streams 0.5 s windows through a lightweight ``VadSession`` and returns True
    as soon as any 32 ms frame crosses ``threshold`` (< 1 ms typical on speech).
    """
    if audio is None:
        return False
    pcm = _prepare_pcm_16k(audio, sample_rate)
    if pcm.size == 0:
        return False

    peak = float(np.max(np.abs(pcm)))
    if peak < _DIGITAL_SILENCE_PEAK:
        return False

    model = _get_vad_model()
    if model is None:
        return peak >= _FALLBACK_SPEECH_PEAK

    try:
        with model.vad_session(n_threads=1) as vs:
            for offset in range(0, pcm.size, _SLICE_SAMPLES):
                res = vs.stream_feed(pcm[offset : offset + _SLICE_SAMPLES])
                if res.probs and max(res.probs) >= threshold:
                    return True
            tail = vs.stream_flush()
            return bool(tail.probs and max(tail.probs) >= threshold)
    except Exception:
        _logger.debug("Silero VAD check failed; falling back to peak check", exc_info=True)
        return peak >= _FALLBACK_SPEECH_PEAK


class VadGate:
    """Stateful streaming Silero VAD gate for live typing.

    Maintains a per-recording ``VadSession`` across incoming chunks until speech
    is observed, then closes the session and latches ``speech_detected = True``.
    """

    def __init__(
        self,
        sample_rate: int = _VAD_SR,
        threshold: float = DEFAULT_SPEECH_THRESHOLD,
    ):
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.speech_detected = False
        self._session: Optional[object] = None
        self._seen_nonzero = False

    def close(self) -> None:
        """Release the underlying native VadSession if open."""
        sess, self._session = self._session, None
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    def accept(self, chunk: np.ndarray) -> bool:
        """Feed an audio chunk and return True once speech has been detected."""
        if self.speech_detected:
            return True
        if chunk is None:
            return False

        pcm = _prepare_pcm_16k(chunk, self.sample_rate)
        if pcm.size == 0:
            return False

        peak = float(np.max(np.abs(pcm)))
        if not self._seen_nonzero and peak < _DIGITAL_SILENCE_PEAK:
            return False
        self._seen_nonzero = True

        model = _get_vad_model()
        if model is None:
            if peak >= _FALLBACK_SPEECH_PEAK:
                self.speech_detected = True
            return self.speech_detected

        try:
            if self._session is None:
                self._session = model.vad_session(n_threads=1)
            res = self._session.stream_feed(pcm)
            if res.probs and max(res.probs) >= self.threshold:
                self.speech_detected = True
                self.close()
                return True
        except Exception:
            _logger.debug("Streaming VAD feed failed", exc_info=True)
            self.close()
            if peak >= _FALLBACK_SPEECH_PEAK:
                self.speech_detected = True
        return self.speech_detected

    def flush(self) -> bool:
        """Score any trailing sub-frame samples and close the native session."""
        if self.speech_detected:
            self.close()
            return True
        if self._session is None:
            return False
        try:
            res = self._session.stream_flush()
            if res.probs and max(res.probs) >= self.threshold:
                self.speech_detected = True
        except Exception:
            _logger.debug("Streaming VAD flush failed", exc_info=True)
        finally:
            self.close()
        return self.speech_detected

    def __del__(self):
        self.close()


class VadFrameScorer:
    """Continuous 32 ms (512-sample) Silero VAD frame scorer for live clause commits.

    Keeps a single stateful ``VadSession`` open across sequential audio blocks so
    LSTM context is preserved across chunk boundaries without re-scoring samples.
    """

    def __init__(self):
        self._session: Optional[object] = None

    def close(self) -> None:
        """Release the underlying native VadSession if open."""
        sess, self._session = self._session, None
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    def score_frames(self, pcm_16k: np.ndarray) -> list[float]:
        """Score ``N * 512`` contiguous 16 kHz float32 samples and return ``N`` probabilities."""
        pcm = _prepare_pcm_16k(pcm_16k, _VAD_SR)
        n_frames = pcm.size // VAD_FRAME_SAMPLES
        if n_frames <= 0:
            return []
        trimmed = pcm[: n_frames * VAD_FRAME_SAMPLES]

        model = _get_vad_model()
        if model is None:
            frames = trimmed.reshape(n_frames, VAD_FRAME_SAMPLES)
            peaks = np.max(np.abs(frames), axis=1)
            return [1.0 if float(p) >= _FALLBACK_SPEECH_PEAK else 0.0 for p in peaks]

        try:
            if self._session is None:
                self._session = model.vad_session(n_threads=1)
            res = self._session.stream_feed(trimmed)
            if res.probs is not None and len(res.probs) == n_frames:
                return [float(p) for p in res.probs]
            probs = [float(p) for p in (res.probs or ())]
            if len(probs) < n_frames:
                probs.extend([0.0] * (n_frames - len(probs)))
            return probs[:n_frames]
        except Exception:
            _logger.debug("VadFrameScorer stream_feed failed; using amplitude fallback", exc_info=True)
            self.close()
            frames = trimmed.reshape(n_frames, VAD_FRAME_SAMPLES)
            peaks = np.max(np.abs(frames), axis=1)
            return [1.0 if float(p) >= _FALLBACK_SPEECH_PEAK else 0.0 for p in peaks]

    def __del__(self):
        self.close()
