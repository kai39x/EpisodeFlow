"""
EpisodeFlow - window
Starts a small local server (only reachable from this PC) and shows it in a window:
 - a real app window (pywebview) when available, e.g. in EpisodeFlow.exe: drag & drop works there
 - otherwise an Edge app window, so it still runs with nothing extra installed

    pyw episodeflow_gui.py "D:\\Anime"            a show folder, or a folder of show folders
    pyw episodeflow_gui.py                       opens empty, choose a folder inside
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import struct
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import episodeflow as ef

HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLE = getattr(sys, "_MEIPASS", HERE)          # where PyInstaller unpacks the UI file
UI_FILE = os.path.join(BUNDLE, "episodeflow_ui.html")
LOG_FILE = os.path.join(ef.DATA_DIR, "episodeflow_error.log")
WEBVIEW = {"window": None}                         # set when running in the pywebview window
TOKEN = secrets.token_urlsafe(16)


# ======================================================================
# State
# ======================================================================
class Show:
    def __init__(self, sid: int, folder: str, only=None):
        self.id, self.folder, self.only = sid, folder, only
        self.name = os.path.basename(os.path.normpath(folder))
        self.analysis_lock = threading.Lock()
        self.plan: ef.ShowPlan | None = None
        self.status, self.error = "waiting", ""


class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.root, self.shows, self.busy, self.message = "", [], False, ""
        self.last_beat, self.seen_beat = time.time(), False
        self.generation = 0                 # goes up every time a folder is opened

    def open(self, paths: list[str]):
        paths = [p for p in paths if p]
        if not paths:
            return ef.EFError("err_choose", "Choose a folder first.")
        dirs = [p for p in paths if os.path.isdir(p)]
        files = [p for p in paths if os.path.isfile(p)]
        shows = []
        if files and not dirs:      # files picked in Explorer: just those files
            folder = os.path.dirname(os.path.abspath(files[0]))
            shows.append((folder, [os.path.basename(f) for f in files]))
        for d in dirs:
            shows += [(f, None) for f in ef.find_show_folders(d)]
        if not shows:
            missing = [p for p in paths if not os.path.exists(p)]
            if missing:
                return ef.EFError("err_no_folder", f"This folder doesn't exist: {missing[0]}", name=missing[0])
            return ef.EFError("err_no_episodes", "No episodes found here, or in the folders inside it.")
        with self.lock:
            self.root = paths[0] if len(paths) == 1 else f"{len(paths)} items"
            self.shows = [Show(i, f, only) for i, (f, only) in enumerate(shows)]
            self.busy = True
            self.generation += 1
            gen = self.generation
        threading.Thread(target=self._analyze_all, args=(list(self.shows), gen), daemon=True).start()
        return None

    def _analyze_all(self, shows: list, gen: int):
        for show in shows:
            if self.generation != gen:      # another folder was opened meanwhile: stop, it has its own run
                return
            self.analyze(show)
        with self.lock:
            if self.generation == gen:
                self.busy = False

    def analyze(self, show: Show):
        with show.analysis_lock:
            self._analyze(show)

    def _analyze(self, show: Show):
        with self.lock:
            show.status, show.error = "analyzing", ""
        try:
            plan = ef.analyze(show.folder, show.only)
            status = ef.plan_status(plan)
            base = os.path.basename(os.path.normpath(show.folder))
            # "Season 2" inside "Frieren": show it as "Frieren · Season 2", so the seasons can be told apart
            name = plan.show
            if ef.is_specials_folder(show.folder) or not ef.folder_words(base):
                name = f"{plan.show} · {base}"
            with self.lock:
                show.plan, show.status, show.name = plan, status, name
        except Exception as e:
            log_error()
            with self.lock:
                show.status, show.error = "error", str(e)

    def get(self, sid) -> Show:
        for s in self.shows:
            if s.id == int(sid):
                return s
        raise KeyError("That show isn't open any more. Reload the folder.")


STATE = State()


# ======================================================================
# JSON views
# ======================================================================
def show_summary(s: Show) -> dict:
    ready = s.plan and s.status not in ("analyzing", "error")
    count = len(ef.plan_pairs(s.plan)) if ready else 0
    # episodes that are out on AniList, after the last one you have
    new = sum(len(x["new"]) for x in ef.missing_episodes(s.plan)) if ready else 0
    return {"id": s.id, "name": s.name, "status": s.status, "renames": count, "new": new, "error": s.error}


def row_view(plan: ef.ShowPlan, i: int, r: ef.Result) -> dict:
    target = ef.target_name(plan, r)
    if r.skipped or r.episode is None:
        mark = "skip"
    elif r.conflict:
        mark = "conflict"
    elif target == r.original:
        mark = "same"
    elif r.confidence != "high":
        mark = "review"
    else:
        mark = "ok"
    notes = [list(n) for n in r.note_keys]
    if r.conflict:
        notes.append(["same_number", {}])
    if r.skipped:
        notes = [["skipped", {}]]
    elif r.episode is None:
        notes = [["no_number", {}]]
    if mark in ("ok", "same"):   # on fine rows only show what you did yourself
        notes = [n for n in notes if n[0] in ("edited", "shifted", "kept_both")]
    subs = [s for s, _ in ef.matching_subs(plan.folder, r.original, plan.all_files)] if target else []
    return {"row": i, "original": r.original, "target": target, "mark": mark, "notes": notes,
            "info": r.info_keys, "season": r.season, "episode": r.episode, "episode_end": r.episode_end, "raw": r.raw_episode,
            "part": r.part, "special": r.special, "subs": subs, "suffix": r.suffix}


def show_cover(plan: ef.ShowPlan | None) -> str | None:
    if plan is None:
        return None
    if plan.series:
        return plan.series.get("poster")
    return plan.lookup.cover() if plan.lookup and plan.lookup._done else None


def show_detail(s: Show) -> dict:
    base = show_summary(s)
    plan = s.plan
    if not plan:
        return base
    ef.mark_conflicts(plan.results)
    rows = [row_view(plan, i, r) for i, r in enumerate(plan.ordered)]
    lookup = plan.lookup
    anilist = None
    if lookup and lookup._done:
        anilist = {"status": lookup.status_key, "matched": bool(lookup.labels),
                   "chain": [{"season": e["season"], "part": e["part"], "episodes": e["episodes"],
                              "aired": e.get("aired"), "title": e["title"]} for e in (lookup.labels or [])]}
    specials = sorted(r.episode for r in plan.results if r.special and r.episode and not r.skipped)
    base.update({
        "status": ef.plan_status(plan),
        "folder": plan.folder, "anilist": anilist, "rows": rows,
        "provider": plan.provider, "tv_available": bool(plan.series), "cover": show_cover(plan),
        "seasons": ef.missing_episodes(plan), "specials": specials,
        "counts": {k: sum(1 for r in rows if r["mark"] == k) for k in ("ok", "review", "conflict", "skip", "same")},
        "renames": len(ef.plan_pairs(plan)), "can_undo": ef.can_undo(plan.folder),
        "duplicates": ef.duplicate_groups(plan), "has_icon": has_folder_icon(plan.folder),
        "storage": ef.storage_summary(plan),
    })
    return base


# Look and language, kept in settings.json so they survive restarts (the window's own
# storage changes with the port every run).
UI_CHOICES = {"theme": ("system", "light", "dark", "oled", "aurora"),
              "accent": ("blue", "violet", "teal", "rose", "mono"),
              "glass": ("on", "off"), "lang": ("en", "ar")}


def ui_prefs() -> dict:
    saved = ef.load_settings().get("ui")
    if not isinstance(saved, dict):
        return {}
    return {k: saved[k] for k, ok in UI_CHOICES.items() if saved.get(k) in ok}


def save_ui_prefs(change: dict) -> dict:
    ui = ui_prefs()
    ui.update({k: change[k] for k, ok in UI_CHOICES.items() if change.get(k) in ok})
    data = ef.load_settings()
    data["ui"] = ui
    ef.save_settings(data)
    return ui


def settings_view() -> dict:
    s = ef.load_settings()
    return {"template": ef.TEMPLATE, "presets": ef.PRESET_TEMPLATES, "default": ef.DEFAULT_TEMPLATE,
            "data_dir": ef.DATA_DIR, "mode": app_mode(), "shortcuts": shortcuts_state(s),
            "folders": ef.ORGANIZE, "version": ef.VERSION, "repo": ef.REPO_URL}


def storage_view() -> dict:
    shows = []
    with STATE.lock:
        for s in STATE.shows:
            if s.plan:
                shows.append({"id": s.id, "name": s.name, **ef.storage_summary(s.plan)})
    biggest = sorted(((f["name"], f["bytes"], sh["name"], sh["id"]) for sh in shows for f in sh["largest"]), key=lambda x: -x[1])[:10]
    return {"shows": sorted(shows, key=lambda x: -x["total"]), "total": sum(s["total"] for s in shows),
            "biggest": [{"name": n, "bytes": b, "show": sn, "id": i} for n, b, sn, i in biggest]}


def state_view() -> dict:
    with STATE.lock:
        return {"root": STATE.root, "busy": STATE.busy, "message": STATE.message, "mode": app_mode(),
                "shortcuts": shortcuts_state(ef.load_settings()),
                "shows": [show_summary(s) for s in STATE.shows]}


# ======================================================================
# Actions
# ======================================================================
def act(path: str, data: dict):
    STATE.message = ""
    if path == "/api/open":
        err = STATE.open([data.get("path", "").strip().strip('"')])
        if err:
            raise err
        return state_view()
    if path == "/api/browse":
        return {"path": browse_folder()}
    if path == "/api/reload":
        if not STATE.root or not STATE.shows:
            raise ef.EFError("err_choose", "Choose a folder first.")
        paths = [STATE.root] if os.path.exists(STATE.root) else [s.folder for s in STATE.shows]
        err = STATE.open(paths)
        if err:
            raise err
        return state_view()
    if path == "/api/apply_ready":
        done, failed, total = [], [], 0
        for s in list(STATE.shows):
            if s.plan and ef.plan_status(s.plan) == "ready":
                try:
                    total += ef.apply_plan(s.plan)
                    done.append(s.name)
                except Exception as e:
                    if not isinstance(e, ef.EFError):
                        log_error()
                    failed.append(s.name)
                STATE.analyze(s)
        return {**state_view(), "renamed": total, "renamed_shows": done, "failed_shows": failed}
    if path == "/api/undo_entry":
        n = ef.undo_entry(int(data["entry"]))
        for s in list(STATE.shows):
            if ef._same_folder(s.folder, data.get("folder", "")):
                STATE.analyze(s)
        return {"restored": n, "history": ef.load_history()[::-1], **state_view()}
    if path == "/api/icons_done":
        folders = [s.folder for s in STATE.shows if int(s.id) in {int(x) for x in data.get("ids", [])}]
        refresh_explorer(folders)
        log_note(f"icons for all: {len(folders)} folders refreshed")
        return state_view()
    if path == "/api/shortcuts":
        want = "yes" if data.get("on") else "no"
        if want == "yes":
            portable_shortcuts("create")
        elif data.get("remove"):
            portable_shortcuts("remove")
        s = ef.load_settings()
        s["shortcuts"] = want
        ef.save_settings(s)
        return settings_view()
    if path == "/api/remove_app":
        remove_from_pc()
        return {"ok": True}
    if path == "/api/open_url":
        url = str(data.get("url", ""))
        if (url in (ef.REPO_URL, "https://www.tvmaze.com/") or
                url.startswith(("https://anilist.co", "https://github.com/", "https://www.tvmaze.com/shows/"))):
            webbrowser.open(url)
        return {}
    if path == "/api/open_data":
        if os.name == "nt":
            os.startfile(ef.DATA_DIR)
        return {"data_dir": ef.DATA_DIR}
    if path == "/api/folders":
        ef.set_organize(bool(data.get("on")))
        for s in list(STATE.shows):          # new targets -> new statuses
            if s.plan:
                s.status = ef.plan_status(s.plan)
        return {**settings_view(), **state_view()}
    if path == "/api/settings":
        ef.set_template(str(data.get("template", "")))
        for s in list(STATE.shows):          # new names -> new statuses
            if s.plan:
                s.status = ef.plan_status(s.plan)
        return {**settings_view(), **state_view()}

    s = STATE.get(data["id"])
    plan = s.plan
    if path in ("/api/tv_search", "/api/provider"):
        if not ef._same_folder(s.folder, data["folder"]):
            raise ef.EFError("err_choose", "Choose a folder first.")
        if path == "/api/tv_search":
            try:
                return {"choices": ef.tvmaze.search(str(data["query"]).strip()[:200])}
            except (OSError, ValueError):
                raise ef.EFError("tv_offline", "TVmaze is unavailable. Try again later.")
        if data["source"] == "tv":
            if int(data["tv_id"]) < 1:
                raise ValueError("Invalid TVmaze ID")
            choice = {"source": "tv", "id": int(data["tv_id"]), "name": str(data["name"])[:200],
                      "titles": data.get("titles") is True}
        elif data["source"] == "anime":
            choice = {"source": "anime"}
        else:
            raise ValueError("Unknown source")
        ef.set_folder_provider(s.folder, choice)
        for opened in list(STATE.shows):
            if opened is s or (opened.plan and opened.plan.provider != ef.folder_provider(opened.folder)):
                STATE.analyze(opened)
        return {"show": show_detail(s)}
    if path == "/api/edit":
        r = plan.ordered[int(data["row"])]
        if data.get("skip"):
            ef.edit_result(r, None, None, skip=True)
        else:
            ef.edit_result(r, int(data["season"]), int(data["episode"]))
    elif path == "/api/shift":
        ef.shift_part(plan.ordered[int(data["row"])], int(data["offset"]), plan.results)
    elif path == "/api/apply":
        n = ef.apply_plan(plan)
        STATE.analyze(s)
        return {"renamed": n, "show": show_detail(s)}
    elif path == "/api/undo":
        n = ef.undo(s.folder)
        STATE.analyze(s)
        return {"restored": n, "show": show_detail(s)}
    elif path == "/api/reanalyze":
        STATE.analyze(s)
    elif path == "/api/keep_both":
        ef.keep_both(plan, [int(x) for x in data["rows"]])
    elif path == "/api/recycle":
        n = ef.recycle_files(plan, [int(x) for x in data["rows"]])
        STATE.analyze(s)
        return {"recycled": n, "show": show_detail(s)}
    elif path == "/api/icon":
        import base64
        pngs = {int(k): base64.b64decode(v) for k, v in (data.get("pngs") or {}).items()}
        if not pngs or not all(p[:8] == b"\x89PNG\r\n\x1a\n" for p in pngs.values()):
            raise ef.EFError("err_icon_failed", "Couldn't make the icon from the poster.")
        try:
            # in "all folders" mode Explorer is refreshed once at the end instead of after every icon
            set_folder_icon(plan.folder, pngs, refresh=not data.get("batch"))
        except Exception as e:
            log_note(f"icon failed: {plan.folder}: {e!r}")
            raise
    elif path == "/api/icon_remove":
        remove_folder_icon(plan.folder)
    s.status = ef.plan_status(plan) if s.plan else s.status
    return {"show": show_detail(s)}


def browse_folder() -> str:
    """Folder picker: the app window's own dialog, or Windows' via PowerShell."""
    win = WEBVIEW["window"]
    if win is not None:
        try:
            import webview
            kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
            picked = win.create_file_dialog(kind)
            return picked[0] if picked else ""
        except Exception:
            log_error()
    if os.name != "nt":
        return ""
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$f=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
        "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
        "$d.Description='Choose an anime folder, or a folder that has anime folders inside';"
        "if($d.ShowDialog($f) -eq 'OK'){$d.SelectedPath}"
    )
    out = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script],
                         capture_output=True, text=True, encoding="utf-8",
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


# ======================================================================
# Portable app: shortcuts and removing the program
# ======================================================================
UNINSTALLER = "Uninstall EpisodeFlow.exe"      # written next to the exe by the installer


def app_mode() -> str:
    """'installed' (from EpisodeFlow-Setup.exe), 'portable' (EpisodeFlow.exe on its own)
    or 'dev' (running the .py files)."""
    if not getattr(sys, "frozen", False):
        return "dev"
    if os.path.exists(os.path.join(os.path.dirname(sys.executable), UNINSTALLER)):
        return "installed"
    return "portable"


def shortcuts_state(settings: dict) -> str:
    """'yes' / 'no' / '' (not asked yet). The installer makes the shortcuts itself, so there
    the answer is whether they're there."""
    if app_mode() == "installed":
        sendto = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "SendTo", "EpisodeFlow.lnk")
        return "yes" if os.path.exists(sendto) else "no"
    return settings.get("shortcuts", "")


_SHORTCUT_PS = r"""
$ws = New-Object -ComObject WScript.Shell
foreach ($d in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('SendTo'))) {
  $p = Join-Path $d 'EpisodeFlow.lnk'
  if ($env:EPF_MODE -eq 'remove') { if (Test-Path $p) { Remove-Item $p -Force }; continue }
  if ($env:EPF_MODE -eq 'fix' -and -not (Test-Path $p)) { continue }
  $s = $ws.CreateShortcut($p)
  if ($s.TargetPath -ne $env:EPF_EXE) {
    $s.TargetPath = $env:EPF_EXE; $s.WorkingDirectory = (Split-Path $env:EPF_EXE); $s.IconLocation = "$($env:EPF_EXE),0"; $s.Save()
  }
}
"""


def portable_shortcuts(mode: str):
    """mode: 'create' (Desktop + Send To), 'fix' (point existing ones at this exe), 'remove'."""
    if os.name != "nt" or app_mode() not in ("portable", "installed"):
        return
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _SHORTCUT_PS],
                   env={**os.environ, "EPF_MODE": mode, "EPF_EXE": sys.executable},
                   capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def remove_from_pc():
    """Remove the shortcuts, the data folder and the exe itself once the window has closed.
    Anime files are never touched."""
    mode = app_mode()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    if mode == "installed":
        # the uninstaller asks the questions (and whether to keep your history), then removes everything
        subprocess.Popen([os.path.join(os.path.dirname(sys.executable), UNINSTALLER)], close_fds=True)
    elif mode == "portable":
        portable_shortcuts("remove")
        # Delete only EpisodeFlow's own files by name, then the data folder if nothing else is in it.
        # Never a whole folder by path: if the data folder ever pointed somewhere else, nothing else is lost.
        data = ef.DATA_DIR
        steps = ["ping -n 6 127.0.0.1 >nul", f'del /f /q "{sys.executable}"']
        steps += [f'del /f /q "{os.path.join(data, f)}"' for f in ef.DATA_FILES]
        steps += [f'rmdir /s /q "{os.path.join(data, d)}"' for d in ef.DATA_DIRS]
        steps.append(f'rmdir "{data}"')                  # no /s: only removed when empty
        subprocess.Popen(["cmd", "/c", " & ".join(s + " 2>nul" for s in steps)], creationflags=flags, close_fds=True)
    else:
        raise ef.EFError("err_remove_dev", "Running from the source files: just delete the folder.")
    log_note(f"remove requested ({mode})")
    threading.Thread(target=_close_soon, daemon=True).start()


def _close_soon():
    time.sleep(0.8)
    win = WEBVIEW["window"]
    try:
        if win is not None:
            win.destroy()
    except Exception:
        pass
    if SERVER:
        SERVER.shutdown()


# ======================================================================
# Folder icon (show cover -> EpisodeFlow.ico + desktop.ini)
# The window shrinks the picture to 256/48/32/16 px PNGs; here we only write files.
# ======================================================================
ICON_PREFIX = "EpisodeFlow"   # icon files: EpisodeFlow-<time>.ico (a new name each time beats Explorer's icon cache)
_COVER_CACHE: dict[str, tuple[bytes, str]] = {}


def download_cover(url: str) -> tuple[bytes, str]:
    if url in _COVER_CACHE:
        return _COVER_CACHE[url]
    last = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ef.USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data, ctype = resp.read(), resp.headers.get("Content-Type", "image/jpeg")
            _COVER_CACHE[url] = (data, ctype)
            return data, ctype
        except Exception as e:
            last = e
            if attempt == 0:
                time.sleep(1)
    log_note(f"cover download failed for {url}: {last!r}")
    raise ef.EFError("err_icon_download", "Couldn't download the poster.")


def make_ico(pngs: dict[int, bytes]) -> bytes:
    """Several PNG sizes packed into one Windows .ico (PNG icons work since Vista)."""
    sizes = sorted(pngs)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset, entries, blobs = 6 + 16 * len(sizes), b"", b""
    for s in sizes:
        data = pngs[s]
        dim = 0 if s >= 256 else s
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return header + entries + blobs


def _set_attrs(path: str, attrs: int):
    import ctypes
    if not ctypes.windll.kernel32.SetFileAttributesW(path, attrs):
        log_note(f"SetFileAttributesW failed ({ctypes.GetLastError()}) for {path}")


def _get_attrs(path: str) -> int:
    import ctypes
    a = ctypes.windll.kernel32.GetFileAttributesW(path) & 0xFFFFFFFF
    return 0x10 if a == 0xFFFFFFFF else a


def refresh_explorer(folders: list[str]):
    """Tell Explorer these folders changed. Never waits, so many icons in a row don't pile up."""
    if os.name != "nt" or not folders:
        return
    import ctypes
    sh = ctypes.windll.shell32
    NOWAIT = 0x3000                                              # SHCNF_FLUSHNOWAIT
    for f in folders:
        sh.SHChangeNotify(0x00002000, 0x0005 | NOWAIT, f, None)   # SHCNE_UPDATEITEM
    for parent in {os.path.dirname(f) for f in folders}:
        sh.SHChangeNotify(0x00001000, 0x0005 | NOWAIT, parent, None)  # SHCNE_UPDATEDIR
    sh.SHChangeNotify(0x08000000, NOWAIT, None, None)            # SHCNE_ASSOCCHANGED
    try:   # rebuild the icon cache in the background, once
        subprocess.Popen(["ie4uinit.exe", "-show"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _icon_files(folder: str) -> list[str]:
    try:
        return [f for f in os.listdir(folder) if f.startswith(ICON_PREFIX) and f.lower().endswith(".ico")]
    except OSError:
        return []


def has_folder_icon(folder: str) -> bool:
    return bool(_icon_files(folder))


def _ini_text(path: str) -> str:
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", "ignore")
    else:
        text = raw.decode("utf-8", "ignore").lstrip("\ufeff")
    return text.replace("\r\r\n", "\r\n")   # version 1.1.0 and older wrote \r\r\n


# desktop.ini can hold other things too (a folder's display name, view settings...): only these
# keys are ours. EpisodeFlowReadOnly remembers whether the folder was read-only before ("kept")
# or EpisodeFlow made it read-only ("set"), so removing the icon puts it back the way it was.
_OUR_KEYS = ("iconresource", "iconfile", "iconindex", "episodeflowreadonly")


def _split_ini(text: str) -> tuple[list[str], str | None]:
    """The desktop.ini lines without our icon keys, and our read-only marker (None if there is none)."""
    kept, marker, section = [], None, ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s.lower()
        elif section == "[.shellclassinfo]" and "=" in s:
            key, _, value = s.partition("=")
            if key.strip().lower() in _OUR_KEYS:
                if key.strip().lower() == "episodeflowreadonly":
                    marker = value.strip()
                continue
        kept.append(line)
    return kept, marker


def _join_ini(lines: list[str], ours: list[str]) -> str:
    out, placed = [], False
    for line in lines:
        out.append(line)
        if not placed and line.strip().lower() == "[.shellclassinfo]":
            out += ours
            placed = True
    if not placed and ours:
        out = ["[.ShellClassInfo]", *ours, *out]
    return "\r\n".join(out).rstrip() + "\r\n"


def _ini_is_empty(lines: list[str]) -> bool:
    return all(not s.strip() or s.strip().lower() == "[.shellclassinfo]" for s in lines)


def _write_ini(path: str, text: str):
    with open(path, "w", encoding="utf-16", newline="") as fh:   # UTF-16 with BOM, as Explorer writes it
        fh.write(text)


def set_folder_icon(folder: str, pngs: dict[int, bytes], refresh: bool = True):
    ini = os.path.join(folder, "desktop.ini")
    lines, marker = [], None
    if os.path.exists(ini):
        text = _ini_text(ini)
        if re.search(r"(?im)^\s*Icon(?:Resource|File)\s*=", text) and ICON_PREFIX not in text:
            raise ef.EFError("err_icon_custom", "This folder already has its own icon, so it was left alone.")
        lines, marker = _split_ini(text)
        if marker is None and ICON_PREFIX in text:
            marker = "set"                           # icon from version 1.1.0 or older, which always set it
    if marker is None:
        marker = "kept" if (os.name == "nt" and _get_attrs(folder) & 0x1) else "set"
    old = _icon_files(folder)
    stamp = int(time.time())
    while os.path.exists(os.path.join(folder, f"{ICON_PREFIX}-{stamp}.ico")):   # set twice in one second
        stamp += 1
    name = f"{ICON_PREFIX}-{stamp}.ico"
    ico = os.path.join(folder, name)
    if os.name == "nt" and os.path.exists(ini):
        _set_attrs(ini, 0x80)                        # normal, so it can be overwritten
    with open(ico, "wb") as fh:
        fh.write(make_ico(pngs))
    _write_ini(ini, _join_ini(lines, [f"IconResource={name},0", f"IconFile={name}", "IconIndex=0",
                                      f"EpisodeFlowReadOnly={marker}"]))
    for f in old:                                    # remove earlier icons of ours
        p = os.path.join(folder, f)
        if f != name:
            if os.name == "nt":
                _set_attrs(p, 0x80)
            try:
                os.remove(p)
            except OSError:
                pass
    if os.name == "nt":
        _set_attrs(ico, 0x2 | 0x4)                   # hidden + system
        _set_attrs(ini, 0x2 | 0x4)
        _set_attrs(folder, _get_attrs(folder) | 0x1)  # read-only folder = Explorer reads desktop.ini
    if refresh:
        refresh_explorer([folder])
    log_note(f"icon set: {folder} {name} ico={os.path.getsize(ico)}B")


def remove_folder_icon(folder: str):
    ini = os.path.join(folder, "desktop.ini")
    files = _icon_files(folder)
    if not files:
        return
    for f in files:
        p = os.path.join(folder, f)
        if os.name == "nt":
            _set_attrs(p, 0x80)
        os.remove(p)
    marker = None
    if os.path.exists(ini) and ICON_PREFIX in _ini_text(ini):
        lines, marker = _split_ini(_ini_text(ini))
        if os.name == "nt":
            _set_attrs(ini, 0x80)
        if _ini_is_empty(lines):
            os.remove(ini)
        else:                                        # keep whatever else was in desktop.ini
            _write_ini(ini, _join_ini(lines, []))
            if os.name == "nt":
                _set_attrs(ini, 0x2 | 0x4)
    if os.name == "nt" and marker != "kept":         # read-only only if EpisodeFlow made it so
        _set_attrs(folder, _get_attrs(folder) & ~0x1)
    refresh_explorer([folder])
    log_note(f"icon removed: {folder}")


# ======================================================================
# HTTP
# ======================================================================
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        return self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            if parse_qs(url.query).get("t", [""])[0] != TOKEN:
                return self._send(403, b"Forbidden", "text/plain")
            with open(UI_FILE, "rb") as fh:
                page = fh.read()
            try:
                page = page.replace(b"/*EF_PREFS*/{}/*END*/", json.dumps(ui_prefs()).encode("ascii"), 1)
            except Exception:
                log_error()
            return self._send(200, page, "text/html; charset=utf-8")
        if url.path == "/favicon.ico":          # the browser asks for it on its own, without the token
            return self._send(204, b"", "image/x-icon")
        if not self._authorized():
            return self._json({"error": "forbidden"}, 403)
        try:
            if url.path == "/api/state":
                return self._json(state_view())
            if url.path == "/api/history":
                return self._json({"history": ef.load_history()[::-1]})
            if url.path == "/api/settings":
                return self._json(settings_view())
            if url.path == "/api/storage":
                return self._json(storage_view())
            if url.path == "/api/cover":
                with STATE.lock:
                    s = STATE.get(parse_qs(url.query)["id"][0])
                cover = show_cover(s.plan)
                if not cover:
                    raise ef.EFError("err_icon_nocover", "No poster is available for this show.")
                data, ctype = download_cover(cover)
                return self._send(200, data, ctype)
            if url.path == "/api/show":
                with STATE.lock:
                    s = STATE.get(parse_qs(url.query)["id"][0])
                return self._json(show_detail(s))
        except ef.EFError as e:
            return self._json({"error": str(e), "error_key": e.key, "error_values": e.values}, 400)
        except Exception as e:
            log_error()
            return self._json({"error": str(e)}, 500)
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            return self._json({"error": "forbidden"}, 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
        except ValueError:
            return self._json({"error": "bad request"}, 400)
        path = urlparse(self.path).path
        if path == "/api/clientlog":
            log_note("window: " + str(data.get("msg", ""))[:500])
            return self._json({})
        if path == "/api/ui":
            try:
                return self._json({"ui": save_ui_prefs(data)})
            except Exception as e:
                log_error()
                return self._json({"error": str(e)})
        if path == "/api/beat":
            STATE.last_beat, STATE.seen_beat = time.time(), True
            return self._json({})
        if path == "/api/bye":
            self._json({})
            threading.Thread(target=lambda: (time.sleep(1.5), maybe_quit(force_check=True)), daemon=True).start()
            return
        try:
            self._json(act(path, data))
        except ef.EFError as e:
            self._json({"error": str(e), "error_key": e.key, "error_values": e.values})
        except Exception as e:
            log_error()
            self._json({"error": str(e)})


SERVER: ThreadingHTTPServer | None = None


def maybe_quit(force_check=False):
    """Close the server once the window is gone (no heartbeat)."""
    quiet = time.time() - STATE.last_beat
    if (STATE.seen_beat and quiet > 10) or (not STATE.seen_beat and quiet > 120) or (force_check and quiet > 1.4):
        threading.Thread(target=SERVER.shutdown, daemon=True).start()


def watchdog():
    while True:
        time.sleep(2)
        maybe_quit()


# ======================================================================
# Window
# ======================================================================
def find_browser() -> str | None:
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for root in filter(None, roots):
        for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            p = os.path.join(root, rel)
            if os.path.exists(p):
                return p
    return shutil.which("msedge") or shutil.which("chrome")


def window_size() -> tuple[int, int]:
    """1240x800, or smaller so the window fits on a small / scaled laptop screen."""
    try:
        import ctypes
        u = ctypes.windll.user32
        w, h = u.GetSystemMetrics(16), u.GetSystemMetrics(17)   # usable screen area
        return max(800, min(1240, w - 30)), max(540, min(800, h - 10))
    except Exception:
        return 1240, 800


def open_window(url: str):
    browser = find_browser()
    if browser:
        w, h = window_size()
        profile = os.path.join(ef.DATA_DIR, "window")
        subprocess.Popen([browser, f"--app={url}", f"--window-size={w},{h}", "--window-position=10,0",
                          f"--user-data-dir={profile}",
                          "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"])
    else:
        webbrowser.open(url)


def on_drop(event):
    """A folder or files were dropped on the app window."""
    try:
        files = (event.get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if not paths:
            return
        err = STATE.open(paths)
        STATE.message = {"key": err.key, "values": err.values, "text": str(err)} if err else ""
        win = WEBVIEW["window"]
        if win is not None:
            win.evaluate_js("window.epfDropped && window.epfDropped()")
    except Exception:
        log_error()


def _bind_drop(window):
    from webview.dom import DOMEventHandler
    ignore = lambda e: None
    window.dom.document.events.dragenter += DOMEventHandler(ignore, True, True)
    window.dom.document.events.dragstart += DOMEventHandler(ignore, True, True)
    window.dom.document.events.dragover += DOMEventHandler(ignore, True, True, debounce=500)
    window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)


def run_app_window(url: str) -> bool:
    """Show the UI in a real app window. False if pywebview isn't available or can't start."""
    try:
        import webview
    except ImportError:
        return False
    w, h = window_size()
    try:
        window = webview.create_window("EpisodeFlow", url, width=w, height=h, min_size=(860, 560))
        WEBVIEW["window"] = window
        # not private, so the chosen language is remembered between runs
        webview.start(_bind_drop, window, private_mode=False,
                      storage_path=os.path.join(ef.DATA_DIR, "window-data"))
        return True
    except Exception:
        log_error()
        WEBVIEW["window"] = None
        return False


def log_error():
    try:
        ef.ensure_data_dir()
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("\n[%Y-%m-%d %H:%M:%S]\n") + traceback.format_exc())
    except Exception:
        pass


def log_note(msg: str):
    try:
        ef.ensure_data_dir()
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
    except Exception:
        pass


def fatal(msg: str):
    log_error()
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "EpisodeFlow", 0x10)
    else:
        print(msg, file=sys.stderr)


def main(open_ui=True):
    global SERVER
    SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{SERVER.server_address[1]}/?t={TOKEN}"
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    migrated = ef.init()
    if app_mode() == "portable" and ef.load_settings().get("shortcuts") == "yes":
        threading.Thread(target=lambda: portable_shortcuts("fix"), daemon=True).start()
    if migrated:
        log_note(f"moved old data next to the program into {ef.DATA_DIR}: {', '.join(migrated)}")
    if args:
        err = STATE.open(args)
        if err:
            STATE.message = {"key": err.key, "values": err.values, "text": str(err)}
    if open_ui and "--edge" not in sys.argv:
        server = threading.Thread(target=SERVER.serve_forever, daemon=True)
        server.start()
        if run_app_window(url):       # returns when the window is closed
            SERVER.shutdown()
            return
        # the app window couldn't start: fall back to Edge
        threading.Thread(target=watchdog, daemon=True).start()
        open_window(url)
        server.join()
        return
    threading.Thread(target=watchdog, daemon=True).start()
    if open_ui:
        open_window(url)
    else:
        print(url, flush=True)
    SERVER.serve_forever()


if __name__ == "__main__":
    try:
        main(open_ui="--no-window" not in sys.argv)
    except Exception as e:
        fatal(f"EpisodeFlow couldn't start:\n{e}\n\nDetails were saved to:\n{LOG_FILE}")
