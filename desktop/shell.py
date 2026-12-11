#!/usr/bin/env python3
"""HHC Desktop's own window (WebKitGTK), where WebKit2 4.1 is there: the same panel as in the browser window, but
closing it (its X, or "Close" on its taskbar button) only hides it: the backend goes on putting the settings into
effect, and opening HHC Desktop again shows the same window (one runs at a time; a second start hands over to it
and exits with HANDED_OVER, so the launcher leaves the backend running). Quit, which puts everything back: Ctrl+Q.
   shell.py <url>"""

import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gio, GLib, Gdk, Gtk, WebKit2  # noqa: E402

GLib.set_prgname("hhc-desktop")  # the window's app id: its own taskbar icon (hhc-desktop.desktop)
GLib.set_application_name("HHC Desktop")
APP_ID = "io.github.kupecjan1980.HhcDesktop"  # (only for one-at-a-time: the window isn't added to it, so its
HANDED_OVER = 3                               # Wayland app id stays hhc-desktop, the taskbar icon's)


def started_at_login() -> bool:
    """Started by the desktop's autostart (KDE/GNOME run autostart entries as systemd units named
    app-…@autostart.service), or asked to with --hidden: then it starts with its window hidden."""
    if "--hidden" in sys.argv or os.environ.get("HHC_HIDDEN") == "1":
        return True
    if os.environ.get("HHC_RESTARTED"):
        return False  # (restart_self: the window was showing)
    try:
        with open("/proc/self/cgroup") as f:
            return "autostart" in f.read()
    except OSError:
        return False


def session_ending() -> bool:
    """The desktop is logging out / restarting / shutting down (KDE's session manager says so): then closing the
    window really quits, or KDE waits for it and asks whether to log out anyway."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        r = bus.call_sync("org.kde.ksmserver", "/KSMServer", "org.kde.KSMServerInterface", "isShuttingDown",
                          None, GLib.VariantType.new("(b)"), Gio.DBusCallFlags.NONE, 500, None)
        return bool(r.unpack()[0])
    except GLib.Error:
        return False


ASK_EVERY = 15      # s: how often the page is asked whether the panel is there
RELOAD_AFTER = 30   # s without a good answer: the page is ended and loaded again
RESTART_AFTER = 60  # s without one: this process starts itself again


def backend_answers(url: str) -> bool:
    """(While the backend is away the window isn't restarted over and over, only loaded again.)"""
    try:
        with urllib.request.urlopen(urllib.parse.urljoin(url, "/ping"), timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def restart_self(win) -> None:
    """The same process starts afresh (same pid, so the launcher goes on waiting for it), hidden if it was hidden,
    on the workspace it was on (Hyprland)."""
    env = dict(os.environ, HHC_RESTARTED="1")
    env["HHC_HIDDEN"] = "0" if win.get_visible() else "1"
    env.pop("HHC_WORKSPACE", None)
    if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, timeout=3).stdout
            env["HHC_WORKSPACE"] = next(str(c["workspace"]["id"]) for c in json.loads(out) if c["pid"] == os.getpid())
        except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError):
            pass
    args = [a for a in sys.argv[1:] if a != "--hidden"]
    os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), *args], env)


def install_recovery(view, win, url: str):
    """The window never stays grey or frozen. The page's process gone → loaded again; after waking from sleep (the
    GPU may have lost what it drew) → loaded again. And every ASK_EVERY s the page is asked whether the panel is
    there: no → ended and loaded again, and if that doesn't help, this process starts itself again. It's judged only
    by the time since the last good answer, never by what WebKit says about itself (is-loading,
    is-web-process-responsive): a view that is no longer working answers nothing, and says nothing is wrong.
    Returns a function: seconds since the last good answer."""
    seen = {"good": time.monotonic(), "reloaded": False}  # (monotonic: stands still while the computer sleeps)

    def reload(*_):
        view.load_uri(url)
        return False

    view.connect("web-process-terminated", lambda *_: GLib.timeout_add(500, reload))

    def answered(v, result):
        try:
            if v.evaluate_javascript_finish(result).to_boolean():
                seen.update(good=time.monotonic(), reloaded=False)
        except GLib.Error:
            pass

    def silent_for() -> float:
        return time.monotonic() - seen["good"]

    def ask():
        if silent_for() >= RESTART_AFTER and backend_answers(url):
            restart_self(win)
        if silent_for() >= RELOAD_AFTER and not seen["reloaded"]:
            seen["reloaded"] = True
            view.terminate_web_process()
            GLib.timeout_add(1000, reload)
        view.evaluate_javascript("!!document.querySelector('#panel > *')", -1, None, None, None, answered)
        return True
    GLib.timeout_add_seconds(ASK_EVERY, ask)
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
                             "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE,
                             lambda *a: a[5].unpack()[0] or GLib.timeout_add_seconds(2, reload))
    except GLib.Error:
        pass
    return silent_for


def back_to_workspace(ws: str) -> bool:
    for cmd in ([f"hl.dsp.window.move({{workspace = {ws}, follow = false, window = \"pid:{os.getpid()}\"}})"],
                ["movetoworkspacesilent", f"{ws},pid:{os.getpid()}"]):
        try:
            r = subprocess.run(["hyprctl", "dispatch", *cmd], capture_output=True, text=True, timeout=3)
            if r.stdout.strip() == "ok":
                break
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def main() -> int:
    url = next(a for a in sys.argv[1:] if not a.startswith("--"))
    app = Gtk.Application(application_id=APP_ID)
    try:
        app.register(None)
    except GLib.Error:
        app = None  # (no session bus: just this window, as before)
    if app is not None and app.get_is_remote():
        app.activate()  # the running one shows its window
        return HANDED_OVER
    win = Gtk.Window(title="HHC Desktop")
    win.set_default_size(420, 900)
    try:
        win.set_icon_name("hhc-desktop")
    except GLib.Error:
        pass
    view = WebKit2.WebView()
    settings = view.get_settings()
    settings.set_enable_developer_extras(False)
    view.load_uri(url)
    win.add(view)
    silent_for = install_recovery(view, win, url)

    def close(*_):
        # closing: the window goes, HHC stays (the user: X and the taskbar's "Zavřít" only minimised it before,
        # and quitting would put TDP, fan and the rest back): hidden, still running, shown again by a new start.
        # But not when the desktop is logging out or restarting: then it quits, so the restart isn't held up.
        if session_ending():
            Gtk.main_quit()
            return False
        win.hide()
        return True
    # (On Hyprland too, where a new start brings it back. It used to be left out there, and GTK then destroyed the
    # window while this process lived on: the next start showed what was left of it, an empty grey window.)
    win.connect("delete-event", close)
    win.connect("destroy", lambda *_: Gtk.main_quit())  # (never a process whose window is gone)
    if app is not None:
        app.hold()  # (kept: it has no window of its own)
        # a new start of HHC Desktop shows the window with the page loaded afresh: the user started it again
        # because it was grey after 11 days open (its page alive, nothing drawn), and it came back as it was
        # (and if the page hasn't answered lately, loading it won't help: the whole window starts again)
        def show(*_):
            win.show_all()
            if silent_for() > 2 * ASK_EVERY and backend_answers(url):
                restart_self(win)
            view.load_uri(url)
            win.present()
        app.connect("activate", show)

    def key(_w, ev):
        if ev.keyval in (Gdk.KEY_q, Gdk.KEY_Q) and ev.state & Gdk.ModifierType.CONTROL_MASK:
            Gtk.main_quit()
            return True
        return False
    win.connect("key-press-event", key)
    view.connect("close", lambda *_: Gtk.main_quit())  # (the page asking to close: window.close())
    # the session ending (systemd stops the user's apps with SIGTERM), Ctrl+C, the terminal gone: quit cleanly
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, lambda *_: (Gtk.main_quit(), False)[1])
    if started_at_login():
        view.show()  # (the page loads and runs; the window shows on the next start of HHC Desktop)
    else:
        if os.environ.get("HHC_RESTARTED"):
            win.set_focus_on_map(False)  # (it comes back by itself: not over what the user is doing)
        win.show_all()
        if ws := os.environ.pop("HHC_WORKSPACE", ""):
            GLib.timeout_add(700, back_to_workspace, ws)
    Gtk.main()
    # (straight out: Python's and WebKit's own clean-up once hung here for good, and the next start waited for it)
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
