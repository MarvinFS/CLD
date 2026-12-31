"""GigaAM Multilingual v2 STT engine backed by transcribe-cpp (Vulkan GPU + CPU)."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import List, Optional

import numpy as np

from cld.engines._timeout import FuturesTimeoutError, TimeoutRunner
from cld.model_manager import DEFAULT_GIGAAM_MODEL, ModelManager
from cld.vad import (
    DEFAULT_SPEECH_THRESHOLD,
    VAD_FRAME_SAMPLES,
    VadFrameScorer,
    has_speech,
    install_transcribe_log_bridge,
)

_tcpp_available = False
_tc = None
_import_error: Optional[str] = None
_vulkan_devices: list[tuple[int, str]] = []
_vulkan_raw_devices: list[object] = []

try:
    import transcribe_cpp as _tc

    install_transcribe_log_bridge()
    _tcpp_available = True
    try:
        for _dev in _tc.backends():
            if _dev.kind == "vulkan" or (_dev.device_type in ("gpu", "igpu") and _dev.kind != "cpu"):
                _idx = len(_vulkan_devices)
                _name = (_dev.description or _dev.name or f"GPU {_idx}").strip()
                _vulkan_devices.append((_idx, _name))
                _vulkan_raw_devices.append(_dev)
    except Exception:
        pass
except Exception as exc:  # pragma: no cover - exercised only without transcribe-cpp
    _import_error = f"{type(exc).__name__}: {exc}"


def is_vulkan_supported() -> bool:
    """True when at least one Vulkan GPU compute device is registered."""
    return bool(_vulkan_devices)


def get_vulkan_devices() -> list[tuple[int, str]]:
    """Return (index, name) tuples for detected Vulkan GPUs."""
    return list(_vulkan_devices)


def is_gpu_supported() -> bool:
    """True when GPU acceleration is available."""
    return is_vulkan_supported()


def get_gpu_backend() -> Optional[str]:
    """Return active GPU backend label ('Vulkan') or None if CPU-only."""
    return "Vulkan" if is_vulkan_supported() else None


def _default_cpu_threads() -> int:
    """Choose default CPU thread count from physical cores to avoid SMT oversubscription."""
    physical = None
    try:
        import psutil

        physical = psutil.cpu_count(logical=False)
    except Exception:
        pass
    if physical and physical > 0:
        return physical - 1 if physical > 4 else physical
    logical = os.cpu_count() or 8
    return max(4, logical // 2)


def _words_with_end_ms(result) -> list[tuple[str, int]]:
    """Reconstruct (word, end_ms) pairs from SentencePiece token timestamps."""
    tokens = getattr(result, "tokens", None) or ()
    if not tokens:
        text = (getattr(result, "text", "") or "").strip()
        return [(w, 0) for w in text.split()] if text else []

    words: list[tuple[str, int]] = []
    cur_chars: list[str] = []
    cur_end = 0
    for tok in tokens:
        piece = tok.text or ""
        if not piece:
            continue
        # SentencePiece word-boundary marker '▁' (U+2581) or ASCII space
        normalized = piece.replace("\u2581", " ")
        for ch in normalized:
            if ch.isspace():
                if cur_chars:
                    words.append(("".join(cur_chars), cur_end))
                    cur_chars = []
            else:
                cur_chars.append(ch)
                cur_end = int(tok.t1_ms)
    if cur_chars:
        words.append(("".join(cur_chars), cur_end))
    return words


class GigaAMEngine:
    """GigaAM Multilingual v2 e2e-RNNT engine via transcribe.cpp (GGUF).

    Runs on Vulkan GPU when available (NVIDIA, AMD, Intel) and automatically
    falls back to memory-mapped CPU inference with dynamic AVX-512 / AVX2 / SSE4.2
    dispatch when no GPU is present or ``use_gpu=False``.
    """

    def __init__(
        self,
        model_name: str = DEFAULT_GIGAAM_MODEL,
        language: str = "auto",
        n_threads: Optional[int] = None,
        use_gpu: Optional[bool] = None,
        gpu_device: int = -1,
        transcription_timeout: int = 120,
    ):
        self.model_name = model_name or DEFAULT_GIGAAM_MODEL
        self.language = language or "auto"
        self.n_threads = n_threads or _default_cpu_threads()
        self.gpu_device = gpu_device
        self.transcription_timeout = transcription_timeout

        gpu_available = is_gpu_supported()
        if use_gpu is None:
            self.use_gpu = gpu_available
        elif use_gpu and not gpu_available:
            self.use_gpu = False
        else:
            self.use_gpu = bool(use_gpu)

        self._model: Optional[object] = None
        self._session: Optional[object] = None
        self._model_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._runner = TimeoutRunner(thread_name_prefix="cld-gigaam")
        self._logger = logging.getLogger(__name__)
        self._last_error: Optional[str] = None
        self._saved_affinity: Optional[list[int]] = None

        backend = "Vulkan" if self.use_gpu else "CPU"
        self._logger.info(
            "GigaAMEngine: model=%s, lang=%s, threads=%d, backend=%s (gpu_device=%d)",
            self.model_name,
            self.language,
            self.n_threads,
            backend,
            self.gpu_device,
        )

    def is_available(self) -> bool:
        return _tcpp_available

    def get_last_error(self) -> Optional[str]:
        return self._last_error

    def _set_cpu_affinity_exclude_core0(self) -> None:
        """Narrow existing CPU affinity to exclude core 0 without widening restricted masks."""
        if getattr(self, "_saved_affinity", None) is not None:
            return
        try:
            import psutil

            process = psutil.Process()
            original = process.cpu_affinity()
            min_cpu = 2 if len(original) > 4 else 1
            allowed = [c for c in original if c >= min_cpu]
            if allowed and allowed != original:
                process.cpu_affinity(allowed)
                self._saved_affinity = original
        except Exception as exc:
            if hasattr(self, "_logger"):
                self._logger.debug("Skipping CPU affinity adjustment: %s", exc)

    def _restore_cpu_affinity(self) -> None:
        if self._saved_affinity is None:
            return
        try:
            import psutil

            psutil.Process().cpu_affinity(self._saved_affinity)
        except Exception as exc:
            self._logger.debug("Failed to restore CPU affinity: %s", exc)
        finally:
            self._saved_affinity = None

    def _get_model_path(self) -> Optional[Path]:
        return ModelManager().get_model_path(self.model_name)

    def load_model(self) -> bool:
        """Load the GigaAM GGUF model onto Vulkan GPU (or CPU fallback)."""
        if not self.is_available():
            self._last_error = f"transcribe-cpp not installed: {_import_error}"
            return False

        if self._model is not None and self._session is not None:
            return True

        with self._model_lock:
            if self._model is not None and self._session is not None:
                return True

            model_path = self._get_model_path()
            if model_path is None or not model_path.exists():
                self._last_error = f"Model not installed: {self.model_name}"
                self._logger.error(self._last_error)
                return False

            try:
                model = None
                if self.use_gpu and _vulkan_raw_devices:
                    idx = self.gpu_device if 0 <= self.gpu_device < len(_vulkan_raw_devices) else 0
                    target_dev = _vulkan_raw_devices[idx]
                    try:
                        model = _tc.Model(model_path, backend="vulkan", device=target_dev)
                    except Exception as vk_exc:
                        self._logger.warning(
                            "Vulkan load failed (%s); falling back to CPU backend", vk_exc
                        )
                        self.use_gpu = False

                if model is None:
                    model = _tc.Model(model_path, backend="cpu")

                session = model.session(n_threads=self.n_threads)
                self._model = model
                self._session = session
                self._last_error = None
                dev_desc = getattr(model.device, "description", model.backend)
                self._logger.info(
                    "Loaded %s on %s (%s) with %d threads",
                    self.model_name,
                    model.backend,
                    dev_desc,
                    self.n_threads,
                )
                return True
            except Exception as exc:
                self._last_error = f"Failed to load GigaAM model: {exc}"
                self._logger.exception("Failed to load GigaAM model")
                self._session = None
                self._model = None
                return False

    def unload_model(self, wait_timeout: float = 30.0) -> bool:
        """Unload model and release Vulkan/CPU resources cleanly before sleep or exit."""
        clean = self._transcribe_lock.acquire(timeout=wait_timeout)
        try:
            if not clean:
                self._logger.warning(
                    "Transcription did not finish within %.1fs; unloading anyway.",
                    wait_timeout,
                )
            with self._model_lock:
                session, self._session = self._session, None
                model, self._model = self._model, None
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass
                if model is not None:
                    self._logger.info("Unloading GigaAM model")
                    try:
                        model.close()
                    except Exception:
                        pass
            self._runner.shutdown()
            self._restore_cpu_affinity()
        finally:
            if clean:
                self._transcribe_lock.release()
        return clean

    def _prepare_audio(self, audio: np.ndarray, sample_rate: int) -> np.ndarray:
        pcm = np.asarray(audio, dtype=np.float32).reshape(-1)
        if pcm.size == 0:
            return pcm
        if sample_rate != 16000 and sample_rate > 0:
            step = sample_rate / 16000.0
            idx = np.arange(0.0, float(pcm.size), step)
            pcm = np.interp(idx, np.arange(pcm.size, dtype=np.float64), pcm).astype(np.float32)
        if pcm.size < 320:
            pcm = np.pad(pcm, (0, 320 - pcm.size))
        return np.ascontiguousarray(pcm, dtype=np.float32)

    def _transcribe_internal(self, pcm: np.ndarray) -> str:
        session = self._session
        if session is None:
            return ""
        lang_arg = None if self.language == "auto" else self.language
        result = session.run(pcm, language=lang_arg, timestamps="none")
        return (result.text or "").strip()

    def open_stream(self, sample_rate: int = 16000) -> Optional["_Stream"]:
        """Open a live clause-commit LocalAgreement-2 stream on Vulkan GPU or CPU."""
        if self._model is None or self._session is None or sample_rate != 16000:
            return None
        if not self.use_gpu:
            self._set_cpu_affinity_exclude_core0()
        return _Stream(self)

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        """Transcribe 16 kHz mono audio with universal Silero VAD gating and wall-clock timeout."""
        with self._transcribe_lock:
            if not self.load_model():
                return ""

            if not self.use_gpu:
                self._set_cpu_affinity_exclude_core0()

            try:
                if audio is None or np.asarray(audio).size == 0:
                    return ""
                if not has_speech(audio, sample_rate):
                    return ""
                pcm = self._prepare_audio(audio, sample_rate)
                return self._runner.run(
                    lambda: self._transcribe_internal(pcm),
                    self.transcription_timeout,
                )
            except FuturesTimeoutError:
                self._logger.warning(
                    "GigaAM transcription timed out after %d seconds.",
                    self.transcription_timeout,
                )
                self._last_error = f"Transcription timed out after {self.transcription_timeout}s"
                return ""
            except Exception:
                self._logger.exception("GigaAM transcription failed")
                return ""


class _Stream:
    """Silero VAD clause-commit + Windowed LocalAgreement-2 live transcription.

    Works on both Vulkan GPU (0.25 s step) and CPU (0.50 s step):
    - Re-decodes active clause audio once >= 0.8 s is buffered, committing words
      that agree with a pass from >= 1.0 s earlier.
    - Scores incoming 32 ms frames continuously with Silero VAD v6.2; whenever
      >= 576 ms of silence follows active speech, runs one final full-context
      pass on that clause, freezes its punctuated text permanently, and resets
      the live buffer (keeping 200 ms of silence pre-roll for the next clause).
    - Falls back to token-timestamp trimming if an uninterrupted monologue
      exceeds 12 s without a breath pause.
    - On ``finish()``, decodes only the active unfinished tail clause rather
      than re-decoding earlier sentences from ``t=0``.
    """

    _MIN_SAMPLES = 12800
    _GPU_STEP_SAMPLES = 4000
    _CPU_STEP_SAMPLES = 8000
    _AGREE_SAMPLES = 16000
    _TRIM_SAMPLES = 12 * 16000
    _CLAUSE_PAUSE_FRAMES = 18  # 18 * 32 ms = 576 ms pause commits clause
    _CLAUSE_MIN_SPEECH_FRAMES = 5  # >= 160 ms of speech before pause can commit
    _CLAUSE_PREROLL_SAMPLES = 3200  # 200 ms silence lead-in retained for next clause

    def __init__(self, engine: GigaAMEngine, vad_scorer: Optional[VadFrameScorer] = None):
        self._engine = engine
        self._logger = engine._logger
        self._step_samples = (
            self._GPU_STEP_SAMPLES if getattr(engine, "use_gpu", True) else self._CPU_STEP_SAMPLES
        )
        self._lock = threading.Lock()
        self._total = 0
        self._audio = np.zeros(0, np.float32)
        self._finalized_clauses: List[str] = []
        self._frozen: List[str] = []
        self._committed: List[str] = []
        self._passes: List[tuple[int, List[str]]] = []

        self._vad = vad_scorer if vad_scorer is not None else VadFrameScorer()
        self._vad_offset = 0
        self._speech_frames = 0
        self._silence_frames = 0

        self._grew = threading.Event()
        self._closed = False
        self._worker = threading.Thread(target=self._run, name="cld-gigaam-live", daemon=True)
        self._worker.start()

    def feed(self, audio: np.ndarray) -> tuple[str, str]:
        audio = np.asarray(audio, np.float32).ravel()
        if audio.size:
            with self._lock:
                self._total += len(audio)
                self._audio = np.concatenate([self._audio, audio])
            self._grew.set()
        return self._hypothesis()

    def close(self) -> None:
        """Stop the live worker without running a final tail transcription."""
        self._closed = True
        self._grew.set()
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=2.0)
        self._vad.close()

    def finish(self) -> str:
        """Stop live passes and finalize only the remaining uncommitted clause."""
        self._closed = True
        self._grew.set()
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(self._engine.transcription_timeout)
        self._vad.close()

        with self._lock:
            finalized = list(self._finalized_clauses)
            frozen = list(self._frozen)
            tail_audio = self._audio.copy()
            had_speech = self._speech_frames > 0

        tail_text = ""
        if tail_audio.size >= 320 and (had_speech or has_speech(tail_audio, 16000)):
            tail_text = self._decode_tail_with_timeout(tail_audio)

        clause_tail = " ".join(part for part in (*frozen, tail_text) if part).strip()
        parts = [p for p in (*finalized, clause_tail) if p]
        return " ".join(parts).strip()

    def _hypothesis(self) -> tuple[str, str]:
        with self._lock:
            last = self._passes[-1][1] if self._passes else []
            committed_parts = [*self._finalized_clauses, *self._frozen, *self._committed]
            tentative_parts = last[len(self._committed) :]
            return " ".join(committed_parts).strip(), " ".join(tentative_parts).strip()

    def _run(self) -> None:
        decoded = 0
        try:
            while True:
                self._grew.wait()
                self._grew.clear()
                if self._closed:
                    return
                clause_committed = self._advance_vad()
                if self._closed:
                    return
                with self._lock:
                    audio, total = self._audio, self._total
                    had_speech = self._speech_frames > 0
                if clause_committed:
                    decoded = total
                if (
                    not had_speech
                    or len(audio) < self._MIN_SAMPLES
                    or total - decoded < self._step_samples
                ):
                    continue
                decoded = total
                if not self._pass(audio):
                    return
        except Exception:
            self._logger.exception("Live GigaAM pass failed; final text will come from finish()")

    def _advance_vad(self) -> bool:
        """Score newly arrived 32 ms frames and commit any pause-terminated clauses."""
        with self._lock:
            audio = self._audio
            vad_offset = self._vad_offset

        avail = len(audio) - vad_offset
        n_frames = avail // VAD_FRAME_SAMPLES
        if n_frames <= 0:
            return False

        scored_end = vad_offset + n_frames * VAD_FRAME_SAMPLES
        probs = self._vad.score_frames(audio[vad_offset:scored_end])
        if not probs:
            return False

        committed_any = False
        total_cut = 0

        for idx, prob in enumerate(probs):
            if self._closed:
                break
            frame_end = vad_offset + (idx + 1) * VAD_FRAME_SAMPLES - total_cut
            if prob >= DEFAULT_SPEECH_THRESHOLD:
                self._speech_frames += 1
                self._silence_frames = 0
            elif self._speech_frames >= self._CLAUSE_MIN_SPEECH_FRAMES:
                self._silence_frames += 1
                if self._silence_frames >= self._CLAUSE_PAUSE_FRAMES:
                    with self._lock:
                        clause_pcm = self._audio[:frame_end].copy()
                    clause_text = self._decode_text(clause_pcm)
                    keep = min(self._CLAUSE_PREROLL_SAMPLES, frame_end)
                    cut = frame_end - keep
                    with self._lock:
                        full_clause = " ".join(
                            part for part in (*self._frozen, clause_text) if part
                        ).strip()
                        if full_clause:
                            self._finalized_clauses.append(full_clause)
                        if cut > 0:
                            self._audio = self._audio[cut:]
                        self._frozen = []
                        self._committed = []
                        self._passes = []
                    total_cut += cut
                    self._speech_frames = 0
                    self._silence_frames = 0
                    committed_any = True

        with self._lock:
            new_offset = (vad_offset + len(probs) * VAD_FRAME_SAMPLES) - total_cut
            self._vad_offset = max(0, min(new_offset, len(self._audio)))
        return committed_any

    def _pass(self, audio: np.ndarray) -> bool:
        word_times = self._decode(audio)
        if word_times is None:
            return False
        words = [w for w, _ in word_times]
        heard = len(audio)
        with self._lock:
            ref = next(
                (w for n, w in reversed(self._passes) if n <= heard - self._AGREE_SAMPLES),
                None,
            )
            agreed = len(os.path.commonprefix([ref, words])) if ref is not None else 0
            if agreed > len(self._committed):
                self._committed += words[len(self._committed) : agreed]
            self._passes = [p for p in self._passes if p[0] > heard - 2 * self._AGREE_SAMPLES]
            self._passes.append((heard, words))
            if heard > self._TRIM_SAMPLES:
                self._trim(word_times, heard, words)
        return True

    def _trim(self, word_times: list[tuple[str, int]], heard: int, words: List[str]) -> None:
        # Trim all committed words except the last one so a small boundary overlap remains.
        n_commit = len(self._committed)
        if n_commit < 2 or len(word_times) < n_commit:
            return
        done = n_commit - 1
        end_ms = word_times[done - 1][1]
        cut = int(end_ms * 16)
        if 0 < cut < len(self._audio) - 8000:
            self._audio = self._audio[cut:]
            self._vad_offset = max(0, self._vad_offset - cut)
            self._frozen += self._committed[:done]
            self._committed = self._committed[done:]
            self._passes = [(heard - cut, words[done:])]

    def _decode(self, audio: np.ndarray) -> Optional[list[tuple[str, int]]]:
        engine = self._engine
        with engine._transcribe_lock:
            session = engine._session
            if session is None:
                return None
            pcm = np.ascontiguousarray(audio, dtype=np.float32)
            lang_arg = None if engine.language == "auto" else engine.language
            want_ts = "token" if len(pcm) > self._TRIM_SAMPLES else "none"
            res = session.run(pcm, language=lang_arg, timestamps=want_ts)
        return _words_with_end_ms(res)

    def _decode_text(self, audio: np.ndarray) -> str:
        if audio.size < 320:
            return ""
        engine = self._engine
        with engine._transcribe_lock:
            session = engine._session
            if session is None:
                return ""
            pcm = np.ascontiguousarray(audio, dtype=np.float32)
            lang_arg = None if engine.language == "auto" else engine.language
            res = session.run(pcm, language=lang_arg, timestamps="none")
        return (res.text or "").strip()

    def _decode_tail_with_timeout(self, audio: np.ndarray) -> str:
        engine = self._engine
        prepare = getattr(engine, "_prepare_audio", None)
        pcm = prepare(audio, 16000) if callable(prepare) else np.ascontiguousarray(audio, dtype=np.float32)
        runner = getattr(engine, "_runner", None)
        if runner is None:
            return self._decode_text(pcm)
        try:
            with engine._transcribe_lock:
                return runner.run(
                    lambda: engine._transcribe_internal(pcm),
                    engine.transcription_timeout,
                )
        except FuturesTimeoutError:
            self._logger.warning(
                "GigaAM tail transcription timed out after %d seconds.",
                engine.transcription_timeout,
            )
            return ""
        except Exception:
            self._logger.exception("GigaAM tail transcription failed")
            return ""
