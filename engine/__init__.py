"""Engine package for Assistant (Win32 bridge, audio, lazy STT, router, UIA inspector, reminders)."""

from .audio_engine import AudioConfig, AudioEngine
from .audio_feedback import AudioFeedback
from .automation_actions import DocumentManager, ReminderManager
from .intent_router import IntentRouter, ProcessShutdownMonitor, normalize_text
from .logger import get_assistant_logger
from .screen_inspector import ScreenInspector
from .sys_bridge import RamInfo, SysBridge
from .transcriber import Transcriber

__all__ = [
    "AudioConfig",
    "AudioEngine",
    "AudioFeedback",
    "DocumentManager",
    "IntentRouter",
    "ProcessShutdownMonitor",
    "RamInfo",
    "ReminderManager",
    "ScreenInspector",
    "SysBridge",
    "Transcriber",
    "get_assistant_logger",
    "normalize_text",
]
