"""Combinatorial RO/EN Intent Router: Phonetic Fixes, Installed Apps Catalog, Browser Focus & Workflows."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from rapidfuzz import fuzz

from .automation_actions import DocumentManager, ReminderManager
from .logger import get_assistant_logger
from .screen_inspector import ScreenInspector
from .sys_bridge import SysBridge

_RO_CHAR_MAP = str.maketrans(
    {
        "ă": "a",
        "â": "a",
        "î": "i",
        "ș": "s",
        "ş": "s",
        "ț": "t",
        "ţ": "t",
        "Ă": "a",
        "Â": "a",
        "Î": "i",
        "Ș": "s",
        "Ş": "s",
        "Ț": "t",
        "Ţ": "t",
    }
)

FUZZY_PARTIAL_THRESHOLD = 82.0


def normalize_text(text: str) -> str:
    """Elimina diacriticele, cratimele clitice RO ('aminteste-mi' -> 'aminteste mi') si punctuatia Whisper."""
    mapped = text.translate(_RO_CHAR_MAP)
    decomposed = unicodedata.normalize("NFKD", mapped)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = stripped.lower()
    cleaned = re.sub(r"(?<![a-z0-9])\.|\.(?![a-z0-9])", " ", lowered)
    cleaned = cleaned.replace("-", " ")
    cleaned = re.sub(r"[^a-z0-9._\s]", " ", cleaned)
    tokens = [tok.strip("._") for tok in cleaned.split() if tok.strip("._")]
    return " ".join(tokens)


class ProcessShutdownMonitor:
    """Monitorizeaza intr-un thread daemon un proces activ si declanseaza schedule_shutdown la final."""

    def __init__(
        self,
        bridge: SysBridge,
        poll_interval: float = 0.5,
        dry_run: bool = False,
        on_triggered: Callable[[str, int], None] | None = None,
    ) -> None:
        self.bridge = bridge
        self.poll_interval = poll_interval
        self.dry_run = dry_run
        self.on_triggered = on_triggered
        self.log = get_assistant_logger()

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.watched_process: str | None = None
        self.delay_seconds: int = 30
        self.triggered_count: int = 0
        self.last_error: str | None = None

    @property
    def is_watching(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start_watching(
        self,
        process_name: str,
        delay_seconds: int = 30,
        explicit_pids: list[int] | None = None,
    ) -> tuple[bool, str]:
        target = process_name.strip()
        if not target.lower().endswith(".exe"):
            target = f"{target}.exe"

        initial_pids = (
            list(explicit_pids)
            if explicit_pids is not None
            else self.bridge.find_pids_by_name(target)
        )
        if not initial_pids:
            return False, f"Procesul '{target}' nu este activ in acest moment."

        self.stop()

        with self._lock:
            self._stop_event = threading.Event()
            self.watched_process = target
            self.delay_seconds = max(0, int(delay_seconds))
            self.last_error = None
            stop_evt = self._stop_event

            def _worker() -> None:
                tracked = set(initial_pids)
                while not stop_evt.is_set():
                    alive_tracked = {pid for pid in tracked if self.bridge.is_pid_running(pid)}
                    if explicit_pids is None:
                        current_named = set(self.bridge.find_pids_by_name(target))
                        tracked = alive_tracked | current_named
                    else:
                        tracked = alive_tracked

                    if not tracked:
                        if stop_evt.is_set():
                            return
                        try:
                            if not self.dry_run:
                                self.bridge.schedule_shutdown(self.delay_seconds)
                            self.triggered_count += 1
                            self.log.info(
                                "AUTO_SHUTDOWN_TRIGGERED | process=%s | delay=%ss | dry_run=%s",
                                target,
                                self.delay_seconds,
                                self.dry_run,
                            )
                            if self.on_triggered is not None:
                                self.on_triggered(target, self.delay_seconds)
                        except Exception as exc:
                            self.last_error = str(exc)
                            self.log.exception("AUTO_SHUTDOWN_ERROR | process=%s | error=%s", target, exc)
                        return

                    stop_evt.wait(self.poll_interval)

            self._thread = threading.Thread(
                target=_worker,
                name=f"AutoShutdownWatcher-{target}",
                daemon=True,
            )
            self._thread.start()

        return (
            True,
            f"Monitorizez '{target}' (PID: {initial_pids}) in fundal; "
            f"auto-shutdown in {self.delay_seconds}s imediat ce se incheie.",
        )

    def stop(self) -> bool:
        with self._lock:
            was_running = self._thread is not None and self._thread.is_alive()
            self._stop_event.set()
            thread = self._thread
            self._thread = None
            self.watched_process = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        return was_running


class IntentRouter:
    """Router determinist RO/EN fara LLM: phonetic_fixes, actions_catalog.json, installed_apps.json & UIA."""

    _DEFAULT_OPEN_VERBS = [
        "deschide",
        "porneste",
        "lanseaza",
        "intra in",
        "intra pe",
        "acceseaza",
        "ruleaza",
        "executa",
        "open",
        "start",
        "launch",
        "run",
        "go to",
    ]

    _DEFAULT_CLOSE_VERBS = [
        "inchide",
        "opreste",
        "omoara",
        "iesi din",
        "close",
        "kill",
        "quit",
        "exit",
        "stop",
    ]

    _DEFAULT_UIA_CLICK_PREFIXES = [
        "apasa pe butonul",
        "apasa butonul",
        "apasa pe",
        "da click pe",
        "fa click pe",
        "clic pe",
        "click on button",
        "click button",
        "click on",
        "press button",
        "tap on",
    ]

    _WATCH_PATTERNS = (
        re.compile(
            r"(?:oprest\w*|inchid\w*|sting\w*|shutdown|turn\s+off|power\s+off).*"
            r"(?:cand|dupa|when|after|once)\s+(?:se\s+|ce\s+)?"
            r"(?:termin\w*|inchid\w*|oprest\w*|finish\w*|end\w*|complet\w*|done)?\s*"
            r"([a-z0-9._]+)?"
        ),
        re.compile(
            r"(?:monitoriz\w*|urmarest\w*|watch|monitor)\s+(?:proces\w*\s+|process\s+)?([a-z0-9._]+)"
        ),
        re.compile(r"auto\s*shutdown\s+(?:dupa|after|for|la)?\s*([a-z0-9._]+)"),
    )

    _TIMED_SHUTDOWN_RE = re.compile(
        r"\b(?:oprest\w*|inchid\w*|sting\w*|shutdown|shut\s+down|turn\s+off|power\s+off)\b"
        r".*?\b(?:peste|in|dupa|after)\s+(\d+|o|un|one|jumatate|half)\s*"
        r"(secunde|secunda|sec|seconds?|minute|minut|min|minutes?|ore|ora|hours?|hr)?\b"
    )

    def __init__(
        self,
        bridge: SysBridge,
        config_path: Path | str | None = None,
        catalog_path: Path | str | None = None,
        installed_apps_path: Path | str | None = None,
        dry_run_dangerous: bool = False,
        watcher_poll_interval: float = 0.5,
        on_auto_shutdown: Callable[[str, int], None] | None = None,
        on_reminder_due: Callable[[str], None] | None = None,
    ) -> None:
        self.bridge = bridge
        self.dry_run_dangerous = dry_run_dangerous
        self.log = get_assistant_logger()
        self.inspector = ScreenInspector(bridge=self.bridge)

        project_root = Path(__file__).resolve().parent.parent
        self.config_path = Path(config_path) if config_path else (project_root / "config" / "commands.json")
        self.catalog_path = (
            Path(catalog_path) if catalog_path else (project_root / "config" / "actions_catalog.json")
        )
        self.installed_apps_path = (
            Path(installed_apps_path)
            if installed_apps_path
            else (project_root / "config" / "installed_apps.json")
        )

        legacy_cfg = self._load_json(self.config_path)
        cat_cfg = self._load_json(self.catalog_path)
        installed_cfg = self._load_json(self.installed_apps_path)

        self.auto_shutdown_delay: int = int(legacy_cfg.get("auto_shutdown_delay_seconds", 30))

        # 1. Corectii fonetice (ordonate descrescator dupa lungime ca 'pauar sel' sa se aplice inaintea cuvintelor scurte)
        raw_phonetics = cat_cfg.get("phonetic_fixes", {})
        phonetic_items: list[tuple[re.Pattern[str], str]] = []
        for bad_raw, good_raw in sorted(raw_phonetics.items(), key=lambda kv: len(kv[0]), reverse=True):
            bad_norm = normalize_text(bad_raw)
            good_norm = normalize_text(good_raw)
            if bad_norm and good_norm and bad_norm != good_norm:
                pat = re.compile(rf"\b{re.escape(bad_norm)}\b")
                phonetic_items.append((pat, good_norm))
        self.phonetic_rules = phonetic_items

        # 2. Separatori inlantuire
        raw_seps = cat_cfg.get("chain_separators") or legacy_cfg.get("chain_separators") or [
            " si ",
            " apoi ",
            " and ",
            " then ",
            ",",
        ]
        self.chain_separators: list[str] = [s for s in raw_seps if s]

        # 3. Verbe Open / Close + laptop_apps + installed_apps.json + app_aliases
        app_ctrl = legacy_cfg.get("app_control", {})
        self.open_verbs: list[str] = sorted(
            {normalize_text(v) for v in (app_ctrl.get("open_verbs", []) + self._DEFAULT_OPEN_VERBS) if normalize_text(v)},
            key=len,
            reverse=True,
        )
        self.close_verbs: list[str] = sorted(
            {normalize_text(v) for v in (app_ctrl.get("close_verbs", []) + self._DEFAULT_CLOSE_VERBS) if normalize_text(v)},
            key=len,
            reverse=True,
        )

        self.process_map: dict[str, str] = {
            normalize_text(k): v
            for k, v in app_ctrl.get("process_map", {}).items()
            if normalize_text(k)
        }

        # Construim dictionarul unificat laptop_apps din actions_catalog.json + commands.json
        self.laptop_apps: dict[str, dict[str, Any]] = {}
        for app_key, spec in cat_cfg.get("laptop_apps", {}).items():
            nk = normalize_text(app_key)
            if not nk:
                continue
            proc_exe = spec.get("process")
            if proc_exe:
                self.process_map[nk] = proc_exe
            self.laptop_apps[nk] = {
                "id": nk,
                "name": app_key.title() if app_key.islower() else app_key,
                "process": proc_exe,
                "launch": list(spec.get("launch", [])),
            }

        # Imbogatim cu cai specifice din legacy app_aliases (ex: glob Blender 5.3, Code::Blocks C:\Program Files)
        for legacy_app in legacy_cfg.get("app_aliases", []):
            lid = normalize_text(legacy_app.get("id", ""))
            extra_targets = list(legacy_app.get("targets", []))
            if lid in self.laptop_apps:
                existing = self.laptop_apps[lid]["launch"]
                # Inseram glob-urile / caile directe verificate la inceput (dupa URI daca primul e URI rapid ca 'spotify:')
                for t in extra_targets:
                    if t not in existing:
                        if t.startswith("glob:") or ":\\" in t:
                            insert_pos = 1 if (existing and existing[0].endswith(":")) else 0
                            existing.insert(insert_pos, t)
                        else:
                            existing.append(t)
            elif lid:
                self.laptop_apps[lid] = {
                    "id": lid,
                    "name": legacy_app.get("name", lid),
                    "process": self.process_map.get(lid),
                    "launch": extra_targets,
                }

        # Incarcam catalogul complet scanat de pe laptop (config/installed_apps.json)
        self.installed_apps: list[dict[str, Any]] = []
        for item in installed_cfg.get("apps", []):
            nname = normalize_text(item.get("norm_name") or item.get("name") or "")
            if not nname:
                continue
            entry_copy = {
                "name": item.get("name", nname),
                "norm_name": nname,
                "targets": list(item.get("targets", [])),
                "process": item.get("process"),
            }
            self.installed_apps.append(entry_copy)
            if entry_copy["process"] and nname not in self.process_map:
                self.process_map[nname] = entry_copy["process"]

        # 4. Web shortcuts & Web searches
        merged_ws = {**legacy_cfg.get("web_shortcuts", {}), **cat_cfg.get("web_shortcuts", {})}
        self.web_shortcuts: dict[str, str] = {
            normalize_text(k): v for k, v in merged_ws.items() if normalize_text(k)
        }

        web_srch = cat_cfg.get("web_searches") or legacy_cfg.get("web_searches") or {}
        self.search_verbs: list[str] = sorted(
            [normalize_text(v) for v in web_srch.get("search_verbs", []) if normalize_text(v)],
            key=len,
            reverse=True,
        )
        self.search_engines: dict[str, dict[str, Any]] = {}
        for eng_id, eng_cfg in web_srch.get("engines", {}).items():
            self.search_engines[eng_id] = {
                "url_template": eng_cfg.get("url_template", "https://www.google.com/search?q={query}"),
                "triggers": sorted(
                    [normalize_text(t) for t in eng_cfg.get("triggers", []) if normalize_text(t)],
                    key=len,
                    reverse=True,
                ),
            }

        # 5. Browser & Tabs (ordinale + quick_commands cu focus_browser)
        bt_cfg = cat_cfg.get("browser_and_tabs", {})
        self.ordinal_pairs: list[tuple[str, int]] = []
        for idx_str, words in bt_cfg.get("ordinals", {}).items():
            idx_num = int(idx_str)
            for w in words:
                nw = self.apply_phonetic_fixes(normalize_text(w))
                if nw:
                    self.ordinal_pairs.append((nw, idx_num))
        self.ordinal_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)

        self.browser_quick_cmds: dict[str, dict[str, Any]] = {}
        for qc_id, qc_spec in bt_cfg.get("quick_commands", {}).items():
            self.browser_quick_cmds[qc_id] = {
                "focus_browser": bool(qc_spec.get("focus_browser", True)),
                "keys": list(qc_spec.get("keys", [])),
                "_norm_phrases": [
                    self.apply_phonetic_fixes(normalize_text(p))
                    for p in qc_spec.get("phrases", [])
                    if normalize_text(p)
                ],
            }

        self.browser_aliases: list[tuple[str, str]] = [
            ("google chrome", "chrome"),
            ("microsoft edge", "edge"),
            ("chrome", "chrome"),
            ("google", "chrome"),
            ("edge", "edge"),
            ("brave", "brave"),
            ("firefox", "firefox"),
            ("opera", "opera"),
            ("browser", "chrome"),
        ]

        # 6. Clipboard & Terminal
        self.clipboard_cmds: dict[str, dict[str, Any]] = {}
        for cb_id, cb_spec in cat_cfg.get("clipboard_and_terminal", {}).items():
            self.clipboard_cmds[cb_id] = {
                "keys": list(cb_spec.get("keys", [])),
                "_norm_phrases": [
                    self.apply_phonetic_fixes(normalize_text(p))
                    for p in cb_spec.get("phrases", [])
                    if normalize_text(p)
                ],
            }

        # 7. Documents & Reminders
        doc_legacy = legacy_cfg.get("document_actions", {})
        dr_cat = cat_cfg.get("documents_and_reminders", {})

        self.doc_hotkeys: dict[str, dict[str, Any]] = {
            "save_as": {
                "keys": ["CTRL", "SHIFT", "S"],
                "phrases": [
                    normalize_text(p)
                    for p in (dr_cat.get("save_as") or doc_legacy.get("save_as", {}).get("phrases", []))
                    if normalize_text(p)
                ],
            },
            "save_doc": {
                "keys": ["CTRL", "S"],
                "phrases": [
                    normalize_text(p)
                    for p in (dr_cat.get("save_doc") or doc_legacy.get("save_active", {}).get("phrases", []))
                    if normalize_text(p)
                ],
            },
            "new_doc": {
                "keys": ["CTRL", "N"],
                "phrases": [
                    normalize_text(p)
                    for p in (dr_cat.get("new_doc") or doc_legacy.get("new_document", {}).get("phrases", []))
                    if normalize_text(p)
                ],
            },
        }

        qn_legacy = doc_legacy.get("quick_note", {})
        del_legacy = doc_legacy.get("delete_document", {})
        self.quick_note_triggers: list[str] = sorted(
            {
                normalize_text(t)
                for t in (dr_cat.get("note_triggers", []) + qn_legacy.get("triggers", []))
                if normalize_text(t)
            },
            key=len,
            reverse=True,
        )
        self.delete_doc_triggers: list[str] = sorted(
            {
                normalize_text(t)
                for t in (dr_cat.get("delete_triggers", []) + del_legacy.get("triggers", []))
                if normalize_text(t)
            },
            key=len,
            reverse=True,
        )
        self.folder_aliases: dict[str, str] = {
            normalize_text(k): v
            for k, v in doc_legacy.get("open_folder", {}).get("aliases", {}).items()
            if normalize_text(k)
        }
        self.documents = DocumentManager(
            bridge=self.bridge,
            notes_folder=qn_legacy.get("folder", r"%USERPROFILE%\Documents\JarvisNotes"),
            search_dirs=del_legacy.get("search_dirs"),
        )

        rem_legacy = legacy_cfg.get("reminders", {})
        self.reminder_triggers: list[str] = sorted(
            {
                normalize_text(t)
                for t in (dr_cat.get("reminder_triggers", []) + rem_legacy.get("triggers", []))
                if normalize_text(t)
            },
            key=len,
            reverse=True,
        )
        self.reminder_list_triggers: list[str] = list(
            {
                normalize_text(t)
                for t in (dr_cat.get("list_reminders", []) + rem_legacy.get("list_triggers", []))
                if normalize_text(t)
            }
        )
        self.reminder_cancel_triggers: list[str] = [
            normalize_text(t) for t in rem_legacy.get("cancel_triggers", ["anuleaza reminderele", "cancel reminders"])
        ]
        self.reminders = ReminderManager(on_reminder_due=on_reminder_due)

        # 8. Power & System (combinat actions_catalog.json + commands.json)
        ps_cat = cat_cfg.get("power_and_system", {})
        sm_leg = legacy_cfg.get("system_and_media", {})
        self.power_system_phrases: dict[str, list[str]] = {}
        all_ps_keys = set(ps_cat.keys()) | set(sm_leg.keys())
        for k in all_ps_keys:
            combined = list(ps_cat.get(k, [])) + list(sm_leg.get(k, []))
            self.power_system_phrases[k] = [
                self.apply_phonetic_fixes(normalize_text(p)) for p in combined if normalize_text(p)
            ]

        # 9. Workflows (actions_catalog.json are prioritate peste commands.json)
        merged_wf = {**legacy_cfg.get("workflows", {}), **cat_cfg.get("workflows", {})}
        self.workflows: dict[str, dict[str, Any]] = {}
        for wf_id, wf_cfg in merged_wf.items():
            copied = dict(wf_cfg)
            copied["_norm_phrases"] = [
                self.apply_phonetic_fixes(normalize_text(p))
                for p in wf_cfg.get("phrases", [])
                if normalize_text(p)
            ]
            self.workflows[wf_id] = copied

        # 10. UI Macros & UI Automation
        self.ui_macros: dict[str, dict[str, Any]] = {}
        for m_id, m_cfg in legacy_cfg.get("ui_macros", {}).items():
            copied = dict(m_cfg)
            copied["_norm_phrases"] = [
                self.apply_phonetic_fixes(normalize_text(p))
                for p in m_cfg.get("phrases", [])
                if normalize_text(p)
            ]
            self.ui_macros[m_id] = copied

        self.uia_click_prefixes: list[str] = sorted(
            [normalize_text(p) for p in self._DEFAULT_UIA_CLICK_PREFIXES],
            key=len,
            reverse=True,
        )
        self.uia_active_win_phrases = [
            "ce fereastra este activa",
            "ce fereastra e activa",
            "fereastra activa",
            "active window",
            "what window is active",
        ]
        self.uia_list_tabs_phrases = [
            "ce taburi am deschise",
            "ce tab am deschise",
            "lista taburi",
            "arata taburile",
            "list browser tabs",
            "list browser tab",
            "what tabs are open",
            "what tab are open",
        ]

        self._start_menu_cache: list[tuple[str, str, Path]] | None = None
        self._apps_folder_cache: list[tuple[str, str, str]] | None = None

        self.monitor = ProcessShutdownMonitor(
            bridge=self.bridge,
            poll_interval=watcher_poll_interval,
            dry_run=dry_run_dangerous,
            on_triggered=on_auto_shutdown,
        )

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def apply_phonetic_fixes(self, norm_text: str) -> str:
        """Corecteaza transcrierile fonetice bilingve ('spotifai' -> 'spotify', 'pauar sel' -> 'powershell')."""
        fixed = norm_text
        for pattern, replacement in self.phonetic_rules:
            fixed = pattern.sub(replacement, fixed)
        return " ".join(fixed.split())

    def normalize_and_fix(self, text: str) -> str:
        return self.apply_phonetic_fixes(normalize_text(text))

    def _get_start_menu_index(self, refresh: bool = False) -> list[tuple[str, str, Path]]:
        if self._start_menu_cache is None or refresh:
            raw_shortcuts = self.bridge.scan_start_menu_shortcuts()
            self._start_menu_cache = [
                (display_name, normalize_text(display_name), path)
                for display_name, path in raw_shortcuts
                if normalize_text(display_name)
            ]
        return self._start_menu_cache

    def _get_apps_folder_index(self, refresh: bool = False) -> list[tuple[str, str, str]]:
        if self._apps_folder_cache is None or refresh:
            raw_apps = self.bridge.scan_apps_folder()
            self._apps_folder_cache = [
                (display_name, normalize_text(display_name), target_uri)
                for display_name, target_uri in raw_apps
                if normalize_text(display_name)
            ]
        return self._apps_folder_cache

    def shutdown(self) -> None:
        self.monitor.stop()
        self.reminders.clear_all()

    def route_and_execute(self, text: str) -> dict[str, Any]:
        return self.route(text)

    def route(self, text: str) -> dict[str, Any]:
        norm_raw = normalize_text(text)
        norm = self.apply_phonetic_fixes(norm_raw)
        self.log.info("COMMAND_IN | raw=%r | norm=%r | phonetic_fixed=%r", text, norm_raw, norm)

        if not norm:
            res = {"matched": False, "ok": False, "message": "Comanda goala."}
            self.log.warning("COMMAND_EMPTY | raw=%r", text)
            return res

        try:
            result = self._route_top_level(text, norm)
        except Exception as exc:
            self.log.exception("COMMAND_EXCEPTION | raw=%r | norm=%r | error=%s", text, norm, exc)
            return {
                "matched": True,
                "ok": False,
                "action": "exception",
                "error": str(exc),
                "message": f"Eroare la executia comenzii '{text}': {exc}",
            }

        if result.get("matched") and result.get("ok", True):
            self.log.info(
                "COMMAND_OK | action=%s | target=%s | msg=%s",
                result.get("action"),
                result.get("target", "-"),
                result.get("message"),
            )
        else:
            self.log.warning(
                "COMMAND_FAIL | matched=%s | action=%s | msg=%s",
                result.get("matched"),
                result.get("action", "none"),
                result.get("message"),
            )
        return result

    # -------------------- Top-Level: Workflows, Remindere, Notite & Chaining --------------------

    def _resolve_focus_wait_exes_for_result(self, step_res: dict[str, Any]) -> list[str]:
        act = step_res.get("action")
        if act == "open_app":
            app_id = normalize_text(str(step_res.get("app_id") or step_res.get("app") or ""))
            if app_id in {"powershell", "terminal"}:
                return ["WindowsTerminal.exe", "powershell.exe", "pwsh.exe", "OpenConsole.exe"]
            proc = self.process_map.get(app_id)
            if proc:
                return [proc]
            target = str(step_res.get("target") or "")
            if target.lower().endswith(".exe"):
                return [Path(target).name]
        elif act == "open_url":
            return ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"]
        elif act == "open_folder":
            return ["explorer.exe"]
        return []

    def _step_requires_foreground_focus(self, norm_seg: str) -> bool:
        return bool(
            self._match_clipboard_terminal(norm_seg) is not None
            or self._match_browser_quick_cmd(norm_seg) is not None
            or self._match_doc_hotkey(norm_seg) is not None
            or self._parse_numbered_tab_action(norm_seg) is not None
            or self._extract_uia_click_target(norm_seg, norm_seg) is not None
            or self._match_ui_macro(norm_seg, allow_fuzzy=False) is not None
        )

    def _route_top_level(self, raw_text: str, norm: str) -> dict[str, Any]:
        # 1. Fraze complete din workflows (ex: 'open powershell and paste from clipboard', 'mod studiu')
        wf_id = self._match_workflow(norm, allow_fuzzy=False)
        if wf_id is not None:
            return self._exec_workflow(wf_id)

        rem_res = self._try_route_reminder(raw_text, norm)
        if rem_res is not None:
            return rem_res

        note_res = self._try_route_quick_note(raw_text, norm)
        if note_res is not None:
            return note_res

        # 2. Comenzi inlantuite arbitrare ('deschide notepad, lipeste si salveaza')
        segments = self._split_chained_segments(raw_text)
        if len(segments) >= 2:
            norm_first = self.normalize_and_fix(segments[0])
            if self._starts_with_search_verb(norm_first) and not self._looks_like_standalone_command(
                self.normalize_and_fix(segments[1])
            ):
                return self._route_single(raw_text, norm)

            probed: list[tuple[str, str]] = [
                (seg, self.normalize_and_fix(seg)) for seg in segments if self.normalize_and_fix(seg)
            ]
            if len(probed) >= 2 and all(self._can_match_single(s_raw, s_norm) for s_raw, s_norm in probed):
                sub_results: list[dict[str, Any]] = []
                focus_waits: list[dict[str, Any]] = []

                for idx, (s_raw, s_norm) in enumerate(probed):
                    if idx > 0:
                        prev_res = sub_results[-1]
                        wait_exes = self._resolve_focus_wait_exes_for_result(prev_res)
                        if wait_exes and self._step_requires_foreground_focus(s_norm):
                            focused = (
                                True
                                if self.dry_run_dangerous
                                else self.bridge.wait_for_foreground_window(wait_exes, timeout_sec=2.5)
                            )
                            focus_waits.append(
                                {
                                    "after_step": idx - 1,
                                    "targets": wait_exes,
                                    "max_wait_sec": 2.5,
                                    "focused": focused,
                                }
                            )
                        elif not self.dry_run_dangerous:
                            time.sleep(0.15)

                    sub_results.append(self._route_single(s_raw, s_norm))

                all_ok = all(r.get("matched") and r.get("ok", True) for r in sub_results)
                summary = " -> ".join(r.get("message", "") for r in sub_results)
                return {
                    "matched": True,
                    "ok": all_ok,
                    "action": "chain",
                    "steps": sub_results,
                    "focus_waits": focus_waits,
                    "message": summary,
                }

        return self._route_single(raw_text, norm)

    def _split_chained_segments(self, raw_text: str) -> list[str]:
        word_seps = []
        has_comma = False
        for sep in self.chain_separators:
            if sep.strip() == ",":
                has_comma = True
            else:
                clean_sep = normalize_text(sep)
                if clean_sep:
                    word_seps.append(clean_sep)

        working = raw_text
        if has_comma:
            working = working.replace(",", "\x1f")

        sep_regex_parts = [
            r"\b(?:și|si)\b",
            r"\bapoi\b",
            r"\bdup[ăa]\s+aia\b",
            r"\bdup[ăa]\s+care\b",
            r"\bpe\s+urm[ăa]\b",
            r"\band\b",
            r"\bthen\b",
            r"\bafter\s+that\b",
            r"\bafterwards\b",
        ]
        for extra in word_seps:
            esc = r"\s+".join(re.escape(w) for w in extra.split())
            sep_regex_parts.append(rf"\b{esc}\b")

        combined_re = re.compile("|".join(sep_regex_parts), flags=re.IGNORECASE)
        working = combined_re.sub("\x1f", working)
        return [p.strip() for p in working.split("\x1f") if p.strip()]

    def _looks_like_standalone_command(self, norm_seg: str) -> bool:
        all_verbs = (
            self.open_verbs
            + self.close_verbs
            + self.search_verbs
            + self.quick_note_triggers
            + self.delete_doc_triggers
            + self.reminder_triggers
            + self.uia_click_prefixes
        )
        for v in all_verbs:
            if norm_seg == v or norm_seg.startswith(f"{v} "):
                return True
        return bool(
            self._parse_numbered_tab_action(norm_seg) is not None
            or self._match_browser_quick_cmd(norm_seg) is not None
            or self._match_clipboard_terminal(norm_seg) is not None
            or self._match_power_or_system(norm_seg) is not None
            or self._match_ui_macro(norm_seg, allow_fuzzy=False) is not None
        )

    def _can_match_single(self, raw_seg: str, norm_seg: str) -> bool:
        if not norm_seg:
            return False
        return bool(
            self._is_cancel_shutdown(norm_seg)
            or self._extract_watch_process(norm_seg) is not None
            or self._try_route_reminder_check_only(norm_seg)
            or self._parse_numbered_tab_action(norm_seg) is not None
            or self._match_browser_quick_cmd(norm_seg) is not None
            or self._match_uia_screen_query(norm_seg) is not None
            or self._extract_uia_click_target(raw_seg, norm_seg) is not None
            or self._extract_timed_shutdown(norm_seg) is not None
            or self._match_power_or_system(norm_seg) is not None
            or self._match_clipboard_terminal(norm_seg) is not None
            or self._match_workflow(norm_seg, allow_fuzzy=False) is not None
            or self._match_ui_macro(norm_seg, allow_fuzzy=False) is not None
            or self._match_doc_hotkey(norm_seg) is not None
            or self._match_quick_note_prefix(norm_seg) is not None
            or self._extract_delete_doc_target(raw_seg, norm_seg) is not None
            or self._parse_web_search(norm_seg) is not None
            or self._match_standalone_web_shortcut(norm_seg) is not None
            or self._extract_open_target_query(norm_seg) is not None
            or self._extract_close_target_query(norm_seg) is not None
        )

    # -------------------- Rutare Comanda Individuala --------------------

    def _route_single(self, raw_text: str, norm: str) -> dict[str, Any]:
        # 1. Anulare oprire / monitorizare
        if self._is_cancel_shutdown(norm):
            return self._exec_cancel_shutdown()

        # 2. Workflow exact
        wf_id = self._match_workflow(norm, allow_fuzzy=False)
        if wf_id is not None:
            return self._exec_workflow(wf_id)

        # 3. Monitorizare proces + Auto-Shutdown
        watch_target = self._extract_watch_process(norm)
        if watch_target is not None:
            ok, msg = self.monitor.start_watching(
                process_name=watch_target,
                delay_seconds=self.auto_shutdown_delay,
            )
            return {
                "matched": True,
                "ok": ok,
                "action": "watch_process_shutdown",
                "process": watch_target,
                "message": msg,
            }

        # 4. Tab-uri numerotate ('inchide al doilea tab de pe google', 'close second tab in chrome')
        tab_spec = self._parse_numbered_tab_action(norm)
        if tab_spec is not None:
            return self._exec_numbered_tab_action(*tab_spec)

        # 5. Comenzi rapide Browser & Tab-uri ('tabul urmator', 'inchide tabul', 'redeschide tabul', 'refresh')
        bqc_id = self._match_browser_quick_cmd(norm)
        if bqc_id is not None:
            return self._exec_browser_quick_cmd(bqc_id)

        # 6. Inspectie ecran & click UI Automation ('apasa pe <buton>', 'ce fereastra e activa')
        uia_query_act = self._match_uia_screen_query(norm)
        if uia_query_act is not None:
            return self._exec_uia_screen_query(uia_query_act)

        uia_click_lbl = self._extract_uia_click_target(raw_text, norm)
        if uia_click_lbl is not None:
            return self._exec_uia_click(uia_click_lbl)

        # 7. Remindere
        rem_res = self._try_route_reminder(raw_text, norm)
        if rem_res is not None:
            return rem_res

        # 8. Shutdown cu durata explicita ('opreste calculatorul peste 15 minute')
        timed_delay = self._extract_timed_shutdown(norm)
        if timed_delay is not None:
            if not self.dry_run_dangerous:
                self.bridge.schedule_shutdown(timed_delay)
            return {
                "matched": True,
                "ok": True,
                "action": "schedule_shutdown",
                "delay_seconds": timed_delay,
                "message": f"Shutdown programat peste {timed_delay} secunde.",
            }

        # 9. Power, System & Media ('close the laptop', 'da restart', 'sleep laptop', 'status ram', 'pune pauza')
        ps_act = self._match_power_or_system(norm)
        if ps_act is not None:
            return self._exec_power_or_system(ps_act)

        # 10. Clipboard & Terminal ('lipeste', 'paste from clipboard', 'apasa enter', 'curata terminalul')
        cb_id = self._match_clipboard_terminal(norm)
        if cb_id is not None:
            return self._exec_clipboard_terminal(cb_id)

        # 11. UI Macros
        macro_id = self._match_ui_macro(norm, allow_fuzzy=False)
        if macro_id is not None:
            return self._exec_ui_macro(macro_id)

        # 12. Documente (Save As, Save, New Doc, Quick Note, Safe Delete Recycle Bin)
        doc_hk = self._match_doc_hotkey(norm)
        if doc_hk is not None:
            return self._exec_doc_hotkey(doc_hk)

        note_res = self._try_route_quick_note(raw_text, norm)
        if note_res is not None:
            return note_res

        del_target = self._extract_delete_doc_target(raw_text, norm)
        if del_target is not None:
            return self.documents.delete_to_recycle_bin(del_target, dry_run=self.dry_run_dangerous)

        # 13. Cautari Web ('cauta pe youtube X', 'search X on github')
        search_spec = self._parse_web_search(norm)
        if search_spec is not None:
            return self._exec_web_search(*search_spec)

        # 14. Scurtaturi Web rostite direct ('youtube studio', 'posteaza pe youtube')
        direct_url_key = self._match_standalone_web_shortcut(norm)
        if direct_url_key is not None:
            return self._exec_open_url(self.web_shortcuts[direct_url_key], label=direct_url_key)

        # 15. Deschidere folder / site web / aplicatie ('run powershell', 'open spotify', 'deschide armory crate')
        open_q = self._extract_open_target_query(norm)
        if open_q is not None:
            return self._exec_open_any(open_q)

        # 16. Inchidere aplicatie ('inchide spotify', 'close discord')
        close_q = self._extract_close_target_query(norm)
        if close_q is not None:
            return self._exec_close_app(close_q)

        # 17. Fallback Fuzzy pe fraze lungi (>= 8 caractere)
        wf_fuzzy = self._match_workflow(norm, allow_fuzzy=True)
        if wf_fuzzy is not None:
            return self._exec_workflow(wf_fuzzy)

        macro_fuzzy = self._match_ui_macro(norm, allow_fuzzy=True)
        if macro_fuzzy is not None:
            return self._exec_ui_macro(macro_fuzzy)

        ps_fuzzy = self._match_power_or_system_fuzzy(norm)
        if ps_fuzzy is not None:
            return self._exec_power_or_system(ps_fuzzy)

        return {"matched": False, "ok": False, "message": f"Comanda nerecunoscuta: {raw_text!r}"}

    # -------------------- Browser & Tab-uri (focus_browser + SendInput) --------------------

    def _parse_numbered_tab_action(self, norm_text: str) -> tuple[str, int, str] | None:
        if not re.search(r"\b(tab|tabul|fila)\b", norm_text):
            return None
        if norm_text == "alt tab" or any(p in norm_text for p in self.uia_list_tabs_phrases):
            return None

        tab_index: int | None = None
        for ord_phrase, num in self.ordinal_pairs:
            if re.search(rf"\b{re.escape(ord_phrase)}\b", norm_text):
                tab_index = num
                break
        if tab_index is None:
            return None

        cleaned = self._strip_polite_wrappers(norm_text)
        mode = "switch"
        for cv in ("inchide", "sterge", "omoara", "close", "kill", "remove"):
            if re.search(rf"\b{cv}\b", cleaned):
                mode = "close"
                break

        browser_name = "chrome"
        for b_alias, b_id in self.browser_aliases:
            if re.search(rf"\b{re.escape(b_alias)}\b", cleaned):
                browser_name = b_id
                break

        return mode, tab_index, browser_name

    def _exec_numbered_tab_action(self, mode: str, tab_index: int, browser_name: str) -> dict[str, Any]:
        select_keys = ["CTRL", str(tab_index)]
        sent_combos = ["+".join(select_keys)]

        if not self.dry_run_dangerous:
            hwnd = self.bridge.focus_browser(browser_name=browser_name, settle_sec=0.18)
            if hwnd is None:
                return {
                    "matched": True,
                    "ok": False,
                    "action": "numbered_tab",
                    "tab_action": mode,
                    "tab_index": tab_index,
                    "browser": browser_name,
                    "message": f"Nu am gasit o fereastra vizibila pentru browserul {browser_name}.",
                }
            self.bridge.send_hotkey(select_keys)
            if mode == "close":
                time.sleep(0.10)
                self.bridge.send_hotkey(["CTRL", "W"])

        if mode == "close":
            sent_combos.append("CTRL+W")

        pos_lbl = "ultimul tab (Ctrl+9)" if tab_index == 9 else f"tab-ul #{tab_index}"
        act_lbl = "Am inchis" if mode == "close" else "Am comutat la"
        return {
            "matched": True,
            "ok": True,
            "action": "numbered_tab",
            "tab_action": mode,
            "tab_index": tab_index,
            "browser": browser_name,
            "keys_sent": sent_combos,
            "message": f"{act_lbl} {pos_lbl} in {browser_name} ({' -> '.join(sent_combos)}).",
        }

    def _match_browser_quick_cmd(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        for qc_id, spec in self.browser_quick_cmds.items():
            for p in spec["_norm_phrases"]:
                if self._phrase_matches(cleaned, p, allow_fuzzy=False):
                    return qc_id
        return None

    def _exec_browser_quick_cmd(self, qc_id: str) -> dict[str, Any]:
        spec = self.browser_quick_cmds[qc_id]
        keys = list(spec["keys"])
        if not self.dry_run_dangerous:
            if spec.get("focus_browser", True):
                hwnd = self.bridge.focus_browser("chrome", settle_sec=0.18)
                if hwnd is None:
                    return {
                        "matched": True,
                        "ok": False,
                        "action": "browser_tab_cmd",
                        "command_id": qc_id,
                        "message": "Nu am gasit o fereastra activa de browser (Chrome/Edge).",
                    }
            self.bridge.send_hotkey(keys)

        combo = "+".join(keys)
        return {
            "matched": True,
            "ok": True,
            "action": "browser_tab_cmd",
            "command_id": qc_id,
            "keys": keys,
            "message": f"Browser ({qc_id}): {combo} trimis.",
        }

    # -------------------- Clipboard, Terminal, Power & System --------------------

    def _match_clipboard_terminal(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        for cb_id, spec in self.clipboard_cmds.items():
            for p in spec["_norm_phrases"]:
                if self._phrase_matches(cleaned, p, allow_fuzzy=False):
                    return cb_id
        return None

    def _exec_clipboard_terminal(self, cb_id: str) -> dict[str, Any]:
        keys = list(self.clipboard_cmds[cb_id]["keys"])
        if not self.dry_run_dangerous:
            self.bridge.send_hotkey(keys)
        combo = "+".join(keys)
        return {
            "matched": True,
            "ok": True,
            "action": "clipboard_terminal",
            "command_id": cb_id,
            "keys": keys,
            "message": f"Tastatura ({cb_id}): {combo} trimis.",
        }

    def _match_power_or_system(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        for act_key, phrases in self.power_system_phrases.items():
            if act_key == "cancel_shutdown":
                continue
            for p in phrases:
                if self._phrase_matches(cleaned, p, allow_fuzzy=False):
                    return act_key

        # Pattern combinatoriu shutdown rapid ('close the laptop', 'shut down the pc', 'opreste calculatorul')
        if re.fullmatch(
            r"(?:close|shut\s*down|power\s+off|turn\s+off|inchid\w*|oprest\w*|sting\w*)"
            r"(?:\s+(?:the|my))?"
            r"(?:\s+(?:laptop\w*|pc|computer\w*|calculator\w*|sistem\w*))?",
            cleaned,
        ):
            if cleaned not in {"close", "inchide", "opreste", "stinge"}:
                return "shutdown_now"

        # Radacini lexicale uzuale
        if re.search(
            r"\b(bloc\w*|lock\w*)\b.*\b(ecran\w*|pc|calc\w*|laptop\w*|screen\w*|workstat\w*|sesiun\w*|comput\w*)\b",
            cleaned,
        ):
            return "lock_pc"
        if re.search(
            r"\b(ram|memori\w*|memory)\b.*\b(liber\w*|utiliz\w*|ocup\w*|star\w*|stat\w*|free|usag\w*|check|sistem\w*|system\w*)\b"
            r"|\b(cat\w*|verific\w*|check|how\s+much)\b.*\b(ram|memori\w*|memory)\b",
            cleaned,
        ):
            return "ram_status"
        if re.search(
            r"\b(mute|unmute|mut)\b|\b(oprest\w*|pornest\w*|fara|tai\w*)\s+(?:tot\s+)?sunet\w*\b",
            cleaned,
        ):
            return "volume_mute"
        if re.search(
            r"\b(volum\w*|sunet\w*|da)\b.*\b(mai\s+tare|crest\w*|up|loud\w*|increas\w*)\b|\blouder\b",
            cleaned,
        ):
            return "volume_up"
        if re.search(
            r"\b(volum\w*|sunet\w*|da)\b.*\b(mai\s+incet|scad\w*|down|quiet\w*|decreas\w*|lower)\b|\bquieter\b",
            cleaned,
        ):
            return "volume_down"
        if re.search(r"\b(pies\w*|melodi\w*|cantec\w*|track\w*|song\w*)\b.*\b(urmatoar\w*|next)\b", cleaned):
            return "media_next"
        if re.search(r"\b(pies\w*|melodi\w*|cantec\w*|track\w*|song\w*)\b.*\b(anterioar\w*|trecut\w*|prev\w*)\b", cleaned):
            return "media_prev"
        if re.search(
            r"\b(pauz\w*|pause|play|red\w*|continu\w*|resum\w*|oprest\w*|pornest\w*)\b.*\b(muzic\w*|music|media)\b",
            cleaned,
        ):
            return "media_play_pause"
        return None

    def _match_power_or_system_fuzzy(self, norm_text: str) -> str | None:
        for act_key, phrases in self.power_system_phrases.items():
            for p in phrases:
                if self._phrase_matches(norm_text, p, allow_fuzzy=True):
                    return act_key
        return None

    def _exec_power_or_system(self, act: str) -> dict[str, Any]:
        if act == "shutdown_now":
            delay = 5
            if not self.dry_run_dangerous:
                self.bridge.schedule_shutdown(delay)
            return {
                "matched": True,
                "ok": True,
                "action": "power_shutdown",
                "delay_seconds": delay,
                "message": (
                    f"Shutdown programat in {delay} secunde! "
                    f"Spune 'Anuleaza oprirea' ('Cancel shutdown') pentru a anula."
                ),
            }
        if act == "restart_now":
            delay = 5
            if not self.dry_run_dangerous:
                self.bridge.restart_system(delay)
            return {
                "matched": True,
                "ok": True,
                "action": "power_restart",
                "delay_seconds": delay,
                "message": (
                    f"Restart programat in {delay} secunde! "
                    f"Spune 'Anuleaza oprirea' ('Cancel shutdown') pentru a anula."
                ),
            }
        if act == "sleep_now":
            if not self.dry_run_dangerous:
                self.bridge.sleep_system()
            return {
                "matched": True,
                "ok": True,
                "action": "power_sleep",
                "message": "Laptopul intra in modul Sleep (SetSuspendState).",
            }
        if act == "ram_status":
            ram = self.bridge.get_ram_stats()
            return {
                "matched": True,
                "ok": True,
                "action": "get_ram_stats",
                "data": ram,
                "message": (
                    f"RAM utilizat: {ram.used_mb}/{ram.total_mb} MB ({ram.memory_load_percent}%) | "
                    f"Liber: {ram.avail_mb} MB"
                ),
            }
        if act == "media_play_pause":
            if not self.dry_run_dangerous:
                self.bridge.media_play_pause()
            return {"matched": True, "ok": True, "action": act, "message": "Media: Play/Pause comutat."}
        if act == "media_next":
            if not self.dry_run_dangerous:
                self.bridge.media_next_track()
            return {"matched": True, "ok": True, "action": act, "message": "Media: Melodia urmatoare."}
        if act == "media_prev":
            if not self.dry_run_dangerous:
                self.bridge.media_prev_track()
            return {"matched": True, "ok": True, "action": act, "message": "Media: Melodia anterioara."}
        if act == "volume_up":
            if not self.dry_run_dangerous:
                self.bridge.volume_up(steps=5)
            return {"matched": True, "ok": True, "action": act, "message": "Audio: Volum crescut (+10%)."}
        if act == "volume_down":
            if not self.dry_run_dangerous:
                self.bridge.volume_down(steps=5)
            return {"matched": True, "ok": True, "action": act, "message": "Audio: Volum redus (-10%)."}
        if act == "volume_mute":
            if not self.dry_run_dangerous:
                self.bridge.volume_mute()
            return {"matched": True, "ok": True, "action": act, "message": "Audio: Mute/Unmute comutat."}
        if act == "lock_pc":
            if not self.dry_run_dangerous:
                self.bridge.lock_workstation()
            return {
                "matched": True,
                "ok": True,
                "action": "lock_screen",
                "message": "Sesiunea Windows a fost blocata (LockWorkStation).",
            }
        if act == "cancel_shutdown":
            return self._exec_cancel_shutdown()
        return {"matched": False, "ok": False, "message": f"Actiune necunoscuta: {act!r}"}

    # -------------------- UI Automation --------------------

    def _match_uia_screen_query(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        if any(cleaned == p or (len(p) >= 10 and p in cleaned) for p in self.uia_active_win_phrases):
            return "active_window"
        if any(cleaned == p or (len(p) >= 10 and p in cleaned) for p in self.uia_list_tabs_phrases):
            return "list_tabs"
        return None

    def _exec_uia_screen_query(self, query_type: str) -> dict[str, Any]:
        if query_type == "active_window":
            info = self.inspector.get_active_window_info()
            title = info.get("title") or "(fara titlu)"
            exe = info.get("exe") or "necunoscut"
            return {
                "matched": True,
                "ok": True,
                "action": "uia_active_window",
                "window": info,
                "message": f"Fereastra activa: '{title}' ({exe}).",
            }

        tabs = self.inspector.list_browser_tabs()
        if not tabs:
            return {
                "matched": True,
                "ok": True,
                "action": "uia_list_tabs",
                "tabs": [],
                "message": "Nu am detectat tab-uri vizibile de browser prin UI Automation.",
            }
        preview = ", ".join(f"{t['index']}. {t['title'][:35]}" for t in tabs[:6])
        return {
            "matched": True,
            "ok": True,
            "action": "uia_list_tabs",
            "tabs": tabs,
            "message": f"Tab-uri deschise ({len(tabs)}): {preview}",
        }

    def _extract_uia_click_target(self, raw_text: str, norm_text: str) -> str | None:
        cleaned_norm = self._strip_polite_wrappers(norm_text)
        for pref in self.uia_click_prefixes:
            if cleaned_norm.startswith(f"{pref} "):
                target_norm = cleaned_norm[len(pref) :].strip(" ._-")
                if target_norm and target_norm != "enter":
                    raw_stripped = self._strip_raw_prefix_by_norm_trigger(raw_text, pref)
                    return raw_stripped or target_norm
        return None

    def _exec_uia_click(self, element_label: str) -> dict[str, Any]:
        if self.dry_run_dangerous:
            return {
                "matched": True,
                "ok": True,
                "action": "uia_click",
                "element_query": element_label,
                "message": f"UI Automation click pe '{element_label}' (dry-run).",
            }
        res = self.inspector.click_element_by_name(
            element_label, norm_query=normalize_text(element_label)
        )
        return {
            "matched": True,
            "ok": bool(res.get("ok")),
            "action": "uia_click",
            "element_query": element_label,
            "method": res.get("method"),
            "message": res["message"],
        }

    # -------------------- Matchers Documente, Remindere & Web --------------------

    @staticmethod
    def _phrase_matches(norm_text: str, phrase: str, allow_fuzzy: bool = False) -> bool:
        if not phrase:
            return False
        if len(phrase) <= 6 or " " not in phrase:
            return norm_text == phrase
        if phrase in norm_text:
            return True
        if allow_fuzzy and len(phrase) >= 8 and len(norm_text) >= int(len(phrase) * 0.75):
            return fuzz.partial_ratio(phrase, norm_text) >= FUZZY_PARTIAL_THRESHOLD
        return False

    def _is_cancel_shutdown(self, norm_text: str) -> bool:
        if re.search(
            r"\b(anul\w*|cancel\w*|abort\w*|nu\s+mai\s+opri\w*|stop)\b.*"
            r"\b(oprir\w*|shutdown|numaratoar\w*|monitor\w*)\b",
            norm_text,
        ):
            return True
        for p in self.power_system_phrases.get("cancel_shutdown", []):
            if self._phrase_matches(norm_text, p, allow_fuzzy=True):
                return True
        return False

    def _match_workflow(self, norm_text: str, allow_fuzzy: bool = False) -> str | None:
        for wf_id, wf in self.workflows.items():
            for p in wf["_norm_phrases"]:
                if self._phrase_matches(norm_text, p, allow_fuzzy=allow_fuzzy):
                    return wf_id
        return None

    def _match_ui_macro(self, norm_text: str, allow_fuzzy: bool = False) -> str | None:
        for m_id, macro in self.ui_macros.items():
            for p in macro["_norm_phrases"]:
                if self._phrase_matches(norm_text, p, allow_fuzzy=allow_fuzzy):
                    return m_id
        return None

    def _match_doc_hotkey(self, norm_text: str) -> str | None:
        for doc_key in ("save_as", "save_doc", "new_doc"):
            for p in self.doc_hotkeys[doc_key]["phrases"]:
                if self._phrase_matches(norm_text, p, allow_fuzzy=False):
                    return doc_key
        return None

    def _match_quick_note_prefix(self, norm_text: str) -> str | None:
        for trig in self.quick_note_triggers:
            if norm_text.startswith(f"{trig} "):
                return trig
        return None

    @staticmethod
    def _strip_raw_prefix_by_norm_trigger(raw_text: str, norm_trig: str) -> str:
        parts = [r"[^\s,\-]+" for _ in norm_trig.split()]
        pattern = r"^\s*" + r"[\s\-]+".join(parts) + r"[\s,:;\-]*"
        return re.sub(pattern, "", raw_text, count=1).strip(" .!?\"'")

    def _try_route_quick_note(self, raw_text: str, norm_text: str) -> dict[str, Any] | None:
        trig = self._match_quick_note_prefix(norm_text)
        if trig is None:
            return None
        body = self._strip_raw_prefix_by_norm_trigger(raw_text, trig)
        return self.documents.save_quick_note(body)

    def _extract_delete_doc_target(self, raw_text: str, norm_text: str) -> str | None:
        if any(p in norm_text for p in self.reminder_cancel_triggers):
            return None
        for trig in self.delete_doc_triggers:
            if norm_text.startswith(f"{trig} "):
                candidate = self._strip_raw_prefix_by_norm_trigger(raw_text, trig)
                if candidate:
                    return candidate
        return None

    def _try_route_reminder_check_only(self, norm_text: str) -> bool:
        if any(p in norm_text or norm_text == p for p in self.reminder_list_triggers):
            return True
        if any(p in norm_text or norm_text == p for p in self.reminder_cancel_triggers):
            return True
        return any(norm_text.startswith(f"{t} ") for t in self.reminder_triggers)

    def _try_route_reminder(self, raw_text: str, norm_text: str) -> dict[str, Any] | None:
        for p in self.reminder_list_triggers:
            if norm_text == p or (len(p) >= 8 and p in norm_text):
                return self.reminders.list_reminders()
        for p in self.reminder_cancel_triggers:
            if norm_text == p or (len(p) >= 8 and p in norm_text):
                return self.reminders.clear_all()
        for trig in self.reminder_triggers:
            if norm_text.startswith(f"{trig} "):
                body_norm = norm_text[len(trig) :].strip()
                return self.reminders.schedule_from_text(raw_text, norm_text, body_norm)
        return None

    def _starts_with_search_verb(self, norm_text: str) -> bool:
        return any(norm_text.startswith(f"{v} ") for v in self.search_verbs)

    def _parse_web_search(self, norm_text: str) -> tuple[str, str] | None:
        matched_verb: str | None = None
        for verb in self.search_verbs:
            if norm_text.startswith(f"{verb} "):
                matched_verb = verb
                break
        if matched_verb is None:
            return None

        remainder = norm_text[len(matched_verb) :].strip()
        if not remainder:
            return None

        chosen_engine = "google"
        query = remainder
        found_engine = False

        for eng_id, eng_cfg in self.search_engines.items():
            for trig in eng_cfg["triggers"]:
                if remainder.startswith(f"{trig} "):
                    chosen_engine = eng_id
                    query = remainder[len(trig) :].strip()
                    found_engine = True
                    break
                if remainder.endswith(f" {trig}") and (
                    " " in trig or trig in {"youtube", "github", "emag", "wikipedia", "wiki"}
                ):
                    chosen_engine = eng_id
                    query = remainder[: -len(trig)].strip()
                    found_engine = True
                    break
            if found_engine:
                break

        if not query:
            return None
        return chosen_engine, query

    def _match_standalone_web_shortcut(self, norm_text: str) -> str | None:
        for key in sorted(self.web_shortcuts.keys(), key=len, reverse=True):
            if " " in key and norm_text == key:
                return key
        return None

    def _strip_polite_wrappers(self, norm_text: str) -> str:
        s = re.sub(
            r"^(?:hey\s+jarvis\s+|jarvis\s+|te\s+rog\s+|please\s+|poti\s+sa\s+|can\s+you\s+)+",
            "",
            norm_text,
        )
        s = re.sub(
            r"\s+(?:te\s+rog|please|acum|now|pentru\s+mine|for\s+me)$",
            "",
            s,
        )
        return s.strip()

    def _extract_open_target_query(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        for verb in self.open_verbs:
            if cleaned.startswith(f"{verb} "):
                target = cleaned[len(verb) :].strip(" ._-")
                target = re.sub(
                    r"^(?:aplicati\w*|program\w*|folderul|folder|directorul|site\s+ul|pagina|app|application|the)\s+",
                    "",
                    target,
                ).strip()
                if target and target not in {"sunetul", "muzica", "ecranul", "oprirea", "tabul", "tab"}:
                    return target
        return None

    def _extract_close_target_query(self, norm_text: str) -> str | None:
        cleaned = self._strip_polite_wrappers(norm_text)
        for verb in self.close_verbs:
            if cleaned.startswith(f"{verb} "):
                target = cleaned[len(verb) :].strip(" ._-")
                target = re.sub(
                    r"^(?:aplicati\w*|program\w*|app|application|the|my)\s+", "", target
                ).strip()
                if target and target not in {
                    "calculatorul",
                    "laptopul",
                    "laptop",
                    "pc",
                    "sistemul",
                    "computer",
                    "sunetul",
                    "muzica",
                    "ecranul",
                    "oprirea",
                    "tabul",
                    "tab",
                }:
                    return target
        return None

    # -------------------- Executie Open / Close / Workflows cu Popup Focus --------------------

    def _exec_open_url(self, url: str, label: str = "URL") -> dict[str, Any]:
        method = (
            self.bridge.open_target(url, wait_focus=True, max_wait_sec=2.5)
            if not self.dry_run_dangerous
            else "dry_run"
        )
        return {
            "matched": True,
            "ok": True,
            "action": "open_url",
            "app": label,
            "target": url,
            "launch_method": method,
            "message": f"Am deschis {label} ({url}).",
        }

    def _exec_open_folder(self, folder_spec: str, label: str = "Folder") -> dict[str, Any]:
        expanded = Path(os.path.expandvars(folder_spec))
        if "jarvisnotes" in str(expanded).lower():
            expanded.mkdir(parents=True, exist_ok=True)
        method = (
            self.bridge.open_target(str(expanded), expected_exes=["explorer.exe"], wait_focus=True, max_wait_sec=2.5)
            if not self.dry_run_dangerous
            else "dry_run"
        )
        return {
            "matched": True,
            "ok": True,
            "action": "open_folder",
            "target": str(expanded),
            "launch_method": method,
            "message": f"Am deschis folderul {label} ({expanded}).",
        }

    def _exec_open_any(self, query: str) -> dict[str, Any]:
        if query in self.folder_aliases:
            return self._exec_open_folder(self.folder_aliases[query], label=query)

        if query in self.web_shortcuts:
            return self._exec_open_url(self.web_shortcuts[query], label=query)
        for ws_key, ws_url in self.web_shortcuts.items():
            if len(query) >= 5 and len(ws_key) >= 5 and fuzz.ratio(query, ws_key) >= 88.0:
                return self._exec_open_url(ws_url, label=ws_key)

        return self._exec_open_app(query)

    def _exec_close_app(self, app_query: str) -> dict[str, Any]:
        exe_name = self.process_map.get(app_query)
        if exe_name is None:
            for k, v in self.process_map.items():
                if len(app_query) >= 4 and fuzz.ratio(app_query, k) >= 85.0:
                    exe_name = v
                    break
        if exe_name is None:
            exe_name = app_query if app_query.endswith(".exe") else f"{app_query}.exe"

        if self.dry_run_dangerous:
            return {
                "matched": True,
                "ok": True,
                "action": "close_app",
                "process": exe_name,
                "target": exe_name,
                "message": f"Inchid aplicatia {exe_name} (WM_CLOSE -> fallback 3s).",
            }

        res = self.bridge.close_process(exe_name, timeout_sec=3.0)
        if not res["found"]:
            return {
                "matched": True,
                "ok": True,
                "action": "close_app",
                "process": exe_name,
                "already_closed": True,
                "message": f"{exe_name} nu rula in acest moment.",
            }
        return {
            "matched": True,
            "ok": True,
            "action": "close_app",
            "process": exe_name,
            "graceful": res["graceful"],
            "forced": res["forced"],
            "message": f"Am inchis {exe_name} (normal={res['graceful']}, fortat={res['forced']}).",
        }

    def _exec_web_search(self, engine_id: str, query: str) -> dict[str, Any]:
        eng = self.search_engines.get(
            engine_id,
            {"url_template": "https://www.google.com/search?q={query}"},
        )
        tpl = eng["url_template"]
        encoded = (
            urllib.parse.quote(query)
            if "/search/{query}" in tpl
            else urllib.parse.quote_plus(query)
        )
        url = tpl.replace("{query}", encoded)
        if not self.dry_run_dangerous:
            self.bridge.open_target(url, wait_focus=True, max_wait_sec=2.5)
        return {
            "matched": True,
            "ok": True,
            "action": "web_search",
            "engine": engine_id,
            "query": query,
            "target": url,
            "message": f"Caut '{query}' pe {engine_id.capitalize()}.",
        }

    def _exec_doc_hotkey(self, doc_key: str) -> dict[str, Any]:
        keys = list(self.doc_hotkeys[doc_key]["keys"])
        if not self.dry_run_dangerous:
            self.bridge.send_hotkey(keys)
        combo = "+".join(keys)
        return {
            "matched": True,
            "ok": True,
            "action": doc_key,
            "keys": keys,
            "message": f"Comanda document executata ({combo}).",
        }

    def _run_step_item(self, step: dict[str, Any]) -> dict[str, Any]:
        act = step.get("action") or step.get("type")
        if act == "wait":
            secs = float(step.get("seconds", 0.5))
            if not self.dry_run_dangerous:
                time.sleep(secs)
            return {"type": "wait", "seconds": secs, "message": f"Wait({secs}s)"}
        if act == "hotkey":
            keys = list(step["keys"])
            if not self.dry_run_dangerous:
                self.bridge.send_hotkey(keys)
            return {"type": "hotkey", "keys": keys, "message": f"Hotkey({'+'.join(keys)})"}
        if act == "key":
            key = str(step["key"])
            if not self.dry_run_dangerous:
                self.bridge.press_key(key)
            return {"type": "key", "key": key, "message": f"Key({key})"}
        if act == "click_ratio":
            xr, yr = float(step["x"]), float(step["y"])
            if not self.dry_run_dangerous:
                px, py = self.bridge.click_ratio(xr, yr)
                return {"type": "click_ratio", "message": f"Click({px},{py})"}
            return {"type": "click_ratio", "message": f"ClickRatio({xr:.2f},{yr:.2f})"}
        if act in {"open_url", "open_url_focus"}:
            return self._exec_open_url(step["target"], label=step["target"])
        if act == "open_folder":
            return self._exec_open_folder(step["target"], label=Path(step["target"]).name)
        if act in {"open_app", "open_app_focus"}:
            return self._exec_open_any(self.normalize_and_fix(step["target"]))
        if act == "close_app":
            return self._exec_close_app(self.normalize_and_fix(step["target"]))
        if act == "watch_shutdown":
            ok, msg = self.monitor.start_watching(
                process_name=step["process"],
                delay_seconds=self.auto_shutdown_delay,
            )
            if not ok:
                raise RuntimeError(msg)
            return {"type": "watch_shutdown", "message": msg}
        raise ValueError(f"Pas macro/workflow necunoscut: {step!r}")

    def _exec_ui_macro(self, macro_id: str) -> dict[str, Any]:
        macro = self.ui_macros[macro_id]
        executed_desc: list[str] = []

        for act_item in macro.get("actions", []):
            executed_desc.append(self._run_step_item(act_item)["message"])

        open_url = macro.get("open_url")
        wait_sec = float(macro.get("wait_seconds", 0.0))
        steps = list(macro.get("steps", []))

        if open_url:
            self._exec_open_url(open_url, label=macro_id)
            executed_desc.append(f"Open({open_url})")

        if steps:
            if wait_sec > 0 and not self.dry_run_dangerous:
                def _delayed_steps() -> None:
                    time.sleep(wait_sec)
                    for st in steps:
                        try:
                            self._run_step_item(st)
                        except Exception as exc:
                            self.log.warning("MACRO_DELAYED_STEP_ERR | macro=%s | err=%s", macro_id, exc)

                threading.Thread(target=_delayed_steps, daemon=True).start()
                executed_desc.append(f"Delayed({wait_sec}s -> {len(steps)} pas(i))")
            else:
                for st in steps:
                    executed_desc.append(self._run_step_item(st)["message"])

        return {
            "matched": True,
            "ok": True,
            "action": "ui_macro",
            "macro_id": macro_id,
            "message": f"Macro '{macro_id}': {', '.join(executed_desc)}",
        }

    def _exec_workflow(self, wf_id: str) -> dict[str, Any]:
        wf = self.workflows[wf_id]
        notes: list[str] = []
        step_details: list[dict[str, Any]] = []
        ok_all = True
        for item in wf.get("actions", []):
            try:
                step_out = self._run_step_item(item)
                step_details.append(step_out)
                notes.append(step_out["message"])
            except Exception as exc:
                ok_all = False
                notes.append(str(exc))

        return {
            "matched": True,
            "ok": ok_all,
            "action": "workflow",
            "workflow_id": wf_id,
            "steps": step_details,
            "message": f"Workflow '{wf_id}': {' | '.join(notes)}",
        }

    # -------------------- Lansator Aplicatii (laptop_apps + installed_apps.json + StartMenu/Store) --------------------

    @staticmethod
    def _score_app_entry(app_query: str, stem_norm: str) -> float:
        query_tokens = set(app_query.split())
        stem_tokens = stem_norm.split()
        if app_query == stem_norm:
            return 100.0
        if stem_norm.startswith(f"{app_query} ") or query_tokens.issubset(set(stem_tokens)):
            return 94.0
        w_score = fuzz.ratio(app_query, stem_norm)
        t_score = fuzz.token_sort_ratio(app_query, stem_norm)
        p_score = (
            fuzz.partial_ratio(app_query, stem_norm)
            if len(app_query) >= 5 and len(stem_norm) >= int(len(app_query) * 0.75)
            else 0.0
        )
        return max(w_score, t_score, p_score)

    def _find_in_installed_catalog(self, app_query: str) -> dict[str, Any] | None:
        best_item: dict[str, Any] | None = None
        best_key = (0.0, 0)
        for entry in self.installed_apps:
            stem_norm = entry["norm_name"]
            score = self._score_app_entry(app_query, stem_norm)
            if score >= 80.0:
                cand_key = (score, -len(stem_norm))
                if cand_key > best_key:
                    best_key = cand_key
                    best_item = entry
        return best_item

    def _find_in_start_menu(self, app_query: str, refresh: bool = False) -> tuple[str, Path, float] | None:
        index = self._get_start_menu_index(refresh=refresh)
        best_match: tuple[str, Path, float] | None = None
        best_key = (0.0, 0)
        for display_name, stem_norm, path in index:
            score = self._score_app_entry(app_query, stem_norm)
            if score >= 80.0:
                candidate_key = (score, -len(stem_norm))
                if candidate_key > best_key:
                    best_key = candidate_key
                    best_match = (display_name, path, score)
        return best_match

    def _find_in_apps_folder(self, app_query: str, refresh: bool = False) -> tuple[str, str, float] | None:
        index = self._get_apps_folder_index(refresh=refresh)
        best_match: tuple[str, str, float] | None = None
        best_key = (0.0, 0)
        for display_name, stem_norm, target_uri in index:
            score = self._score_app_entry(app_query, stem_norm)
            if score >= 80.0:
                candidate_key = (score, -len(stem_norm))
                if candidate_key > best_key:
                    best_key = candidate_key
                    best_match = (display_name, target_uri, score)
        return best_match

    def _resolve_laptop_app(self, app_query: str) -> dict[str, Any] | None:
        if app_query in self.laptop_apps:
            return self.laptop_apps[app_query]

        best_entry: dict[str, Any] | None = None
        best_score = 0.0
        for alias_key, entry in self.laptop_apps.items():
            score = max(fuzz.ratio(app_query, alias_key), fuzz.token_sort_ratio(app_query, alias_key))
            if score >= 84.0 and score > best_score:
                best_score = score
                best_entry = entry
        return best_entry

    def _expand_launch_candidates(self, specs: list[str], app_query: str) -> list[str]:
        resolved: list[str] = []
        for spec in specs:
            if spec.startswith("apps_folder:"):
                sub_q = normalize_text(spec.split(":", 1)[1])
                af_hit = self._find_in_apps_folder(sub_q)
                if af_hit is not None:
                    resolved.append(af_hit[1])
            elif spec.startswith("start_menu:"):
                sub_q = normalize_text(spec.split(":", 1)[1])
                sm_hit = self._find_in_start_menu(sub_q)
                if sm_hit is not None:
                    resolved.append(str(sm_hit[1]))
            elif spec.startswith("glob:"):
                found_exe = self.bridge.resolve_glob_executable(spec.split(":", 1)[1])
                if found_exe is not None:
                    resolved.append(found_exe)
            else:
                raw_bin = spec.split("|", 1)[0].strip()
                expanded_bin = os.path.expandvars(raw_bin)
                if ":\\" in expanded_bin or expanded_bin.startswith("\\"):
                    try:
                        if not os.path.exists(expanded_bin):
                            continue
                    except OSError:
                        continue
                resolved.append(spec)

        # Adaugam ca backup automat intrarea din installed_apps.json daca exista pe laptop!
        inst_hit = self._find_in_installed_catalog(app_query)
        if inst_hit is not None:
            for t in inst_hit["targets"]:
                if t not in resolved:
                    resolved.append(t)
        return resolved

    def _launch_candidates_with_focus(
        self,
        app_id: str,
        app_label: str,
        candidates: list[str],
        source: str,
        expected_proc: str | None = None,
    ) -> dict[str, Any]:
        expected_exes = [expected_proc] if expected_proc else None
        if app_id in {"powershell", "terminal"}:
            expected_exes = ["WindowsTerminal.exe", "powershell.exe", "pwsh.exe", "OpenConsole.exe"]

        if self.dry_run_dangerous:
            chosen = candidates[0]
            return {
                "matched": True,
                "ok": True,
                "action": "open_app",
                "source": source,
                "app_id": app_id,
                "app": app_label,
                "target": os.path.expandvars(chosen.split("|", 1)[0]),
                "message": f"Deschid {app_label} ({chosen.split('|', 1)[0]}).",
            }

        errors: list[str] = []
        for cand in candidates:
            try:
                launch_info = self.bridge.open_target(
                    cand,
                    expected_exes=expected_exes,
                    wait_focus=True,
                    max_wait_sec=2.5,
                )
                return {
                    "matched": True,
                    "ok": True,
                    "action": "open_app",
                    "source": source,
                    "app_id": app_id,
                    "app": app_label,
                    "target": cand,
                    "launch_method": launch_info,
                    "message": f"Am deschis {app_label}.",
                }
            except Exception as exc:
                self.log.warning("OPEN_CANDIDATE_FAILED | app=%s | cand=%r | err=%s", app_label, cand, exc)
                errors.append(f"{cand}: {exc}")

        err_detail = "; ".join(errors)
        return {
            "matched": True,
            "ok": False,
            "action": "open_app",
            "source": source,
            "app_id": app_id,
            "app": app_label,
            "error": err_detail,
            "message": f"Eroare la deschiderea {app_label}: {err_detail}",
        }

    def _exec_open_app(self, app_query: str) -> dict[str, Any]:
        # 1. Cautam in laptop_apps (actions_catalog.json)
        laptop_entry = self._resolve_laptop_app(app_query)
        if laptop_entry is not None:
            cands = self._expand_launch_candidates(laptop_entry["launch"], laptop_entry["id"])
            if cands:
                return self._launch_candidates_with_focus(
                    app_id=laptop_entry["id"],
                    app_label=laptop_entry["name"],
                    candidates=cands,
                    source="actions_catalog",
                    expected_proc=laptop_entry.get("process"),
                )

        # 2. Cautam in catalogul complet scanat de pe laptop (config/installed_apps.json)
        inst_entry = self._find_in_installed_catalog(app_query)
        if inst_entry is not None and inst_entry["targets"]:
            return self._launch_candidates_with_focus(
                app_id=inst_entry["norm_name"],
                app_label=inst_entry["name"],
                candidates=inst_entry["targets"],
                source="installed_apps",
                expected_proc=inst_entry.get("process"),
            )

        # 3. Cautare live Start Menu / shell:AppsFolder (pentru aplicatii proaspat instalate)
        sm_match = self._find_in_start_menu(app_query, refresh=True)
        if sm_match is not None:
            display_name, lnk_path, _score = sm_match
            return self._launch_candidates_with_focus(
                app_id=app_query,
                app_label=display_name,
                candidates=[str(lnk_path)],
                source="start_menu_live",
            )

        af_match = self._find_in_apps_folder(app_query, refresh=True)
        if af_match is not None:
            display_name, app_uri, _score = af_match
            return self._launch_candidates_with_focus(
                app_id=app_query,
                app_label=display_name,
                candidates=[app_uri],
                source="apps_folder_live",
            )

        return {
            "matched": True,
            "ok": False,
            "action": "open_app",
            "app": app_query,
            "message": f"Aplicatia '{app_query}' nu a fost gasita pe acest laptop.",
        }

    # -------------------- Monitorizare Proces & Shutdown --------------------

    def _extract_watch_process(self, norm_text: str) -> str | None:
        if not re.search(
            r"\b(cand|dupa|monitoriz\w*|urmarest\w*|when|after|once|watch|monitor|auto\s*shutdown)\b",
            norm_text,
        ):
            return None
        if not re.search(
            r"\b(oprest\w*|inchid\w*|sting\w*|shutdown|turn\s+off|power\s+off|monitoriz\w*|urmarest\w*|watch|monitor)\b",
            norm_text,
        ):
            return None
        if re.search(
            r"\b(peste|in)\s+\d+\s*(secunde|secunda|seconds?|minute|minut|minutes?|ore|ora|hours?)\b",
            norm_text,
        ):
            return None

        exe_match = re.search(r"\b([a-z0-9_]+\.exe)\b", norm_text)
        if exe_match:
            return exe_match.group(1)

        tokens = norm_text.split()
        for alias, exe_name in self.process_map.items():
            if re.search(rf"\b{re.escape(alias)}(?:ul|le)?\b", norm_text):
                return exe_name
            if len(alias) >= 5 and max((fuzz.ratio(alias, tok) for tok in tokens), default=0.0) >= 85.0:
                return exe_name

        stopwords = {
            "calculatorul",
            "laptopul",
            "pc",
            "sistemul",
            "computer",
            "system",
            "se",
            "ce",
            "de",
            "procesul",
            "process",
            "termina",
            "finishes",
            "ends",
            "si",
            "and",
        }
        for pattern in self._WATCH_PATTERNS:
            m = pattern.search(norm_text)
            if m and m.group(1):
                candidate = m.group(1).strip("._")
                if candidate and candidate not in stopwords and not candidate.isdigit():
                    return candidate if candidate.endswith(".exe") else f"{candidate}.exe"
        return None

    def _extract_timed_shutdown(self, norm_text: str) -> int | None:
        if not re.search(
            r"\b(calculator\w*|laptop\w*|pc|sistem\w*|computer|system|shutdown)\b", norm_text
        ):
            return None
        if "jumatate de ora" in norm_text or "half an hour" in norm_text:
            return 1800
        if "intr o ora" in norm_text or "peste o ora" in norm_text or "in an hour" in norm_text:
            return 3600

        m = self._TIMED_SHUTDOWN_RE.search(norm_text)
        if not m:
            return None

        raw_val, raw_unit = m.group(1), m.group(2)
        if raw_val in {"jumatate", "half"}:
            return 1800
        amount = 1 if raw_val in {"o", "un", "one"} else int(raw_val)
        unit = (raw_unit or "secunde").lower()
        if unit.startswith("min"):
            return amount * 60
        if unit.startswith(("or", "hour", "hr")):
            return amount * 3600
        return amount

    def _exec_cancel_shutdown(self) -> dict[str, Any]:
        stopped_watcher = self.monitor.stop()
        rc = 1116 if self.dry_run_dangerous else self.bridge.cancel_shutdown()
        parts: list[str] = []
        if stopped_watcher:
            parts.append("Monitorizarea auto-shutdown a fost oprita")
        if rc == 0:
            parts.append("oprirea Windows a fost anulata")
        elif not stopped_watcher:
            parts.append(f"niciun shutdown activ in curs (cod {rc})")
        msg = "; ".join(parts).capitalize() + "."
        return {
            "matched": True,
            "ok": True,
            "action": "cancel_shutdown",
            "stopped_watcher": stopped_watcher,
            "return_code": rc,
            "message": msg,
        }
