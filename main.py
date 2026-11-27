"""Main entry point: Single-Instance Lock + Bilingual STT + Foreground Popup & Catalog Router."""

from __future__ import annotations

import argparse
import ctypes
import gc
import os
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

# Protectie pentru rularea silentioasa cu pythonw.exe (unde stdout/stderr pot fi None)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import numpy as np

from engine.audio_engine import AudioConfig, AudioEngine
from engine.audio_feedback import AudioFeedback
from engine.intent_router import IntentRouter, normalize_text
from engine.logger import get_assistant_logger
from engine.screen_inspector import ScreenInspector
from engine.sys_bridge import ERROR_ALREADY_EXISTS, SysBridge
from engine.transcriber import DEFAULT_INITIAL_PROMPT, Transcriber

SINGLE_INSTANCE_MUTEX_NAME = "Global\\JarvisAssistantSingleInstance"
_SINGLE_INSTANCE_HANDLE: int | None = None
_MUTEX_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_MUTEX_KERNEL32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_MUTEX_KERNEL32.CreateMutexW.restype = wintypes.HANDLE
_MUTEX_KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
_MUTEX_KERNEL32.CloseHandle.restype = wintypes.BOOL


def acquire_single_instance_mutex(
    mutex_name: str = SINGLE_INSTANCE_MUTEX_NAME,
) -> tuple[bool, int, int]:
    """Creeaza mutex-ul numit Win32 si detecteaza instantele duplicate (GetLastError() == 183)."""
    ctypes.set_last_error(0)
    ctypes.windll.kernel32.SetLastError(0)
    handle = _MUTEX_KERNEL32.CreateMutexW(None, False, mutex_name)
    last_err = int(ctypes.get_last_error())
    if not handle:
        return False, 0, last_err
    if last_err == ERROR_ALREADY_EXISTS:
        _MUTEX_KERNEL32.CloseHandle(handle)
        return False, 0, last_err
    return True, int(handle), last_err


def release_mutex_handle(handle: int) -> None:
    if handle:
        _MUTEX_KERNEL32.CloseHandle(wintypes.HANDLE(handle))


def _build_tray_icon_image(listening: bool):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_color = (22, 163, 74, 255) if listening else (217, 119, 6, 255)
    ring_color = (187, 247, 208, 255) if listening else (254, 243, 199, 255)

    draw.ellipse((4, 4, 60, 60), fill=bg_color, outline=ring_color, width=3)
    draw.rounded_rectangle((25, 16, 39, 36), radius=7, fill=(255, 255, 255, 255))
    draw.arc((20, 22, 44, 44), start=0, end=180, fill=(255, 255, 255, 255), width=3)
    draw.line((32, 44, 32, 50), fill=(255, 255, 255, 255), width=3)
    draw.line((24, 50, 40, 50), fill=(255, 255, 255, 255), width=3)
    return img


class AssistantApp:
    """Coordoneaza captura 'hey_jarvis', STT bilingv lazy, IntentRouter si System Tray."""

    def __init__(self, enable_audio_feedback: bool = True) -> None:
        self.log = get_assistant_logger()
        self.bridge = SysBridge()
        self.feedback = AudioFeedback(enabled=enable_audio_feedback)
        self.router = IntentRouter(
            self.bridge,
            on_auto_shutdown=self._on_auto_shutdown_triggered,
            on_reminder_due=self._on_reminder_due,
        )
        self.audio = AudioEngine(
            AudioConfig(wakeword_model="hey_jarvis", inference_framework="onnx")
        )
        self.transcriber = Transcriber(
            model_name="base",
            language=None,
            device="cpu",
            compute_type="int8",
            beam_size=2,
            temperature=0.0,
            vad_filter=False,
            initial_prompt=DEFAULT_INITIAL_PROMPT,
            unload_after_use=True,
            on_unload=self.bridge.trim_working_set,
        )

        self._running = False
        self._paused = False
        self._state_lock = threading.Lock()
        self._tray_icon = None
        self.last_command_summary = "Nicio comanda executata inca."
        self.log.info(
            "APP_INIT | pid=%s | backend=%s | installed_apps=%d | executable=%s",
            os.getpid(),
            self.bridge.backend_name,
            len(self.router.installed_apps),
            sys.executable,
        )

    def _notify(self, message: str, title: str = "Assistant") -> None:
        print(f"[{title}] {message}")
        icon = self._tray_icon
        if icon is not None:
            try:
                icon.notify(message[:240], title[:60])
            except Exception as exc:
                self.log.warning("TRAY_NOTIFY_FAILED | error=%s", exc)

    def _on_auto_shutdown_triggered(self, proc_name: str, delay_sec: int) -> None:
        self.feedback.play_success()
        self._notify(
            f"Procesul '{proc_name}' s-a incheiat! Shutdown programat in {delay_sec}s "
            f"(spune 'Anuleaza oprirea' pentru a opri).",
            title="Assistant Auto-Shutdown",
        )

    def _on_reminder_due(self, reminder_text: str) -> None:
        self.feedback.play_success()
        self._notify(reminder_text, title="Reminder Jarvis")

    def get_status_summary(self) -> str:
        ram = self.bridge.get_ram_stats()
        proc_ram = self.bridge.get_process_ram_mb()
        state_lbl = "PAUZA" if self._paused else "ASCULTA ('Hey Jarvis')"
        watch_lbl = (
            f"Urmareste {self.router.monitor.watched_process}"
            if self.router.monitor.is_watching
            else "Nicio monitorizare activa"
        )
        rem_info = self.router.reminders.list_reminders()
        return (
            f"Stare: {state_lbl}\n"
            f"RAM Assistant: {proc_ram:.1f} MB | Sistem: {ram.used_mb}/{ram.total_mb} MB ({ram.memory_load_percent}%)\n"
            f"Aplicatii indexate: {len(self.router.installed_apps)} | Remindere: {rem_info['count']}\n"
            f"Auto-Shutdown: {watch_lbl}\n"
            f"Ultima actiune: {self.last_command_summary}"
        )

    def route_and_execute(self, text: str) -> dict:
        result = self.router.route_and_execute(text)
        self.last_command_summary = result["message"]
        if result.get("matched") and result.get("ok", True):
            self.feedback.play_success()
        else:
            self.feedback.play_error()
        return result

    def execute_text_command(self, text: str) -> dict:
        return self.route_and_execute(text)

    def toggle_pause(self) -> bool:
        with self._state_lock:
            self._paused = not self._paused
            paused = self._paused

        if paused:
            self.audio.stop()
            self.log.info("AUDIO_PAUSED")
            if self._tray_icon is not None:
                self._tray_icon.icon = _build_tray_icon_image(listening=False)
                self._tray_icon.title = "Assistant (Pauza)"
            self._notify("Ascultarea microfonului a fost pusa pe pauza.")
        else:
            try:
                self.audio.start()
                gc.collect()
                self.bridge.trim_working_set()
                self.feedback.play_wake()
                self.log.info("AUDIO_RESUMED")
            except Exception as exc:
                self.log.exception("AUDIO_RESUME_ERROR | error=%s", exc)
                self._notify(f"Eroare la repornirea microfonului: {exc}", title="Assistant Eroare")
            if self._tray_icon is not None:
                self._tray_icon.icon = _build_tray_icon_image(listening=True)
                self._tray_icon.title = "Assistant (Asculta 'Hey Jarvis')"
            self._notify("Ascultarea 'Hey Jarvis' a fost reluata.")
        return paused

    def stop(self) -> None:
        self._running = False
        self.log.info("APP_STOPPING")
        self.audio.stop()
        self.router.shutdown()
        self.transcriber.unload()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass

    def _voice_worker_loop(self) -> None:
        try:
            self.audio.start()
            gc.collect()
            self.bridge.trim_working_set()
            ram_mb = self.bridge.get_process_ram_mb()
            self.log.info("VOICE_LOOP_READY | idle_ram_mb=%.2f", ram_mb)
            print(f"[Repaus] Ascult 'Hey Jarvis'... (RAM proces: {ram_mb:.1f} MB | VRAM: 0 MB)")
        except Exception as exc:
            self.log.exception("MIC_START_ERROR | error=%s", exc)
            self._notify(f"Microfon indisponibil la pornire: {exc}", title="Assistant Eroare")

        while self._running:
            try:
                if self._paused:
                    time.sleep(0.25)
                    continue

                if not self.audio.is_listening:
                    try:
                        self.audio.start()
                    except Exception as exc:
                        self.log.warning("MIC_RECONNECT_WAIT | error=%s", exc)
                        time.sleep(1.5)
                        continue

                def _on_wake(score: float) -> None:
                    self.log.info("WAKEWORD_DETECTED | score=%.3f", score)
                    print(f"\n[WakeWord] 'Hey Jarvis' detectat (scor={score:.2f})!")
                    self.feedback.play_wake()

                utterance = self.audio.wait_for_command(on_wakeword=_on_wake)
                if not self._running or self._paused:
                    continue

                if utterance is None:
                    self.log.info("UTTERANCE_EMPTY_AFTER_WAKEWORD")
                    print("[Audio] Nu s-a detectat comanda dupa wake-word. Revin in repaus.")
                    self.feedback.play_error()
                    continue

                print("[STT] Transcriu bilingv EN/RO cu faster-whisper (base, CPU, int8, beam=2)...")
                transcript = self.transcriber.transcribe(utterance)
                if not transcript:
                    self.log.info("STT_EMPTY_TRANSCRIPT")
                    print("[STT] Text gol la transcriere.")
                    self.feedback.play_error()
                    continue

                print(f"[STT] Recunoscut: {transcript!r}")
                res = self.route_and_execute(transcript)
                status_prefix = "Succes" if (res.get("matched") and res.get("ok", True)) else "Eroare"
                self._notify(res["message"], title=f"{status_prefix}: {transcript}")
            except Exception as exc:
                self.log.exception("VOICE_LOOP_EXCEPTION | error=%s", exc)
                self.feedback.play_error()
                self._notify(f"Exceptie neasteptata: {exc}", title="Assistant Eroare")
                time.sleep(0.5)

    def run_console(self) -> None:
        self._running = True
        print("=== Assistant (Console Mode | Ctrl+C pentru iesire) ===")
        try:
            self._voice_worker_loop()
        except KeyboardInterrupt:
            print("\n[Sistem] Oprire Assistant...")
        finally:
            self.stop()

    def run_tray(self) -> None:
        import pystray

        self._running = True
        voice_thread = threading.Thread(
            target=self._voice_worker_loop,
            name="AssistantVoiceLoop",
            daemon=True,
        )
        voice_thread.start()

        def on_status(icon, item) -> None:
            del icon, item
            self._notify(self.get_status_summary(), title="Assistant Status")

        def on_toggle_pause(icon, item) -> None:
            del item
            self.toggle_pause()
            icon.update_menu()

        def on_test_command(icon, item) -> None:
            del icon, item
            threading.Thread(target=self._prompt_and_test_command, daemon=True).start()

        def on_exit(icon, item) -> None:
            del icon, item
            self.stop()

        menu = pystray.Menu(
            pystray.MenuItem("Status", on_status, default=True),
            pystray.MenuItem(
                lambda item: "Resume ascultare" if self._paused else "Pause ascultare",
                on_toggle_pause,
            ),
            pystray.MenuItem("Test comanda", on_test_command),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", on_exit),
        )

        self._tray_icon = pystray.Icon(
            "Assistant",
            _build_tray_icon_image(listening=True),
            "Assistant (Asculta 'Hey Jarvis')",
            menu,
        )
        self._tray_icon.run()

    def _prompt_and_test_command(self) -> None:
        cmd_text: str | None = "open powershell and paste from clipboard"
        try:
            import tkinter as tk
            from tkinter import simpledialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            cmd_text = simpledialog.askstring(
                "Assistant - Test Comanda",
                "Introdu o comanda RO/EN pentru executie reala:",
                initialvalue="open powershell and paste from clipboard",
                parent=root,
            )
            root.destroy()
        except Exception as exc:
            self.log.warning("TK_PROMPT_FALLBACK | error=%s", exc)
            cmd_text = "status ram"

        if cmd_text and cmd_text.strip():
            res = self.route_and_execute(cmd_text.strip())
            status_prefix = "Succes" if (res.get("matched") and res.get("ok", True)) else "Eroare"
            self._notify(res["message"], title=f"{status_prefix}: {cmd_text.strip()}")
            gc.collect()
            self.bridge.trim_working_set()


def run_diagnostics() -> None:
    print("=== Assistant - Full System, Foreground, Tabs, Phonetics & Installed Apps Test ===")
    bridge = SysBridge()
    print(f"[OK] Backend Win32 activ: {bridge.backend_name}")

    # 1. Single-Instance Mutex
    test_mutex_name = f"Global\\JarvisAssistantTestMutex_{os.getpid()}"
    ok_first, h_first, _ = acquire_single_instance_mutex(test_mutex_name)
    assert ok_first is True and h_first != 0
    try:
        ok_dup, _, err_dup = acquire_single_instance_mutex(test_mutex_name)
        assert ok_dup is False and err_dup == ERROR_ALREADY_EXISTS
        print(f"[OK] Single-Instance Mutex -> duplicat blocat cu GetLastError()={err_dup}")
    finally:
        release_mutex_handle(h_first)

    # 2. Verificare SendInput + MapVirtualKeyW + force_foreground_window
    key_inp = bridge._win32._build_key_input(0x09, key_up=False)  # VK_TAB
    assert key_inp.u.ki.wScan > 0, "MapVirtualKeyW(VK_TAB, 0) trebuie sa populeze wScan!"
    arrow_inp = bridge._win32._build_key_input(0x26, key_up=False)  # VK_UP
    assert bool(arrow_inp.u.ki.dwFlags & 0x0001), "Tastele sageti trebuie sa aiba KEYEVENTF_EXTENDEDKEY!"
    print(f"[OK] SendInput complet -> wScan(TAB)={key_inp.u.ki.wScan}, ExtendedFlag(UP)=activ")

    fired_reminders: list[str] = []
    router = IntentRouter(
        bridge,
        dry_run_dangerous=True,
        watcher_poll_interval=0.1,
        on_reminder_due=lambda msg: fired_reminders.append(msg),
    )
    assert len(router.installed_apps) > 0, "config/installed_apps.json trebuie sa fie incarcat si populat!"
    print(f"[OK] Catalog aplicatii laptop incarcat -> {len(router.installed_apps)} aplicatii din installed_apps.json")

    # 3. Verificare Corectii Fonetice EN/RO
    assert router.normalize_and_fix("Opăn spotifai!") == "open spotify"
    assert router.normalize_and_fix("Deschide pauar sel și paste from clip bord.") == (
        "deschide powershell si paste from clipboard"
    )
    assert router.normalize_and_fix("Clouz secand tabs in crom.") == "close second tab in chrome"
    r_phonetic = router.route_and_execute("Opăn spotifai.")
    assert r_phonetic["ok"] and r_phonetic["action"] == "open_app" and r_phonetic["app_id"] == "spotify"
    print(f"[OK] Phonetic fixes ('Opăn spotifai.' -> Spotify, 'pauar sel' -> PowerShell) -> validate")

    # 4. Verificare Tab-uri Numerotate & Quick Browser Commands (cu focus_browser)
    r_tab_ro = router.route_and_execute("inchide al doilea tab de pe google")
    assert (
        r_tab_ro["ok"]
        and r_tab_ro["action"] == "numbered_tab"
        and r_tab_ro["tab_action"] == "close"
        and r_tab_ro["tab_index"] == 2
        and r_tab_ro["browser"] == "chrome"
        and r_tab_ro["keys_sent"] == ["CTRL+2", "CTRL+W"]
    ), r_tab_ro
    r_tab_en = router.route_and_execute("close second tab in chrome")
    assert r_tab_en["ok"] and r_tab_en["keys_sent"] == ["CTRL+2", "CTRL+W"]
    r_next_tab = router.route_and_execute("tabul urmator")
    assert r_next_tab["ok"] and r_next_tab["action"] == "browser_tab_cmd" and r_next_tab["keys"] == ["CTRL", "TAB"]
    print(f"[OK] Tab-uri browser ('inchide al doilea tab de pe google', 'close second tab in chrome', 'tabul urmator') -> validate")

    # 5. Verificare Workflows & Comenzi cerute: 'open powershell and paste from clipboard', 'run powershell', 'close the laptop', YouTube Studio
    r_ps_wf = router.route_and_execute("open powershell and paste from clipboard")
    assert r_ps_wf["ok"] and r_ps_wf["action"] == "workflow" and r_ps_wf["workflow_id"] == "powershell_paste_run", r_ps_wf
    print(f"[OK] 'open powershell and paste from clipboard' -> {r_ps_wf['message']}")

    r_run_ps = router.route_and_execute("run powershell")
    assert r_run_ps["ok"] and r_run_ps["action"] == "open_app" and r_run_ps["app_id"] == "powershell", r_run_ps
    print(f"[OK] 'run powershell' -> {r_run_ps['message']}")

    r_yt_studio = router.route_and_execute("deschide YouTube Studio")
    assert r_yt_studio["ok"] and r_yt_studio["target"] == "https://studio.youtube.com", r_yt_studio
    print(f"[OK] 'deschide YouTube Studio' -> {r_yt_studio['message']}")

    r_close_laptop = router.route_and_execute("close the laptop")
    assert r_close_laptop["ok"] and r_close_laptop["action"] == "power_shutdown" and r_close_laptop["delay_seconds"] == 5
    print(f"[OK] 'close the laptop' (dry-run) -> {r_close_laptop['message']}")

    # 6. Verificare Salvare/Stergere Documente (Recycle Bin) si Remindere
    r_save = router.route_and_execute("salveaza documentul")
    assert r_save["ok"] and r_save["keys"] == ["CTRL", "S"]
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_p = Path(tmp_dir)
        victim = tmp_p / "fisier_test_recycle.txt"
        victim.write_text("recycle test", encoding="utf-8")
        del_res = router.documents.delete_to_recycle_bin("fisier_test_recycle.txt", override_dirs=[tmp_p], dry_run=False)
        assert del_res["ok"] and not victim.exists()

    r_rem = router.route_and_execute("pune un reminder peste 1 secunda sa verific uploadul")
    assert r_rem["ok"] and r_rem["action"] == "set_reminder"
    time.sleep(1.2)
    assert len(fired_reminders) == 1
    print("[OK] Documente (Ctrl+S, Recycle Bin) & Remindere -> validate")

    # 7. Verificare Transcriber bilingv (vad_filter=False, beam_size=2, temperature=0.0, initial_prompt) + RAM < 100 MB
    import pystray  # noqa: F401
    import uiautomation  # noqa: F401

    _ = _build_tray_icon_image(listening=True)
    audio = AudioEngine(AudioConfig(wakeword_model="hey_jarvis", inference_framework="onnx"))
    transcriber = Transcriber(
        model_name="base",
        language=None,
        device="cpu",
        compute_type="int8",
        beam_size=2,
        temperature=0.0,
        vad_filter=False,
        initial_prompt=DEFAULT_INITIAL_PROMPT,
        unload_after_use=True,
        on_unload=bridge.trim_working_set,
    )
    assert (
        transcriber.vad_filter is False
        and transcriber.beam_size == 2
        and transcriber.temperature == 0.0
        and "Open Spotify" in transcriber.initial_prompt
    )

    audio.load_wakeword_model()
    gc.collect()
    bridge.trim_working_set()

    silent_frame = np.zeros(1280, dtype=np.int16)
    for _ in range(25):
        audio.process_frame(silent_frame)

    idle_ram_mb = bridge.get_process_ram_mb()
    print(f"[OK] Amprenta memorie in repaus -> {idle_ram_mb:.2f} MB RAM (<100 MB) | 0 MB VRAM")
    assert idle_ram_mb < 100.0, f"RAM depasit: {idle_ram_mb:.2f} MB"

    _ = transcriber.transcribe(np.zeros(16000, dtype=np.float32))
    post_stt_ram_mb = bridge.get_process_ram_mb()
    print(f"[OK] Lazy STT bilingv (beam=2, vad=False) descarcat -> RAM revenit in repaus: {post_stt_ram_mb:.2f} MB")
    assert post_stt_ram_mb < 100.0

    router.shutdown()
    print("=== Toate scenariile au fost validate cu succes! ===")


def main() -> None:
    global _SINGLE_INSTANCE_HANDLE

    parser = argparse.ArgumentParser(description="Assistant Voice Controller & System Tray App")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Ruleaza suita de verificare automata",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="Ruleaza in consola fara iconita System Tray",
    )
    args = parser.parse_args()

    if args.test:
        run_diagnostics()
        return

    log = get_assistant_logger()
    acquired, mutex_handle, last_err = acquire_single_instance_mutex(SINGLE_INSTANCE_MUTEX_NAME)
    if not acquired:
        log.warning(
            "SINGLE_INSTANCE_DUPLICATE_EXIT | pid=%s | mutex=%s | win32_err=%s",
            os.getpid(),
            SINGLE_INSTANCE_MUTEX_NAME,
            last_err,
        )
        print(f"[Assistant] O alta instanta ruleaza deja (cod Win32 {last_err}). Oprire proces duplicat.")
        return

    _SINGLE_INSTANCE_HANDLE = mutex_handle
    try:
        app = AssistantApp(enable_audio_feedback=True)
        if args.console:
            app.run_console()
        else:
            app.run_tray()
    finally:
        if _SINGLE_INSTANCE_HANDLE:
            release_mutex_handle(_SINGLE_INSTANCE_HANDLE)
            _SINGLE_INSTANCE_HANDLE = None


if __name__ == "__main__":
    sys.exit(main() or 0)
