"""Centralized file logger writing to logs/assistant.log (safe under pythonw.exe)."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOGGER_INITIALIZED = False


def get_assistant_logger() -> logging.Logger:
    global _LOGGER_INITIALIZED
    logger = logging.getLogger("assistant")
    if _LOGGER_INITIALIZED:
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False

    project_root = Path(__file__).resolve().parent.parent
    log_dir = project_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "assistant.log"

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=1_048_576,
        backupCount=2,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    _LOGGER_INITIALIZED = True
    return logger
