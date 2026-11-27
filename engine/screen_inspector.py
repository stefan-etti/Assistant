"""Lightweight Windows UI Automation inspector (0 MB VRAM, lazy COM init for low idle RAM)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from rapidfuzz import fuzz

from .logger import get_assistant_logger


def _normalize_ui_label(text: str) -> str:
    return " ".join(text.strip().lower().split())


class ScreenInspector:
    """Citeste fereastra activa, tab-urile din browser si da click pe controale UI dupa nume."""

    _CLICKABLE_CONTROL_TYPES = {
        "ButtonControl",
        "HyperlinkControl",
        "MenuItemControl",
        "TabItemControl",
        "ListItemControl",
        "CheckBoxControl",
        "RadioButtonControl",
        "SplitButtonControl",
        "EditControl",
        "TextControl",
    }

    def __init__(self, bridge=None) -> None:
        self.bridge = bridge
        self.log = get_assistant_logger()
        self._user32 = ctypes.windll.user32
        self._user32.GetForegroundWindow.argtypes = []
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self._user32.GetWindowTextLengthW.restype = ctypes.c_int
        self._user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetWindowTextW.restype = ctypes.c_int
        self._user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetClassNameW.restype = ctypes.c_int
        self._user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    def get_window_title(self, hwnd: int | None) -> str:
        if not hwnd:
            return ""
        length = int(self._user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        self._user32.GetWindowTextW(hwnd, buf, length + 2)
        return buf.value.strip()

    def get_window_class(self, hwnd: int | None) -> str:
        if not hwnd:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(hwnd, buf, 256)
        return buf.value.strip()

    def get_active_window_info(self) -> dict[str, Any]:
        """Returneaza rapid (fara COM) titlul, clasa si PID-ul ferestrei active."""
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return {"hwnd": 0, "pid": 0, "title": "", "class_name": "", "exe": ""}

        pid_dw = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
        pid = int(pid_dw.value)
        title = self.get_window_title(hwnd)
        cls_name = self.get_window_class(hwnd)
        exe_name = self.bridge.get_exe_name_by_pid(pid) if self.bridge is not None else ""
        return {
            "hwnd": int(hwnd),
            "pid": pid,
            "title": title,
            "class_name": cls_name,
            "exe": exe_name,
        }

    def list_browser_tabs(self, browser_exe: str | None = None, max_nodes: int = 450) -> list[dict[str, Any]]:
        """Extrage lista tab-urilor vizibile (TabItemControl) din fereastra browserului prin UI Automation."""
        import uiautomation as auto

        target_hwnd: int | None = None
        if self.bridge is not None:
            if browser_exe:
                target_hwnd = self.bridge.find_main_window_for_processes([browser_exe])
            else:
                target_hwnd = self.bridge.find_main_window_for_processes(
                    ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe"]
                )

        with auto.UIAutomationInitializerInThread():
            root_ctrl = (
                auto.ControlFromHandle(target_hwnd)
                if target_hwnd
                else auto.GetForegroundControl()
            )
            if not root_ctrl:
                return []

            tabs: list[dict[str, Any]] = []
            visited = 0
            for ctrl, _depth in auto.WalkControl(root_ctrl, includeTop=False, maxDepth=8):
                visited += 1
                if visited > max_nodes:
                    break
                try:
                    if ctrl.ControlTypeName == "TabItemControl":
                        name = (ctrl.Name or "").strip()
                        if name:
                            tabs.append({"index": len(tabs) + 1, "title": name})
                except Exception:
                    continue
            return tabs

    def click_element_by_name(
        self,
        target_name: str,
        norm_query: str | None = None,
        max_nodes: int = 500,
    ) -> dict[str, Any]:
        """Cauta in fereastra activa un buton/link/tab dupa nume (fuzzy >= 80) si executa click/invoke."""
        query = _normalize_ui_label(norm_query or target_name)
        if not query:
            return {"ok": False, "message": "Numele elementului UI este gol."}

        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            fg_ctrl = auto.GetForegroundControl()
            if not fg_ctrl:
                return {"ok": False, "message": "Nu exista nicio fereastra activa pentru inspectie UI."}

            win_title = (fg_ctrl.Name or "").strip()
            best_ctrl = None
            best_name = ""
            best_score = 0.0
            visited = 0

            for ctrl, _depth in auto.WalkControl(fg_ctrl, includeTop=False, maxDepth=9):
                visited += 1
                if visited > max_nodes:
                    break
                try:
                    ctype = ctrl.ControlTypeName
                    if ctype not in self._CLICKABLE_CONTROL_TYPES:
                        continue
                    raw_name = (ctrl.Name or "").strip()
                    if not raw_name:
                        continue
                    norm_name = _normalize_ui_label(raw_name)

                    if query == norm_name:
                        score = 100.0
                    elif query in norm_name and len(query) >= 3:
                        score = 92.0
                    else:
                        score = max(
                            fuzz.ratio(query, norm_name),
                            fuzz.partial_ratio(query, norm_name)
                            if len(query) >= 4 and len(norm_name) >= int(len(query) * 0.75)
                            else 0.0,
                        )

                    # Preferam controale interactive directe (Button/Hyperlink/TabItem) la egalitate
                    if ctype in {"ButtonControl", "HyperlinkControl", "MenuItemControl", "TabItemControl"}:
                        score += 1.5

                    if score >= 81.0 and score > best_score:
                        best_score = score
                        best_ctrl = ctrl
                        best_name = raw_name
                        if score >= 100.0:
                            break
                except Exception:
                    continue

            if best_ctrl is None:
                return {
                    "ok": False,
                    "window": win_title,
                    "message": f"Nu am gasit elementul '{target_name}' in fereastra '{win_title or 'activa'}'.",
                }

            # 1. Incercam InvokePattern (nativ, fara a misca macar cursorul daca suporta Invoke!)
            try:
                inv = best_ctrl.GetInvokePattern()
                if inv:
                    inv.Invoke()
                    return {
                        "ok": True,
                        "element": best_name,
                        "window": win_title,
                        "method": "InvokePattern",
                        "message": f"Am apasat pe '{best_name}'.",
                    }
            except Exception:
                pass

            # 2. Incercam SelectionItemPattern (pentru TabItemControl / ListItemControl)
            try:
                sel = best_ctrl.GetSelectionItemPattern()
                if sel:
                    sel.Select()
                    return {
                        "ok": True,
                        "element": best_name,
                        "window": win_title,
                        "method": "SelectionItemPattern",
                        "message": f"Am selectat '{best_name}'.",
                    }
            except Exception:
                pass

            # 3. Fallback click in centrul BoundingRectangle-ului real al controlului
            try:
                best_ctrl.Click(simulateMove=False)
                return {
                    "ok": True,
                    "element": best_name,
                    "window": win_title,
                    "method": "BoundingRectClick",
                    "message": f"Am dat click pe '{best_name}'.",
                }
            except Exception as exc:
                self.log.warning("UIA_CLICK_FAILED | element=%r | error=%s", best_name, exc)
                return {
                    "ok": False,
                    "element": best_name,
                    "window": win_title,
                    "message": f"Am gasit '{best_name}', dar click-ul a esuat: {exc}",
                }
