"""Scaneaza toate aplicatiile instalate pe Windows 11 (Start Menu, shell:AppsFolder, Registry Uninstall)
si salveaza catalogul complet in config/installed_apps.json."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
import winreg
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

CREATE_NO_WINDOW = 0x08000000

_IGNORE_KEYWORDS = (
    "uninstall",
    "dezinstalare",
    "redistributable",
    "runtime",
    "sdk",
    "driver",
    "update for",
    "security update",
    "hotfix",
    "language pack",
    "host pack",
    "readme",
    "manual",
    "documentation",
    "license",
)

_RO_MAP = str.maketrans(
    {"ă": "a", "â": "a", "î": "i", "ș": "s", "ş": "s", "ț": "t", "ţ": "t"}
)


def _norm_key(name: str) -> str:
    low = name.lower().translate(_RO_MAP)
    dec = "".join(ch for ch in unicodedata.normalize("NFKD", low) if not unicodedata.combining(ch))
    # Eliminam sufixe de versiune uzuale ex: 'Blender 5.3' pastreaza si 'blender 5.3' dar curatam paranteze '(64-bit)'
    dec = re.sub(r"\((?:x64|x86|64-bit|32-bit|user)\)", " ", dec)
    dec = dec.replace("-", " ")
    dec = re.sub(r"[^a-z0-9._\s]", " ", dec)
    return " ".join(tok.strip("._") for tok in dec.split() if tok.strip("._"))


def _is_noise_entry(name: str) -> bool:
    low = name.lower().strip()
    if len(low) < 2:
        return True
    if low.startswith(("microsoft visual c++", "windows software development kit", "kb")):
        return True
    return any(bad in low for bad in _IGNORE_KEYWORDS)


def scan_start_menu_shortcuts() -> list[dict[str, Any]]:
    roots: list[Path] = []
    for env_var, rel in (
        ("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
        ("ProgramData", r"Microsoft\Windows\Start Menu\Programs"),
        ("USERPROFILE", "Desktop"),
        ("PUBLIC", "Desktop"),
    ):
        base = os.environ.get(env_var)
        if base:
            roots.append(Path(base) / rel)

    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue

        for dirpath, _dirs, files in os.walk(str(root), onerror=lambda _e: None):
            for fname in files:
                if not fname.lower().endswith((".lnk", ".appref-ms", ".url")):
                    continue
                stem = os.path.splitext(fname)[0].strip()
                if _is_noise_entry(stem):
                    continue
                full_p = str(Path(dirpath) / fname)
                if full_p.lower() in seen_paths:
                    continue
                seen_paths.add(full_p.lower())
                items.append(
                    {
                        "name": stem,
                        "norm_name": _norm_key(stem),
                        "target": full_p,
                        "process": None,
                        "source": "start_menu",
                    }
                )
    return items


def scan_shell_apps_folder() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
            check=False,
        )
        raw = proc.stdout.strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        for row in parsed:
            name = str(row.get("Name") or "").strip()
            app_id = str(row.get("AppID") or "").strip()
            if not name or not app_id or _is_noise_entry(name):
                continue
            proc_exe = Path(app_id).name if app_id.lower().endswith(".exe") else None
            items.append(
                {
                    "name": name,
                    "norm_name": _norm_key(name),
                    "target": f"shell:AppsFolder\\{app_id}",
                    "process": proc_exe,
                    "source": "apps_folder",
                }
            )
    except Exception:
        pass
    return items


def _clean_exe_from_icon_or_location(display_icon: str, install_loc: str, app_name: str) -> str | None:
    if display_icon:
        # Ex: '"C:\Program Files\App\app.exe",0' -> 'C:\Program Files\App\app.exe'
        cleaned = display_icon.split(",")[0].strip().strip('"')
        expanded = os.path.expandvars(cleaned)
        if expanded.lower().endswith(".exe") and "unins" not in expanded.lower():
            try:
                if os.path.isfile(expanded):
                    return expanded
            except OSError:
                pass

    if install_loc:
        loc_expanded = os.path.expandvars(install_loc.strip().strip('"'))
        try:
            loc_path = Path(loc_expanded)
            if loc_path.is_dir():
                exes = [
                    p
                    for p in loc_path.glob("*.exe")
                    if not any(bad in p.name.lower() for bad in ("unins", "crash", "update", "helper"))
                ]
                if len(exes) == 1:
                    return str(exes[0])
                norm_app = _norm_key(app_name)
                for p in exes:
                    if _norm_key(p.stem) in norm_app or norm_app in _norm_key(p.stem):
                        return str(p)
        except OSError:
            pass
    return None


def scan_registry_uninstall() -> list[dict[str, Any]]:
    reg_roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    items: list[dict[str, Any]] = []

    for hive, subkey_path in reg_roots:
        try:
            with winreg.OpenKey(hive, subkey_path) as root_key:
                num_subkeys, _, _ = winreg.QueryInfoKey(root_key)
                for idx in range(num_subkeys):
                    try:
                        sub_name = winreg.EnumKey(root_key, idx)
                        with winreg.OpenKey(root_key, sub_name) as app_key:
                            sys_comp = 0
                            try:
                                sys_comp, _ = winreg.QueryValueEx(app_key, "SystemComponent")
                            except OSError:
                                pass
                            if sys_comp == 1:
                                continue

                            display_name = ""
                            try:
                                display_name = str(winreg.QueryValueEx(app_key, "DisplayName")[0]).strip()
                            except OSError:
                                continue
                            if not display_name or _is_noise_entry(display_name):
                                continue

                            display_icon = ""
                            install_loc = ""
                            try:
                                display_icon = str(winreg.QueryValueEx(app_key, "DisplayIcon")[0])
                            except OSError:
                                pass
                            try:
                                install_loc = str(winreg.QueryValueEx(app_key, "InstallLocation")[0])
                            except OSError:
                                pass

                            exe_path = _clean_exe_from_icon_or_location(display_icon, install_loc, display_name)
                            if not exe_path:
                                continue

                            items.append(
                                {
                                    "name": display_name,
                                    "norm_name": _norm_key(display_name),
                                    "target": exe_path,
                                    "process": Path(exe_path).name,
                                    "source": "registry",
                                }
                            )
                    except OSError:
                        continue
        except OSError:
            continue

    return items


def build_installed_apps_catalog() -> dict[str, Any]:
    # Ordinea de prioritate la deduplicare: Start Menu (.lnk) -> Registry (.exe direct, ne da si process!) -> AppsFolder (Store)
    sm_items = scan_start_menu_shortcuts()
    af_items = scan_shell_apps_folder()
    reg_items = scan_registry_uninstall()

    merged: dict[str, dict[str, Any]] = {}

    for entry in sm_items + af_items + reg_items:
        nkey = entry["norm_name"]
        if not nkey:
            continue
        if nkey not in merged:
            merged[nkey] = {
                "name": entry["name"],
                "norm_name": nkey,
                "targets": [entry["target"]],
                "process": entry["process"],
                "sources": [entry["source"]],
            }
        else:
            cur = merged[nkey]
            if entry["target"] not in cur["targets"]:
                cur["targets"].append(entry["target"])
            if not cur["process"] and entry["process"]:
                cur["process"] = entry["process"]
            if entry["source"] not in cur["sources"]:
                cur["sources"].append(entry["source"])

    apps_sorted = sorted(merged.values(), key=lambda x: x["norm_name"])
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "counts": {
            "total_unique": len(apps_sorted),
            "start_menu": len(sm_items),
            "apps_folder": len(af_items),
            "registry": len(reg_items),
        },
        "apps": apps_sorted,
    }


def main() -> int:
    catalog = build_installed_apps_catalog()
    out_path = PROJECT_ROOT / "config" / "installed_apps.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8")
    c = catalog["counts"]
    print(
        f"[OK] Salvat {out_path} -> {c['total_unique']} aplicatii unice "
        f"(StartMenu={c['start_menu']}, AppsFolder={c['apps_folder']}, Registry={c['registry']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
