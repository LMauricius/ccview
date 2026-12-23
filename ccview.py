#!/usr/bin/env python3
"""ccview - running Claude Code agents and past sessions in one list.

Enter switches to a session's window if it is already open. Otherwise the
session opens in a new window of your default terminal and ccview stays here.
When a session that ccview opened is closed, ccview comes back to the front.

Keys: up/down move, Enter open or switch (on a folder: expand or collapse),
      right/left expand/collapse folder, / search, Tab all|running|history,
      g tree or flat list, r refresh, q quit
"+ ..." inside an expanded folder starts a new session there (one per folder).
"ccview --list" prints the list and exits.

Running agents come from `claude agents --json --all`. History is read (never
written) from ~/.claude/projects, whose format is internal to Claude Code and
may change between versions.
"""
import ctypes
import curses
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = os.path.join(
    os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
CHUNK = 128 * 1024
REFRESH = 4
VIEWS = ("all", "running", "history")
OPENING = 10  # seconds to wait for a new window before allowing another try
_cache = {}


def key_of(r):
    """Row identity: agent id, else session id. Tree items: "<type>:<cwd>"."""
    t = r.get("type")
    return "%s:%s" % (t, r["cwd"]) if t else (r["id"] or r["sid"])



def user_text(d):
    """Return the text a person typed, or None for tool results and metadata."""
    if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain"):
        return None
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list):
        c = next((b.get("text") for b in c
                  if isinstance(b, dict) and b.get("type") == "text"), None)
    if not isinstance(c, str):
        return None
    c = " ".join(c.split())
    return c if c and not c.startswith("<") else None


def munge(path):
    return "".join(c if c.isascii() and c.isalnum() else "-" for c in path)


def read_transcript(path):
    """Summarise one transcript from its first and last chunk."""
    st = os.stat(path)
    hit = _cache.get(path)
    if hit and hit[0] == (st.st_mtime, st.st_size):
        return hit[1]
    with open(path, "rb") as f:
        lines = f.read(CHUNK).split(b"\n")
        if st.st_size > CHUNK:
            f.seek(max(CHUNK, st.st_size - CHUNK))
            lines += f.read().split(b"\n")
    folder = os.path.basename(os.path.dirname(path))
    cwd = custom = ai = summary = prompt = None
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        # Shell commands can move cwd; prefer the one the project folder is named for.
        c = d.get("cwd")
        if c and (cwd is None or munge(c) == folder):
            cwd = c
        custom = d.get("customTitle") or custom
        ai = d.get("aiTitle") or ai
        if d.get("type") == "summary":
            summary = d.get("summary") or summary
        prompt = prompt or user_text(d)
    title = custom or ai or summary or prompt
    row = None
    if title:
        row = {"sid": os.path.basename(path)[:-6], "id": None, "live": False,
               "kind": "history", "state": "past", "cwd": cwd or "",
               "name": str(title), "ts": st.st_mtime}
    _cache[path] = ((st.st_mtime, st.st_size), row)
    return row


def load_agents():
    """Return (sessions, error)."""
    try:
        p = subprocess.run(["claude", "agents", "--json", "--all"],
                           capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL)
        if p.returncode:
            return [], (p.stderr.strip().splitlines() or ["claude agents failed"])[-1]
        return json.loads(p.stdout), None
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return [], "claude agents: %s" % e


def load():
    past = {}
    for path in glob.glob(os.path.join(glob.escape(ROOT), "*", "*.jsonl")):
        try:
            row = read_transcript(path)
        except OSError:
            continue
        if row and (row["sid"] not in past or past[row["sid"]]["ts"] < row["ts"]):
            past[row["sid"]] = row
    agents, err = load_agents()
    rows = []
    for a in agents:
        old = past.pop(a.get("sessionId"), None)
        state, status = a.get("state"), a.get("status")
        if status == "waiting" or state == "blocked":
            label = "needs you"
        elif status == "busy" or (state == "working" and status != "idle"):
            label = "working"
        else:
            label = state if state in ("done", "failed", "stopped") else "idle"
        rows.append({
            "sid": a.get("sessionId"), "id": a.get("id"), "pid": a.get("pid"), "kind": a.get("kind"),
            "live": bool(a.get("pid")) or state in ("working", "blocked"),
            "state": label, "cwd": a.get("cwd") or "",
            "name": a.get("name") or (old or {}).get("name") or "(untitled)",
            "ts": old["ts"] if old else (a.get("startedAt") or 0) / 1000})
    rows += past.values()
    mark_open(rows, processes())
    return rows, err


def mark_open(rows, procs):
    """Record which sessions are showing in a terminal window."""
    terms = terminals(rows, procs)
    with desktop() as desk:
        for r in rows:
            r["term"] = terms.get(key_of(r))
            r["open"] = bool(r["term"]) and has_window(*r["term"], procs, desk)


def select(rows, view, query):
    words = query.lower().split()
    out = [r for r in rows
           if (view == "all" or (r["live"] or r["open"]) == (view == "running"))
           and all(w in (r["name"] + " " + r["cwd"]).lower() for w in words)]
    rank = {"needs you": 0, "working": 1}
    out.sort(key=lambda r: (not r["live"],
                            rank.get(r["state"], 2) if r["live"] else 0, -r["ts"]))
    return out


def tree(rows, expanded, query):
    """Fold sorted rows into folder items, each followed by "+ ..." and its
    sessions when expanded. A search shows every matching folder expanded.
    A blank "gap" item separates an expanded folder from a collapsed one below it."""
    groups = {}  # insertion order: a folder sits where its most urgent session was
    for r in rows:
        groups.setdefault(r["cwd"], []).append(r)
    out, prev = [], False  # prev: the previous folder was expanded
    for cwd, kids in groups.items():
        unfold = bool(query) or cwd in expanded
        # Never first or last (a folder follows it): the cursor skips it with one extra step.
        if prev and not unfold:
            out.append({"type": "gap", "cwd": cwd, "live": False, "open": False,
                        "state": "", "ts": None, "name": ""})
        prev = unfold
        # Aggregates use row field names, so cells() and colouring treat it as a row.
        # Expanded, the sessions below show them; only the count goes next to the path.
        if unfold:
            out.append({"type": "dir", "cwd": cwd, "live": False, "open": False,
                        "state": "", "ts": None, "name": "", "count": len(kids)})
        else:
            out.append({"type": "dir", "cwd": cwd,
                        "live": any(k["live"] for k in kids), "open": any(k["open"] for k in kids),
                        "state": kids[0]["state"], "ts": max(k["ts"] for k in kids),
                        "name": max(kids, key=lambda k: k["ts"])["name"]})
        if unfold:
            out.append({"type": "new", "cwd": cwd, "live": False, "open": False,
                        "state": "", "ts": None, "name": "+ ..."})
            out += kids
    return out


def age(ts):
    s = max(0, time.time() - ts)
    for n, u in ((86400, "d"), (3600, "h"), (60, "m")):
        if s >= n:
            return "%d%s" % (s // n, u)
    return "now"


def clean(s):
    return "".join(c if c.isprintable() else " " for c in s)


def cells(r, tree):
    """A row's column texts; table() pads them. In a tree, sessions and "+ ..." leave the folder blank."""
    home = os.path.expanduser("~")
    cwd = r["cwd"] if r.get("type") == "dir" or not tree else ""
    if cwd == home or cwd.startswith(home + os.sep):
        cwd = "~" + cwd[len(home):]
    tail = " (%d)" % r["count"] if "count" in r else ""
    room = 28 - len(tail)  # the count is never cut; the path loses its head
    if len(cwd) > room:
        cwd = "\u2026" + cwd[1 - room:]
    # Square: has a window. Filled: the agent runs. (Open without live: a window still starting.)
    mark = ("\u25a0" if r["live"] else "\u25a1") if r["open"] else "\u25cf" if r["live"] else " "
    return (cwd + tail, mark, r["state"], "" if r["ts"] is None else age(r["ts"]), r["name"])


def table(rows, tree=False):
    """List lines as padded column pieces (path, mark, state, age, title; separators included),
    so the UI can colour each column. Each column is as wide as its longest cell in `rows` (all
    rows, not only the visible ones, so columns stay put while scrolling)."""
    cs = [cells(r, tree) for r in rows]
    w = [max((len(c[i]) for c in cs), default=0) for i in (0, 2, 3)]
    return [[clean(p) for p in ("%-*s  " % (w[0], c[0]), c[1] + " ", "%-*s " % (w[1], c[2]),
                                "%*s  " % (w[2], c[3]), c[4])] for c in cs]


def activate(r):
    """Switch to the session's window or open one. Returns (message, started)."""
    if r["open"]:
        return focus(*r["term"]) or "", False
    if r["live"] and not r["id"]:
        return "Running outside this desktop (SSH, detached tmux or a script).", False
    if r["id"]:
        cwd = r["cwd"] if os.path.isdir(r["cwd"]) else os.path.expanduser("~")
        argv = ["attach", r["id"]]
    elif not os.path.isdir(r["cwd"]):
        return "Folder no longer exists: %s" % r["cwd"], False
    else:
        cwd, argv = r["cwd"], ["--resume", r["sid"]]
    err = open_window(key_of(r), [shutil.which("claude")] + argv, cwd)
    return err or "Opening in a new window...", not err


# --- processes and terminals -------------------------------------------------

def run_text(argv, timeout=5):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, errors="replace")
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def processes():
    """Return {pid: (ppid, tty or None, command line)}."""
    out = {}
    for line in run_text(["ps", "-axww", "-o", "pid=,ppid=,tty=,args="]).splitlines():
        f = line.split(None, 3)
        if len(f) == 4 and f[0].isdigit():
            tty = None if f[2] in ("?", "??", "-") else "/dev/" + f[2]
            out[int(f[0])] = (int(f[1]), tty, f[3])
    return out


def ancestors(pid, procs):
    seen = []
    while pid in procs and pid > 1 and pid not in seen:
        seen.append(pid)
        pid = procs[pid][0]
    return seen


def launched(procs):
    """Return {pid: session key} for windows that ccview opened."""
    out = {}
    for pid, (_, tty, args) in procs.items():
        m = re.search(re.escape(os.path.basename(__file__)) + r" --run (\S+) ", args)
        if m and tty:
            out[pid] = m.group(1)
    return out


def terminals(rows, procs):
    """Return {session key: (pid, tty)} for sessions shown in some terminal."""
    out = {}
    names = {}
    for r in rows:
        for n in (r["id"], r["sid"]):
            if n:
                names[n] = key_of(r)
        pid = r.get("pid")
        # A background agent's own process has a private terminal, not a window.
        if r["kind"] == "interactive" and pid in procs and procs[pid][1]:
            out[key_of(r)] = (pid, procs[pid][1])
    for pid, (_, tty, args) in procs.items():
        m = tty and re.search(r"claude\S* .*?(?:attach|--resume|-r|--session-id)[ =](\S+)", args)
        if m and m.group(1) in names:
            out.setdefault(names[m.group(1)], (pid, tty))
    for pid, key in launched(procs).items():
        out[names.get(key, key)] = (pid, procs[pid][1])
    return out


def tmux_client(tty, select=False):
    """Map a tmux pane to the terminal showing tmux.

    Returns None if tty isn't a tmux pane, () if tmux is detached, else (pid, tty).
    """
    if not shutil.which("tmux"):
        return None
    panes = run_text(["tmux", "list-panes", "-a", "-F",
                      "#{pane_tty}\t#{pane_id}\t#{session_name}"])
    for line in panes.splitlines():
        ptty, pane, session = line.split("\t", 2)
        if ptty != tty:
            continue
        clients = [c.split("\t", 3) for c in run_text(
            ["tmux", "list-clients", "-F",
             "#{client_activity}\t#{client_pid}\t#{client_tty}\t#{session_name}"]).splitlines()]
        if not clients:
            return ()
        best = max(clients, key=lambda c: (c[3] == session, int(c[0] or 0)))
        if select:
            run_text(["tmux", "select-window", "-t", pane])
            run_text(["tmux", "select-pane", "-t", pane])
            run_text(["tmux", "switch-client", "-c", best[2], "-t", pane])
        return int(best[1]), best[2]
    return None


# --- macOS -------------------------------------------------------------------

TERMINAL_SCRIPT = """
tell application "Terminal"
  repeat with w in windows
    try
      repeat with t in tabs of w
        if tty of t is "%s" then
          set miniaturized of w to false
          set selected of t to true
          set index of w to 1
          activate
          return "ok"
        end if
      end repeat
    end try
  end repeat
end tell"""

ITERM_SCRIPT = """
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if tty of s is "%s" then
          select w
          select t
          select s
          activate
          return "ok"
        end if
      end repeat
    end repeat
  end repeat
end tell"""


def mac_app(pid, procs):
    """Return the path (or name) of the app whose window contains pid."""
    for p in reversed(ancestors(pid, procs)):
        args = procs[p][2]
        if "iTermServer" in args:
            return "iTerm"
        m = re.match(r"(/.*?\.app)/Contents/", args)
        if m and os.path.basename(m.group(1)) not in ("ClaudeCode.app", "Python.app"):
            return m.group(1)
    return None


def mac_focus(pid, tty, procs):
    app = mac_app(pid, procs)
    if not app:
        return False
    name = os.path.basename(app)
    script = (TERMINAL_SCRIPT if name == "Terminal.app" else
              ITERM_SCRIPT if name.startswith("iTerm") else None)
    if script and run_text(["osascript", "-e", script % tty], 60).strip() == "ok":
        return True
    # Other terminals: bring the app forward; its own tab can't be chosen.
    return subprocess.call(["open", "-a", app], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL) == 0


# --- Linux, X11 --------------------------------------------------------------

class ClientMessage(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong),
                ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
                ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                ("format", ctypes.c_int), ("data", ctypes.c_long * 5),
                ("pad", ctypes.c_long * 24)]


class X11:
    """The few window-manager requests needed, so no extra tools are required."""
    _lock = threading.Lock()
    _lib = None

    def __enter__(self):
        self._lock.acquire()
        self.d, self.all = None, None
        try:
            if X11._lib is None:
                x = ctypes.CDLL("libX11.so.6")
                ul, vp, ci = ctypes.c_ulong, ctypes.c_void_p, ctypes.c_int
                x.XOpenDisplay.restype = vp
                x.XOpenDisplay.argtypes = [ctypes.c_char_p]
                x.XDefaultRootWindow.restype = ul
                x.XDefaultRootWindow.argtypes = [vp]
                x.XInternAtom.restype = ul
                x.XInternAtom.argtypes = [vp, ctypes.c_char_p, ci]
                x.XGetWindowProperty.argtypes = [vp, ul, ul, ctypes.c_long, ctypes.c_long,
                                                 ci, ul] + [vp] * 5
                x.XSendEvent.argtypes = [vp, ul, ci, ctypes.c_long, vp]
                x.XSync.argtypes = [vp, ci]
                x.XFree.argtypes = [vp]
                x.XCloseDisplay.argtypes = [vp]
                # Windows can vanish between calls; Xlib's default is to exit.
                X11._ignore = ctypes.CFUNCTYPE(ci, vp, vp)(lambda d, e: 0)
                x.XSetErrorHandler(X11._ignore)
                X11._lib = x
            self.x = X11._lib
            self.d = self.x.XOpenDisplay(None)
            if self.d:
                self.root = self.x.XDefaultRootWindow(self.d)
        except OSError:
            pass
        return self

    def __exit__(self, *exc):
        if self.d:
            self.x.XCloseDisplay(self.d)
        self._lock.release()

    def atom(self, name):
        return self.x.XInternAtom(self.d, name.encode(), 0)

    def prop(self, win, name):
        typ, n, after = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_ulong()
        size, ptr = ctypes.c_int(), ctypes.c_void_p()
        bad = self.x.XGetWindowProperty(
            self.d, win, self.atom(name), 0, 65536, 0, 0, ctypes.byref(typ),
            ctypes.byref(size), ctypes.byref(n), ctypes.byref(after), ctypes.byref(ptr))
        if bad or not ptr.value:
            return b"" if "NAME" in name else []
        try:
            if size.value == 32:
                return list(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ulong))[:n.value])
            return ctypes.string_at(ptr, n.value)
        finally:
            self.x.XFree(ptr)

    @property
    def whole(self):
        """True if windows() can see every window (XWayland only sees X clients)."""
        return bool(self.d) and not WAYLAND

    def windows(self, pid, procs):
        """Return {window: pid}. Arguments are unused: X11 lists every window at once."""
        if self.all is None:
            self.all = {w: (self.prop(w, "_NET_WM_PID") or [0])[0]
                        for w in self.prop(self.root, "_NET_CLIENT_LIST")} if self.d else {}
        return self.all

    def name(self, win):
        return self.prop(win, "_NET_WM_NAME") or self.prop(win, "WM_NAME")

    def activate(self, win):
        ev = ClientMessage(type=33, send_event=1, window=win, format=32,
                           message_type=self.atom("_NET_ACTIVE_WINDOW"))
        ev.data[0] = 2  # act as a pager, so focus-stealing prevention lets it through
        self.x.XSendEvent(self.d, self.root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
        self.x.XSync(self.d, 0)


def find_window(x, pid, tty, procs):
    """Find the window (X11 or KWin) that shows tty."""
    windows = x.windows(pid, procs)
    for p in ancestors(pid, procs):
        mine = [w for w, wp in windows.items() if wp == p]
        if len(mine) < 2:
            if mine:
                return mine[0]
            continue
        # One process, many windows (GNOME Terminal and others). Some terminals
        # record the window id; for the rest, retitle this tty and look for it.
        try:
            with open("/proc/%d/environ" % pid, "rb") as f:
                m = re.search(rb"(?:^|\0)WINDOWID=(\d+)", f.read())
            if m and int(m.group(1)) in mine:
                return int(m.group(1))
        except OSError:
            pass
        old = {w: x.name(w) for w in mine}
        tag = b"ccview-%d-%d" % (os.getpid(), pid)
        try:
            with open(tty, "wb", buffering=0) as t:
                t.write(b"\033]2;" + tag + b"\007")
                for _ in range(20):
                    time.sleep(0.03)
                    for w in mine:
                        if tag in x.name(w):
                            t.write(b"\033]2;" + old[w] + b"\007")
                            return w
        except OSError:
            pass
        return mine[0]  # probably a tab that isn't in front
    return None


# --- Linux, KDE on Wayland ----------------------------------------------------

class KWin:
    """KWin's window switcher over D-Bus (the one KRunner uses), with X11's interface.

    Wayland hides native windows from X11 clients and has no protocol for an
    outside program to raise a window. KWin's WindowsRunner both finds windows
    by text and activates them itself, past focus-stealing prevention.
    """
    def __enter__(self):
        self.d = bool(shutil.which("gdbus"))
        self.whole = False  # becomes True once KWin answers
        self.found, self.info = {}, {}  # per-handle caches: query -> ids, id -> info
        return self

    def __exit__(self, *exc):
        pass

    def call(self, path, method, *args):
        out = run_text(["gdbus", "call", "--session", "--dest", "org.kde.KWin",
                        "--object-path", path, "--method", method] + list(args)) if self.d else ""
        self.whole = self.whole or bool(out)
        return out

    def get(self, win):
        """getWindowInfo text (GVariant) of a match id like 0_{uuid}."""
        if win not in self.info:
            self.info[win] = self.call("/KWin", "org.kde.KWin.getWindowInfo", win.split("_", 1)[1])
        return self.info[win]

    def windows(self, pid, procs):
        """Return {match id: pid} for the windows of pid's terminal emulator.

        KWin can only search by text, and its "list all" keyword is localized.
        The program names of pid's tty-less ancestors (the terminal emulator)
        match the windows' resource names instead.
        """
        for p in ancestors(pid, procs):
            name = os.path.basename(procs[p][2].split()[0])
            if procs[p][1] or name in self.found:
                continue
            self.found[name] = re.findall(r"'(\d+_\{[0-9a-f-]+\})'", self.call(
                "/WindowsRunner", "org.kde.krunner1.Match", name))
        out = {}
        for wins in self.found.values():
            for w in wins:
                m = re.search(r"'pid': <(\d+)>", self.get(w))
                if m:
                    out[w] = int(m.group(1))
        return out

    def name(self, win):
        # Uncached: the retitle probe in find_window polls it for changes.
        self.info.pop(win, None)
        m = re.search(r"""'caption': <(['"])((?:\\.|(?!\1).)*)\1>""", self.get(win))
        return re.sub(r"\\(.)", r"\1", m.group(2)).encode() if m else b""

    def activate(self, win):
        self.call("/WindowsRunner", "org.kde.krunner1.Run", win, "")


# --- one interface for all of them -------------------------------------------

MAC = sys.platform == "darwin"
WAYLAND = bool(os.environ.get("WAYLAND_DISPLAY"))


def desktop():
    """Return the window backend (context manager) for this Linux desktop."""
    kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    return KWin() if WAYLAND and kde else X11()


def has_window(pid, tty, procs, desk):
    """Is this terminal visible in a window on this desktop?"""
    client = tmux_client(tty)
    if client is not None:
        if not client:
            return False
        pid, tty = client
    if MAC:
        return mac_app(pid, procs) is not None
    up = ancestors(pid, procs)
    if any(wp in up for wp in desk.windows(pid, procs).values()):
        return True
    # Wayland doesn't let programs list windows, so assume a local one is visible.
    return WAYLAND and not desk.whole and not any("sshd" in procs[p][2] for p in up)


def focus(pid, tty):
    """Bring the window showing tty to the front. Returns an error message or None."""
    procs = processes()
    client = tmux_client(tty, select=True)
    if client is not None:
        if not client:
            return "That session is in a detached tmux. Run: tmux attach"
        pid, tty = client
    if MAC:
        return None if mac_focus(pid, tty, procs) else "Couldn't find that window."
    with desktop() as desk:
        win = find_window(desk, pid, tty, procs)
        if win:
            desk.activate(win)
            return None
    if WAYLAND:
        # BEL makes most terminals flag their window as demanding attention.
        try:
            with open(tty, "wb", buffering=0) as t:
                t.write(b"\a")
        except OSError:
            pass
        return "It's open, but this desktop doesn't let ccview switch to it; its window is flagged."
    return "Couldn't find that window."


def terminal_argv(script):
    """Return the command that runs script in the default terminal (Linux)."""
    def fit(cmd):
        name = os.path.basename(cmd[0])
        if name in ("gnome-terminal", "ptyxis", "kgx", "gnome-console"):
            return cmd + ["--", script]
        if name == "xdg-terminal-exec":
            return cmd + [script]
        if name == "wezterm":
            return cmd + ["start", "--", script]
        return cmd + ["-e", script]
    gnome = run_text(["gsettings", "get", "org.gnome.desktop.default-applications.terminal",
                      "exec"]).strip().strip("'")
    for c in (os.environ.get("TERMINAL"), "xdg-terminal-exec", gnome, "x-terminal-emulator",
              "gnome-terminal", "ptyxis", "kgx", "konsole", "xfce4-terminal", "kitty",
              "alacritty", "ghostty", "wezterm", "foot", "xterm"):
        cmd = shlex.split(c or "")
        if cmd and shutil.which(cmd[0]):
            return fit(cmd)
    return None


def open_window(key, argv, cwd):
    """Run argv in a new default-terminal window. Returns an error message or None."""
    if not MAC and not (os.environ.get("DISPLAY") or WAYLAND):
        return "No graphical desktop here, so a new terminal window can't be opened."
    fd, script = tempfile.mkstemp(prefix="ccview-", suffix=".command")
    lines = ["#!/bin/sh", 'rm -f -- "$0"']
    for name in ("PATH", "CLAUDE_CONFIG_DIR"):
        if os.environ.get(name):
            lines.append("export %s=%s" % (name, shlex.quote(os.environ[name])))
    lines.append("exec " + " ".join(shlex.quote(a) for a in [
        sys.executable, os.path.abspath(__file__), "--run", key, cwd] + argv))
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(script, 0o700)
    # On macOS, .command files open in whichever terminal is set as the default.
    cmd = ["open", script] if MAC else terminal_argv(script)
    if not cmd:
        os.unlink(script)
        return "No terminal found. Set $TERMINAL to the one you use."
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        os.unlink(script)
        return str(e)
    return None


def run_session(cwd, argv):
    """Runs inside the new window: start Claude Code and stay until it exits."""
    try:
        os.chdir(cwd)
    except OSError:
        pass

    def foreground():
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        os.setpgid(0, 0)
        os.tcsetpgrp(0, os.getpid())
        signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    start = time.time()
    p = subprocess.Popen(argv, preexec_fn=foreground)
    while True:
        _, status = os.waitpid(p.pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            break
        # Ctrl+Z: there is no shell here to come back to, so carry on.
        os.killpg(p.pid, signal.SIGCONT)
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.tcsetpgrp(0, os.getpgrp())
    if status and time.time() - start < 5:
        try:
            input("\nClaude Code stopped with an error. Press Enter to close.")
        except (EOFError, KeyboardInterrupt):
            pass


class App:
    def __init__(self):
        self.rows, self.err, self.loaded = [], None, False
        self.view, self.query, self.grouped = 0, "", True
        self.expanded = set()  # folders (cwd) unfolded in the tree
        self.fresh = {}  # cwd -> session id that this folder's "+ ..." last started
        self.typing, self.key, self.pos, self.msg = False, None, 0, ""
        self.top = 0  # first list row in view
        self.wake = threading.Event()
        self.opening = {}  # session key -> when its window was requested
        self.here = (os.getpid(), os.ttyname(0))

    def watch(self):
        """Come back to the front when a window that ccview opened goes away."""
        known = {}
        while True:
            procs = processes()
            if procs:  # an empty list means ps failed, not that everything closed
                now = launched(procs)
                for key in now.values():
                    self.opening.pop(key, None)
                if set(known) - set(now):
                    focus(*self.here)
                if now != known:
                    self.wake.set()
                known = now
            time.sleep(0.5)

    def poll(self):
        while True:
            self.wake.clear()
            try:
                self.rows, self.err = load()
            except Exception as e:  # keep the view alive; show the problem
                self.err = "refresh failed: %s" % e
            self.loaded = True
            self.wake.wait(REFRESH)

    def run(self, scr):
        curses.curs_set(0)
        curses.use_default_colors()
        # One colour per state label (see load()); idle and rows without a state keep the default.
        states = (("needs you", curses.COLOR_YELLOW), ("working", curses.COLOR_GREEN),
                  ("failed", curses.COLOR_RED), ("done", curses.COLOR_CYAN),
                  ("stopped", curses.COLOR_MAGENTA))
        colors = {}
        for i, (name, c) in enumerate(states, 1):
            curses.init_pair(i, c, -1)
            colors[name] = i
        # History text and the status/help bars: grey where the terminal has it, else faint
        # text and reversed bars.
        if curses.COLORS >= 16:
            curses.init_pair(len(states) + 1, 8, -1)
            curses.init_pair(len(states) + 2, -1, 8)
            past, bar = curses.color_pair(len(states) + 1), curses.color_pair(len(states) + 2)
        else:
            past, bar = curses.A_DIM, curses.A_REVERSE
        scr.timeout(400)
        scr.keypad(True)
        # Mouse: ncurses asks the terminal for clicks and wheel only; mode 1003 adds motion
        # reports (hover selects). main() turns 1003 off after curses ends.
        curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        curses.mouseinterval(0)  # report the press at once instead of waiting to synthesize a click
        sys.stdout.write("\033[?1003h")
        sys.stdout.flush()
        wheel_down = getattr(curses, "BUTTON5_PRESSED", 0)  # absent with old ncurses mouse ABI
        while True:
            rows = select(self.rows, VIEWS[self.view], self.query)
            if self.grouped:
                rows = tree(rows, self.expanded, self.query)
            keys = [key_of(r) for r in rows]
            # Follow the selected session when a refresh reorders the list.
            if self.key in keys:
                self.pos = keys.index(self.key)
            self.pos = max(0, min(self.pos, len(rows) - 1))
            if rows and rows[self.pos].get("type") == "gap":  # e.g. the selected row vanished
                self.pos += 1
            self.key = keys[self.pos] if keys else None

            h, w = scr.getmaxyx()
            body = max(1, h - 3)
            # The view moves only as far as needed to show the selection; the wheel moves it itself.
            self.top = max(0, min(self.top, self.pos, len(rows) - body))
            self.top = top = max(self.top, self.pos - body + 1)
            scr.erase()

            def put(y, text, attr=0, x=0):
                try:
                    scr.addnstr(y, x, text, max(0, w - x), attr)
                except curses.error:  # also raised after writing the bottom-right cell; harmless
                    pass
            live = sum(r["live"] for r in self.rows)
            put(0, ("ccview  [%s]  %d open, %d running, %d past%s" % (
                VIEWS[self.view], sum(r["open"] for r in self.rows), live, len(self.rows) - live,
                "  search: " + self.query + ("_" if self.typing else "")
                if self.query or self.typing else "")).ljust(w), bar | curses.A_BOLD)
            lines = table(rows, self.grouped)
            for y, r in enumerate(rows[top:top + body]):
                # Row colour: a special state colours the whole row in intense (bold) text; a
                # window makes it bold too. History is grey all over, unless selected.
                special = r["state"] in colors
                base = curses.color_pair(colors[r["state"]]) if special else 0
                if special or r["open"]:
                    base |= curses.A_BOLD
                if top + y == self.pos:
                    base |= curses.A_REVERSE
                elif not r["live"] and r["ts"] is not None:  # no ts: "+ ..." or expanded folder
                    base = past
                # Details (mark, state, age) are a faint version of the row colour; titles italic.
                detail = base & ~curses.A_BOLD | curses.A_DIM
                pieces = lines[top + y]
                # Paint the span from the first to the last text with the base attribute (so the
                # highlight leaves the padding outside it bare), then each column's text over it.
                line = "".join(pieces)
                x = len(line) - len(line.lstrip())
                put(y + 1, line[x:].rstrip(), base, x)
                x = 0
                for p, a in zip(pieces, (base, detail, detail, detail, base | curses.A_ITALIC)):
                    core = p.strip()
                    if core:
                        put(y + 1, core, a, x + len(p) - len(p.lstrip()))
                    x += len(p)
            if not rows:
                put(1, "Nothing matches." if self.loaded else "Loading...")
            put(h - 2, self.msg or self.err or "")
            put(h - 1, "Enter/Space/click open  \u2190\u2192 fold  / search  Tab view  g tree  r refresh  q quit".ljust(w), bar)
            scr.refresh()

            try:
                k = scr.get_wch()
            except curses.error:
                continue
            self.msg = ""
            step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                    curses.KEY_PPAGE: -body, curses.KEY_NPAGE: body}.get(k)
            if step:
                self.pos = max(0, min(self.pos + step, len(rows) - 1))
                if rows and rows[self.pos].get("type") == "gap":
                    self.pos += 1 if step > 0 else -1
                self.key = keys[self.pos] if keys else None
            elif k in (curses.KEY_RIGHT, curses.KEY_LEFT) and self.grouped and rows:
                r = rows[self.pos]
                if k == curses.KEY_RIGHT:
                    if r.get("type") == "dir":
                        self.unfold(r["cwd"])
                else:  # collapse the folder this item belongs to and land on it
                    self.expanded.discard(r["cwd"])
                    self.key = "dir:" + r["cwd"]
            elif k == curses.KEY_MOUSE:
                try:
                    _, _, my, _, b = curses.getmouse()
                except curses.error:
                    continue
                wheel = -3 if b & curses.BUTTON4_PRESSED else 3 if b & wheel_down else 0
                i = top + my - 1  # list row under the mouse
                if wheel and rows:
                    # View and selection move together, so the selection keeps its screen line
                    # until the view stops at the top or bottom; then it moves on alone.
                    self.top = max(0, min(self.top + wheel, len(rows) - body))
                    self.pos = max(0, min(self.pos + wheel, len(rows) - 1))
                    if rows[self.pos].get("type") == "gap":  # never first/last: step past it
                        self.pos += 1 if wheel > 0 else -1
                    self.key = keys[self.pos]
                elif 0 < my <= body and i < len(rows) and rows[i].get("type") != "gap":
                    # Motion or click: only mouse events select, so a still pointer never
                    # overrides keyboard moves.
                    self.pos, self.key = i, keys[i]
                    if b & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                        self.typing = False
                        self.open(rows[i])
            elif k in ("\n", "\r", curses.KEY_ENTER) or k == " " and not self.typing:
                self.typing = False
                if rows:
                    self.open(rows[self.pos])
            elif k == "\t":
                self.view = (self.view + 1) % len(VIEWS)
            elif k == "\x1b":
                self.typing, self.query = False, ""
            elif self.typing:
                if k in ("\x7f", "\b", curses.KEY_BACKSPACE):
                    self.query = self.query[:-1]
                elif isinstance(k, str) and k.isprintable():
                    self.query += k
            elif k == "/":
                self.typing = True
            elif k == "g":
                self.grouped = not self.grouped
            elif k == "r":
                self.wake.set()
            elif k == "q":
                return

    def unfold(self, cwd):
        """Expand a folder and land on its "+ ..." item (the next likely action)."""
        self.expanded.add(cwd)
        self.key = "new:" + cwd

    def open(self, r):
        t = r.get("type")
        if t == "dir":
            if r["cwd"] in self.expanded:
                self.expanded.discard(r["cwd"])
            else:
                self.unfold(r["cwd"])
            return
        if t == "new":
            self.new(r["cwd"])
            return
        key = key_of(r)
        if time.time() - self.opening.get(key, 0) < OPENING:
            self.msg = "Still opening..."
            return
        mark_open([r], processes())  # the list can be a few seconds old
        self.msg, started = activate(r)
        if started:
            self.opening[key] = time.time()
        self.wake.set()

    def new(self, cwd):
        """Start a session in cwd, or switch to the one this folder's "+ ..." already started."""
        sid = self.fresh.get(cwd)
        if sid and time.time() - self.opening.get(sid, 0) < OPENING:
            self.msg = "Still opening..."
            return
        procs = processes()
        pid = next((p for p, k in launched(procs).items() if k == sid), None) if sid else None
        if pid:
            self.msg = focus(pid, procs[pid][1]) or ""
            return
        if not os.path.isdir(cwd):
            self.msg = "Folder no longer exists: %s" % cwd
            return
        # A chosen session id doubles as the --run key, so the window maps to the
        # transcript row once it appears (open mark, refocus on close).
        sid = str(uuid.uuid4())
        err = open_window(sid, [shutil.which("claude"), "--session-id", sid], cwd)
        self.msg = err or "Opening in a new window..."
        if not err:
            self.fresh[cwd], self.opening[sid] = sid, time.time()
        self.wake.set()


def main():
    if len(sys.argv) > 4 and sys.argv[1] == "--run":
        run_session(sys.argv[3], sys.argv[4:])
        return
    if len(sys.argv) > 1 and sys.argv[1] != "--list":
        print(__doc__.strip())
        return
    if not shutil.which("claude"):
        sys.exit("ccview: `claude` is not on your PATH")
    if len(sys.argv) > 1:
        rows, err = load()
        for line in map("".join, table(select(rows, "all", ""))):
            print(line)
        if err:
            sys.exit("ccview: " + err)
        return
    os.environ.setdefault("ESCDELAY", "25")
    app = App()
    for loop in (app.poll, app.watch):
        threading.Thread(target=loop, daemon=True).start()
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\033[?1003l")  # motion reports (see App.run) outlive curses otherwise
        sys.stdout.flush()


if __name__ == "__main__":
    main()
