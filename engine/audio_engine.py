"""Low-RAM audio capture & wake-word engine using sounddevice + openwakeword (hey_jarvis)."""

from __future__ import annotations

import queue
import sys
import time
import types
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np


@dataclass
class AudioConfig:
    sample_rate: int = 16000
    channels: int = 1
    frame_samples: int = 1280  # 80 ms @ 16 kHz (nativ openwakeword)
    wakeword_model: str = "hey_jarvis"
    wakeword_threshold: float = 0.5
    inference_framework: str = "onnx"
    silence_rms_threshold: float = 350.0
    silence_duration_sec: float = 1.2
    speech_start_timeout_sec: float = 4.0
    max_record_sec: float = 8.0
    min_speech_frames: int = 4


def _import_openwakeword_lightweight():
    """Importa openwakeword fara a incarca inutil scikit-learn/scipy din custom_verifier_model."""
    verifier_mod_name = "openwakeword.custom_verifier_model"
    if verifier_mod_name not in sys.modules:
        stub = types.ModuleType(verifier_mod_name)
        stub.train_custom_verifier = None  # type: ignore[attr-defined]
        sys.modules[verifier_mod_name] = stub
    import openwakeword
    import openwakeword.utils

    return openwakeword


class AudioEngine:
    """Capteaza fluxul audio 16 kHz mono, detecteaza 'hey_jarvis' pe CPU si inregistreaza comanda."""

    def __init__(self, config: AudioConfig | None = None) -> None:
        self.config = config or AudioConfig()
        self.is_listening = False
        self._audio_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=80)
        self._stream = None
        self._oww_model = None

    def load_wakeword_model(self) -> None:
        """Incarca modelul ONNX hey_jarvis pe CPU (0 MB VRAM)."""
        if self._oww_model is not None:
            return

        oww = _import_openwakeword_lightweight()
        models_dir = Path(oww.__file__).resolve().parent / "resources" / "models"
        expected_onnx = models_dir / f"{self.config.wakeword_model}_v0.1.onnx"
        if not expected_onnx.exists():
            oww.utils.download_models([self.config.wakeword_model])

        self._oww_model = oww.Model(
            wakeword_models=[self.config.wakeword_model],
            inference_framework=self.config.inference_framework,
        )

    def process_frame(self, frame_int16: np.ndarray) -> float:
        """Ruleaza inferenta wake-word pe un cadru PCM int16 (1280 esantioane) si intoarce scorul."""
        if self._oww_model is None:
            self.load_wakeword_model()

        pcm = np.asarray(frame_int16, dtype=np.int16).reshape(-1)
        scores = self._oww_model.predict(pcm)
        if not scores:
            return 0.0
        if self.config.wakeword_model in scores:
            return float(scores[self.config.wakeword_model])
        return float(max(scores.values()))

    def reset_wakeword(self) -> None:
        if self._oww_model is not None:
            self._oww_model.reset()

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        del frames, time_info, status
        if not self.is_listening:
            return
        frame_copy = np.array(indata[:, 0], dtype=np.int16, copy=True)
        try:
            self._audio_queue.put_nowait(frame_copy)
        except queue.Full:
            try:
                self._audio_queue.get_nowait()
                self._audio_queue.put_nowait(frame_copy)
            except queue.Empty:
                pass

    def start(self) -> None:
        """Deschide fluxul microfonului prin sounddevice."""
        if self.is_listening:
            return
        self.load_wakeword_model()
        import sounddevice as sd

        while not self._audio_queue.empty():
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break

        self.is_listening = True
        self._stream = sd.InputStream(
            samplerate=self.config.sample_rate,
            channels=self.config.channels,
            dtype="int16",
            blocksize=self.config.frame_samples,
            callback=self._audio_callback,
        )
        self._stream.start()

    def stop(self) -> None:
        """Opreste fluxul audio."""
        self.is_listening = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

    @staticmethod
    def _frame_rms(frame_int16: np.ndarray) -> float:
        f32 = frame_int16.astype(np.float32)
        return float(np.sqrt(np.mean(f32 * f32)))

    def wait_for_command(
        self,
        on_wakeword: Callable[[float], None] | None = None,
    ) -> np.ndarray | None:
        """Asculta continuu pentru 'hey_jarvis', apoi inregistreaza rostirea pana la liniste.

        Returneaza un vector numpy float32 normalizat [-1.0, 1.0] la 16 kHz, sau None daca s-a oprit.
        """
        if not self.is_listening:
            self.start()

        # Pastram un mic preroll ca inceputul comenzii de dupa wake-word sa nu fie taiat
        preroll: deque[np.ndarray] = deque(maxlen=3)

        while self.is_listening:
            try:
                frame = self._audio_queue.get(timeout=0.25)
            except queue.Empty:
                continue

            score = self.process_frame(frame)
            preroll.append(frame)

            if score >= self.config.wakeword_threshold:
                self.reset_wakeword()
                if on_wakeword is not None:
                    on_wakeword(score)
                return self._record_utterance(list(preroll))

        return None

    def _record_utterance(self, initial_frames: list[np.ndarray]) -> np.ndarray | None:
        frame_sec = self.config.frame_samples / self.config.sample_rate
        max_frames = max(1, int(self.config.max_record_sec / frame_sec))
        silence_limit_frames = max(1, int(self.config.silence_duration_sec / frame_sec))
        start_timeout_frames = max(1, int(self.config.speech_start_timeout_sec / frame_sec))

        captured: list[np.ndarray] = list(initial_frames)
        speech_started = False
        speech_frames = 0
        silent_frames = 0
        waited_frames = 0

        while self.is_listening and len(captured) < max_frames:
            try:
                frame = self._audio_queue.get(timeout=0.25)
            except queue.Empty:
                if not self.is_listening:
                    break
                continue

            captured.append(frame)
            rms = self._frame_rms(frame)

            if rms >= self.config.silence_rms_threshold:
                speech_started = True
                speech_frames += 1
                silent_frames = 0
            else:
                if speech_started:
                    silent_frames += 1
                    if silent_frames >= silence_limit_frames and speech_frames >= self.config.min_speech_frames:
                        break
                else:
                    waited_frames += 1
                    if waited_frames >= start_timeout_frames:
                        return None

        if not speech_started or speech_frames < self.config.min_speech_frames:
            return None

        pcm_all = np.concatenate(captured).astype(np.float32) / 32768.0
        return np.clip(pcm_all, -1.0, 1.0)
