"""Test real (fara dry-run) al lansarii aplicatiilor, rulat sub pythonw.exe ca in System Tray."""

from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from engine.intent_router import IntentRouter  # noqa: E402
from engine.logger import get_assistant_logger  # noqa: E402
from engine.sys_bridge import SysBridge  # noqa: E402


def main() -> int:
    log = get_assistant_logger()
    log.info("REAL_LAUNCH_TEST_START | executable=%s", sys.executable)
    router = IntentRouter(SysBridge(), dry_run_dangerous=False)

    failures = 0
    for phrase in ("Open Spotify.", "Deschide Google"):
        res = router.route_and_execute(phrase)
        ok = bool(res.get("matched") and res.get("ok"))
        log.info(
            "REAL_LAUNCH_RESULT | phrase=%r | ok=%s | app=%s | target=%s | method=%s | msg=%s",
            phrase,
            ok,
            res.get("app"),
            res.get("target"),
            res.get("launch_method"),
            res.get("message"),
        )
        if not ok:
            failures += 1

    router.shutdown()
    log.info("REAL_LAUNCH_TEST_END | failures=%d", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
