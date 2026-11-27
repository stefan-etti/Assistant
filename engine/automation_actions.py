"""Lightweight Reminders (daemon timers) & Document Manager (Quick Notes + Safe Recycle Bin)."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .logger import get_assistant_logger
from .sys_bridge import SysBridge


@dataclass
class ReminderEntry:
    reminder_id: int
    message: str
    due_timestamp: float
    due_label: str
    timer: threading.Timer


class ReminderManager:
    """Gestioneaza remindere locale in memorie cu threading.Timer daemon (0 MB overhead)."""

    _REL_RE = re.compile(
        r"\b(?:peste|in)\s+(\d+|o|un|one)\s*"
        r"(secunde|secunda|secund|seconds?|sec|minute|minut|minutes?|min|ore|ora|hours?|hour|hr)\b"
    )
    _ABS_RE = re.compile(r"\b(?:la|at)\s+(\d{1,2})[:.](\d{2})\b")

    def __init__(self, on_reminder_due: Callable[[str], None] | None = None) -> None:
        self.on_reminder_due = on_reminder_due
        self.log = get_assistant_logger()
        self._lock = threading.Lock()
        self._next_id = 1
        self._active: dict[int, ReminderEntry] = {}

    def schedule_from_text(self, raw_text: str, norm_text: str, body_after_trigger: str) -> dict:
        """Extrage timpul (relativ 'peste X min' sau absolut 'la HH:MM') si mesajul reminderului."""
        delay_sec: float | None = None
        cleaned_msg = body_after_trigger

        # Cautam mai intai ora exacta ('la 18:30' / 'at 09.15') pe textul brut coborat in lowercase
        raw_low = raw_text.lower()
        abs_m = self._ABS_RE.search(raw_low)
        rel_m = self._REL_RE.search(norm_text)

        now = datetime.now()
        if rel_m:
            raw_amt, raw_unit = rel_m.group(1), rel_m.group(2)
            amount = 1 if raw_amt in {"o", "un", "one"} else int(raw_amt)
            if raw_unit.startswith("min"):
                delay_sec = float(amount * 60)
            elif raw_unit.startswith(("or", "hour", "hr")):
                delay_sec = float(amount * 3600)
            else:
                delay_sec = float(amount)
            cleaned_msg = self._REL_RE.sub(" ", cleaned_msg, count=1)
            due_dt = now + timedelta(seconds=delay_sec)
        elif abs_m:
            hh, mm = int(abs_m.group(1)), int(abs_m.group(2))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                return {"matched": True, "ok": False, "action": "set_reminder", "message": f"Ora invalida: {hh:02d}:{mm:02d}."}
            target_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target_dt <= now:
                target_dt += timedelta(days=1)
            delay_sec = (target_dt - now).total_seconds()
            due_dt = target_dt
            cleaned_msg = re.sub(r"\b(?:la|at)\s+\d{1,2}(?:[:.\s]\d{2})?\b", " ", cleaned_msg, count=1)
        else:
            return {
                "matched": True,
                "ok": False,
                "action": "set_reminder",
                "message": "Specifica timpul pentru reminder (ex: 'peste 10 minute' sau 'la 18:30').",
            }

        cleaned_msg = re.sub(r"^(?:sa|ca\s+sa|ca|to|that)\s+", "", cleaned_msg.strip()).strip()
        if not cleaned_msg:
            cleaned_msg = "Reminder Jarvis"

        due_label = due_dt.strftime("%H:%M:%S")
        rem_id = self.add_reminder(cleaned_msg, delay_sec, due_label=due_label)
        return {
            "matched": True,
            "ok": True,
            "action": "set_reminder",
            "reminder_id": rem_id,
            "delay_seconds": round(delay_sec, 2),
            "reminder_text": cleaned_msg,
            "message": f"Reminder #{rem_id} setat pentru {due_label}: '{cleaned_msg}'.",
        }

    def add_reminder(self, text: str, delay_seconds: float, due_label: str | None = None) -> int:
        delay = max(0.05, float(delay_seconds))
        due_ts = time.time() + delay
        label = due_label or datetime.fromtimestamp(due_ts).strftime("%H:%M:%S")

        with self._lock:
            rem_id = self._next_id
            self._next_id += 1

            def _fire() -> None:
                with self._lock:
                    entry = self._active.pop(rem_id, None)
                if entry is None:
                    return
                self.log.info("REMINDER_FIRED | id=%d | text=%r", rem_id, text)
                if self.on_reminder_due is not None:
                    try:
                        self.on_reminder_due(text)
                    except Exception as exc:
                        self.log.warning("REMINDER_CALLBACK_ERR | error=%s", exc)

            timer = threading.Timer(delay, _fire)
            timer.daemon = True
            self._active[rem_id] = ReminderEntry(
                reminder_id=rem_id,
                message=text,
                due_timestamp=due_ts,
                due_label=label,
                timer=timer,
            )
            timer.start()
        return rem_id

    def list_reminders(self) -> dict:
        with self._lock:
            items = sorted(self._active.values(), key=lambda e: e.due_timestamp)
        if not items:
            return {
                "matched": True,
                "ok": True,
                "action": "list_reminders",
                "count": 0,
                "message": "Nu ai niciun reminder activ.",
            }
        now_ts = time.time()
        lines = []
        for it in items:
            rem_sec = max(0, int(round(it.due_timestamp - now_ts)))
            lines.append(f"#{it.reminder_id} la {it.due_label} (peste {rem_sec}s): {it.message}")
        return {
            "matched": True,
            "ok": True,
            "action": "list_reminders",
            "count": len(items),
            "message": "Remindere active: " + " | ".join(lines),
        }

    def clear_all(self) -> dict:
        with self._lock:
            count = len(self._active)
            entries = list(self._active.values())
            self._active.clear()
        for entry in entries:
            entry.timer.cancel()
        msg = (
            f"Am anulat toate reminderele ({count})."
            if count > 0
            else "Nu exista remindere active de anulat."
        )
        return {"matched": True, "ok": True, "action": "cancel_reminders", "cancelled": count, "message": msg}


class DocumentManager:
    """Salvare notite rapide si stergere sigura (exact-match, doar in Recycle Bin)."""

    def __init__(
        self,
        bridge: SysBridge,
        notes_folder: str = r"%USERPROFILE%\Documents\JarvisNotes",
        search_dirs: list[str] | None = None,
    ) -> None:
        self.bridge = bridge
        self.notes_folder = Path(os.path.expandvars(notes_folder))
        raw_dirs = search_dirs or [
            r"%USERPROFILE%\Desktop",
            r"%USERPROFILE%\Documents",
            r"%USERPROFILE%\Downloads",
        ]
        self.search_dirs = [Path(os.path.expandvars(d)) for d in raw_dirs]

    def save_quick_note(self, note_body: str, target_dir: Path | None = None) -> dict:
        body = re.sub(r"^(?:ca|that|:|-)\s+", "", note_body.strip(), flags=re.IGNORECASE).strip()
        if not body:
            return {
                "matched": True,
                "ok": False,
                "action": "quick_note",
                "message": "Continutul notitei este gol.",
            }

        folder = target_dir or self.notes_folder
        folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stamp_file = now.strftime("%Y-%m-%d_%H-%M-%S")
        note_path = folder / f"note_{stamp_file}.txt"
        counter = 1
        while note_path.exists():
            note_path = folder / f"note_{stamp_file}_{counter}.txt"
            counter += 1

        header = now.strftime("%Y-%m-%d %H:%M:%S")
        note_path.write_text(f"[{header}]\n{body}\n", encoding="utf-8")
        return {
            "matched": True,
            "ok": True,
            "action": "quick_note",
            "path": str(note_path),
            "note": body,
            "message": f"Notita salvata in {note_path.name}: '{body}'",
        }

    def delete_to_recycle_bin(
        self,
        target_name: str,
        override_dirs: list[Path] | None = None,
        dry_run: bool = False,
    ) -> dict:
        query = target_name.strip(" .\"'")
        if len(query) < 2 or any(ch in query for ch in ("*", "?", "\\", "/")):
            return {
                "matched": True,
                "ok": False,
                "action": "delete_document",
                "message": f"Nume de fisier invalid sau incomplet pentru stergere: {target_name!r}.",
            }

        q_low = query.lower()
        has_ext = "." in query and not query.endswith(".")
        dirs = override_dirs if override_dirs is not None else self.search_dirs

        exact_matches: list[Path] = []
        seen_resolved: set[str] = set()

        for folder in dirs:
            try:
                if not folder.is_dir():
                    continue
                for entry in os.scandir(folder):
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    fname_low = entry.name.lower()
                    stem_low = os.path.splitext(fname_low)[0]
                    matched = (fname_low == q_low) if has_ext else (fname_low == q_low or stem_low == q_low)
                    if matched:
                        full_p = Path(entry.path).resolve()
                        key = str(full_p).lower()
                        if key not in seen_resolved:
                            seen_resolved.add(key)
                            exact_matches.append(full_p)
            except OSError:
                continue

        if not exact_matches:
            return {
                "matched": True,
                "ok": False,
                "action": "delete_document",
                "target": query,
                "message": f"Fisierul '{query}' nu a fost gasit (cautare exacta in Desktop/Documents/Downloads).",
            }

        if len(exact_matches) > 1:
            locations = ", ".join(str(p) for p in exact_matches[:4])
            return {
                "matched": True,
                "ok": False,
                "action": "delete_document",
                "target": query,
                "ambiguous_matches": [str(p) for p in exact_matches],
                "message": (
                    f"Stergere refuzata: s-au gasit {len(exact_matches)} fisiere cu numele '{query}' "
                    f"({locations}). Specifica extensia exacta."
                ),
            }

        victim = exact_matches[0]
        if not dry_run:
            self.bridge.recycle_file(victim)
        return {
            "matched": True,
            "ok": True,
            "action": "delete_document",
            "path": str(victim),
            "message": f"Fisierul '{victim.name}' a fost mutat in Recycle Bin.",
        }
