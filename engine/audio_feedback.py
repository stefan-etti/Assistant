"""Minimalist synthesized audio feedback using numpy + sounddevice (zero .wav files)."""

from __future__ import annotations

import numpy as np


def _sine_tone(
    freq_hz: float,
    duration_ms: float,
    sample_rate: int = 24000,
    volume: float = 0.22,
) -> np.ndarray:
    """Genereaza un ton sinusoidal float32 cu fade-in/fade-out cosinusoidal fara pocnituri."""
    num_samples = max(1, int(sample_rate * (duration_ms / 1000.0)))
    t = np.linspace(0.0, duration_ms / 1000.0, num_samples, endpoint=False, dtype=np.float32)
    wave = np.sin(2.0 * np.pi * np.float32(freq_hz) * t) * np.float32(volume)

    fade_samples = min(int(sample_rate * 0.008), num_samples // 2)
    if fade_samples > 1:
        ramp = (0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_samples, dtype=np.float32)))).astype(
            np.float32
        )
        wave[:fade_samples] *= ramp
        wave[-fade_samples:] *= ramp[::-1]

    return wave


def synthesize_wake_beep(sample_rate: int = 24000) -> np.ndarray:
    """Beep scurt si clar la detectia wake-word-ului 'Hey Jarvis'."""
    return _sine_tone(880.0, 85.0, sample_rate=sample_rate, volume=0.20)


def synthesize_success_beep(sample_rate: int = 24000) -> np.ndarray:
    """Dublu beep ascendent la executarea cu succes a comenzii."""
    first = _sine_tone(660.0, 70.0, sample_rate=sample_rate, volume=0.22)
    gap = np.zeros(int(sample_rate * 0.028), dtype=np.float32)
    second = _sine_tone(990.0, 95.0, sample_rate=sample_rate, volume=0.22)
    return np.concatenate((first, gap, second))


def synthesize_error_beep(sample_rate: int = 24000) -> np.ndarray:
    """Ton jos la comanda nerecunoscuta sau respinsa."""
    first = _sine_tone(240.0, 90.0, sample_rate=sample_rate, volume=0.24)
    gap = np.zeros(int(sample_rate * 0.020), dtype=np.float32)
    second = _sine_tone(185.0, 120.0, sample_rate=sample_rate, volume=0.24)
    return np.concatenate((first, gap, second))


class AudioFeedback:
    """Reda feedback sonor minimalist prin sounddevice fara fisiere externe."""

    def __init__(self, enabled: bool = True, sample_rate: int = 24000) -> None:
        self.enabled = enabled
        self.sample_rate = sample_rate
        self._wake_wave = synthesize_wake_beep(sample_rate)
        self._success_wave = synthesize_success_beep(sample_rate)
        self._error_wave = synthesize_error_beep(sample_rate)

    def _play(self, samples: np.ndarray, blocking: bool = False) -> bool:
        if not self.enabled:
            return False
        try:
            import sounddevice as sd

            sd.play(samples, samplerate=self.sample_rate, blocking=blocking)
            return True
        except Exception:
            return False

    def play_wake(self, blocking: bool = False) -> bool:
        return self._play(self._wake_wave, blocking=blocking)

    def play_success(self, blocking: bool = False) -> bool:
        return self._play(self._success_wave, blocking=blocking)

    def play_error(self, blocking: bool = False) -> bool:
        return self._play(self._error_wave, blocking=blocking)
