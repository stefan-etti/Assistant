"""Lazy bilingual (EN + RO) Speech-to-Text engine backed by faster-whisper ('base', CPU, int8)."""

from __future__ import annotations

import gc
import os
from typing import Callable

import numpy as np

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

DEFAULT_INITIAL_PROMPT = (
    "Open Spotify, close second tab, open PowerShell and paste from clipboard, "
    "YouTube Studio, close the laptop, deschide Google, închide al doilea tab, "
    "salvează, șterge, reminder."
)


class Transcriber:
    """Incarca lazy modelul faster-whisper pe CPU (0 MB VRAM) cu recunoastere bilingva EN/RO."""

    def __init__(
        self,
        model_name: str = "base",
        language: str | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int = 2,
        beam_size: int = 2,
        temperature: float = 0.0,
        vad_filter: bool = False,
        initial_prompt: str = DEFAULT_INITIAL_PROMPT,
        unload_after_use: bool = True,
        on_unload: Callable[[], None] | None = None,
    ) -> None:
        self.model_name = model_name
        self.language = language  # None = auto-detect bilingv EN/RO ghidat de initial_prompt
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads
        self.beam_size = beam_size
        self.temperature = temperature
        self.vad_filter = vad_filter
        self.initial_prompt = initial_prompt
        self.unload_after_use = unload_after_use
        self.on_unload = on_unload
        self._model = None  # Lazy: nu se incarca la startup -> 0 MB VRAM, <100 MB RAM in repaus

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def _ensure_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(
                self.model_name,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=self.cpu_threads,
            )
        return self._model

    def unload(self) -> None:
        """Elibereaza modelul din RAM pentru a mentine consumul sub 100 MB in repaus."""
        if self._model is not None:
            self._model = None
            gc.collect()
            if self.on_unload is not None:
                self.on_unload()

    def transcribe(self, audio: np.ndarray | bytes) -> str:
        """Transcrie un vector audio 16 kHz folosind beam_size=2, temperature=0.0, vad_filter=False."""
        if isinstance(audio, (bytes, bytearray)):
            if len(audio) == 0:
                return ""
            audio_f32 = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        else:
            arr = np.asarray(audio)
            if arr.size == 0:
                return ""
            if arr.dtype == np.int16:
                audio_f32 = arr.astype(np.float32) / 32768.0
            else:
                audio_f32 = arr.astype(np.float32, copy=False)

        model = self._ensure_model()
        try:
            segments, _info = model.transcribe(
                audio_f32,
                language=self.language,
                beam_size=self.beam_size,
                temperature=self.temperature,
                vad_filter=self.vad_filter,
                initial_prompt=self.initial_prompt,
                condition_on_previous_text=False,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text.strip())
            return text.strip()
        finally:
            if self.unload_after_use:
                self.unload()

    def transcribe_bytes(self, pcm_bytes: bytes) -> str:
        return self.transcribe(pcm_bytes)
