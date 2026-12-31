#!/usr/bin/env python3

import ctypes
import ctypes.util
import array
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import queue
import select
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
import warnings
from collections.abc import Callable
from typing import Literal


SKIP_EXIT = 77
START_TIMEOUT = 5.0
EVENT_TIMEOUT = 4.0

PASTE_CASE_SOURCE = "AbC🙂"
PASTE_CASE_REPLACEMENT = "aBc🙂"
PASTE_CASE_ORIGINAL = "before " + PASTE_CASE_SOURCE + " after"
PASTE_CASE_RESULT = "before " + PASTE_CASE_REPLACEMENT + " after"
PASTE_CASE_BOUNDS = (7, 7 + len(PASTE_CASE_SOURCE))

EV_SYN = 0
EV_KEY = 1
SYN_REPORT = 0
KEY_BACKSPACE = 14
KEY_TAB = 15
KEY_ENTER = 28
KEY_LEFTCTRL = 29
KEY_GRAVE = 41
KEY_LEFTSHIFT = 42
KEY_BACKSLASH = 43
KEY_C = 46
KEY_V = 47
KEY_COMMA = 51
KEY_DOT = 52
KEY_SLASH = 53
KEY_RIGHTSHIFT = 54
KEY_LEFTALT = 56
KEY_SPACE = 57
KEY_CAPSLOCK = 58
KEY_NUMLOCK = 69
KEY_KP4 = 75
KEY_KP1 = 79
KEY_KP2 = 80
KEY_KP3 = 81
KEY_KPDOT = 83
KEY_RIGHTCTRL = 97
KEY_KPSLASH = 98
KEY_RIGHTALT = 100
KEY_F8 = 66
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_END = 107
KEY_PAUSE = 119
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_Z = 44

LETTER_CODES = {
    "a": 30,
    "b": 48,
    "c": 46,
    "d": 32,
    "e": 18,
    "f": 33,
    "g": 34,
    "h": 35,
    "i": 23,
    "j": 36,
    "k": 37,
    "l": 38,
    "m": 50,
    "n": 49,
    "o": 24,
    "p": 25,
    "q": 16,
    "r": 19,
    "s": 31,
    "t": 20,
    "u": 22,
    "v": 47,
    "w": 17,
    "x": 45,
    "y": 21,
    "z": 44,
}


def process_start_time(pid: int) -> str | None:
    try:
        fields = pathlib.Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return fields[19]


class InputEvent(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_long),
        ("type", ctypes.c_ushort),
        ("code", ctypes.c_ushort),
        ("value", ctypes.c_int),
    ]


class XkbState(ctypes.Structure):
    _fields_ = [
        ("group", ctypes.c_ubyte), ("locked_group", ctypes.c_ubyte),
        ("base_group", ctypes.c_ushort), ("latched_group", ctypes.c_ushort),
        ("mods", ctypes.c_ubyte), ("base_mods", ctypes.c_ubyte),
        ("latched_mods", ctypes.c_ubyte), ("locked_mods", ctypes.c_ubyte),
        ("compat_state", ctypes.c_ubyte), ("grab_mods", ctypes.c_ubyte),
        ("compat_grab_mods", ctypes.c_ubyte), ("lookup_mods", ctypes.c_ubyte),
        ("compat_lookup_mods", ctypes.c_ubyte), ("ptr_buttons", ctypes.c_ushort),
    ]


class XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint), ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class XEvent(ctypes.Union):
    _fields_ = [("type", ctypes.c_int), ("key", XKeyEvent),
                ("padding", ctypes.c_long * 24)]


def missing_runtime() -> list[str]:
    missing = [
        name
        for name in ("bwrap", "Xvfb", "xdotool", "xclip", "setxkbmap", "xkbcomp", "xmodmap", "xprop")
        if shutil.which(name) is None
    ]
    if ctypes.util.find_library("X11") is None:
        missing.append("libX11")
    if ctypes.util.find_library("Xtst") is None:
        missing.append("libXtst")
    probe = (
        "import gi; "
        "gi.require_version('Gtk', '3.0'); "
        "gi.require_version('Gdk', '3.0'); "
        "gi.require_version('Vte', '2.91'); "
        "from gi.repository import Gtk, Gdk, Vte"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", probe],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is None or result.returncode != 0:
        missing.append("Python gi Gtk3")
    return missing


def run_in_sandbox(driver: pathlib.Path,
                   session_bridge: pathlib.Path | None = None,
                   test_script: pathlib.Path | None = None) -> int:
    absent = missing_runtime()
    if absent:
        required = os.environ.get("PUNTO_REQUIRE_EVENT_LOOP_E2E") == "1"
        prefix = "FAIL" if required else "SKIP"
        print(prefix + ": missing runtime: " + ", ".join(absent), file=sys.stderr)
        return 1 if required else SKIP_EXIT

    command = [
        shutil.which("bwrap") or "bwrap",
        "--unshare-all",
        "--uid",
        "0",
        "--gid",
        "0",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/run",
        "--dir",
        "/run/user",
        "--dir",
        "/run/user/0",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/etc",
        "--ro-bind",
        str(driver.resolve()),
        "/tmp/punto-event-loop-e2e-driver",
        "--setenv",
        "PATH",
        (os.environ["PUNTO_PROTO_TOOL_DIR"] + ":/usr/bin:/bin"
         if os.environ.get("PUNTO_PROTO_TOOL_DIR") else "/usr/bin:/bin"),
        "--setenv",
        "HOME",
        "/tmp/punto-home",
        "--setenv",
        "XDG_CONFIG_HOME",
        "/tmp/punto-home/.config",
        "--setenv",
        "XDG_RUNTIME_DIR",
        "/run/user/0",
        "--setenv",
        "GDK_BACKEND",
        "x11",
        "--setenv",
        "NO_AT_BRIDGE",
        "1",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PUNTO_EVENT_LOOP_E2E_INNER",
        "1",
        "--setenv",
        "PUNTO_E2E_OUTER_PID_NAMESPACE",
        os.readlink("/proc/self/ns/pid"),
        "--setenv",
        "PUNTO_RUNTIME_GID",
        "0",
    ]
    if session_bridge is not None:
        command.extend(("--ro-bind", str(session_bridge.resolve()),
                        "/tmp/punto-session-bridge"))
    # Build the private mount point even on hosts without Punto installed.
    for entry in sorted(pathlib.Path("/etc").iterdir()):
        if entry.name == "punto":
            continue
        if entry.is_symlink():
            command.extend(("--symlink", os.readlink(entry), str(entry)))
        else:
            command.extend(("--ro-bind", str(entry), str(entry)))
    command.extend(("--dir", "/etc/punto", "--remount-ro", "/etc",
                    "--tmpfs", "/etc/punto"))
    for variable in (
        "ASAN_OPTIONS",
        "UBSAN_OPTIONS",
        "LSAN_OPTIONS",
        "GTK_MODULES",
        "GTK_IM_MODULE",
        "GTK_IM_MODULE_FILE",
        "PUNTO_PROTO_IM_DELAY_MS",
        "PUNTO_EVENT_LOOP_E2E_TEST",
        "PUNTO_EVENT_LOOP_E2E_ORIGIN_TRACE",
        "PUNTO_EVENT_LOOP_E2E_SHARD",
        "PUNTO_E2E_CONFIG_SESSION_RACE",
        "PUNTO_REAL_LAYOUT_BRIDGE_E2E",
        "PUNTO_ACCESSIBLE_CONTEXT_E2E",
        "PUNTO_DELIVERED_PROBE",
        "PUNTO_DELIVERED_CASE",
    ):
        value = os.environ.get(variable)
        if value:
            command.extend(("--setenv", variable, value))
    if os.environ.get("PUNTO_PREPARATION_OLD_COUNTERFACTUAL") == "1":
        command.extend(("--setenv", "PUNTO_PREPARATION_OLD_COUNTERFACTUAL", "1"))
    inner = [sys.executable, str((test_script or pathlib.Path(__file__)).resolve()),
             "/tmp/punto-event-loop-e2e-driver"]
    if session_bridge is not None:
        inner.append("/tmp/punto-session-bridge")
        command.extend(("--unsetenv", "NO_AT_BRIDGE", "--unsetenv", "GTK_MODULES",
                        "--setenv", "GSETTINGS_BACKEND", "memory"))
        inner = [shutil.which("dbus-run-session") or "dbus-run-session",
                 "--", *inner]
    command.extend(inner)
    try:
        completed = subprocess.run(command, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        print("FAIL: sandboxed EventLoop GTK e2e timed out", file=sys.stderr)
        return 1
    return completed.returncode


def require_private_network_namespace() -> None:
    interfaces = {
        line.split(":", maxsplit=1)[0].strip()
        for line in pathlib.Path("/proc/net/dev")
        .read_text(encoding="ascii")
        .splitlines()[2:]
    }
    routes = (
        pathlib.Path("/proc/net/route")
        .read_text(encoding="ascii")
        .splitlines()[1:]
    )
    if interfaces != {"lo"} or routes:
        raise RuntimeError(
            "sandbox must expose only loopback and no IPv4 routes: "
            f"interfaces={sorted(interfaces)!r}, routes={len(routes)}"
        )


class NestedX11:
    def __init__(self) -> None:
        self.process: subprocess.Popen[bytes] | None = None
        self.display = ""
        self.stderr_file = tempfile.TemporaryFile()

    def start(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            self.process = subprocess.Popen(
                [
                    shutil.which("Xvfb") or "Xvfb",
                    "-noreset",
                    "-displayfd",
                    str(write_fd),
                    "-screen",
                    "0",
                    "1024x768x24",
                    "-ac",
                    "-nolisten",
                    "tcp",
                    "-extension",
                    "GLX",
                ],
                pass_fds=(write_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self.stderr_file,
            )
        except OSError:
            os.close(read_fd)
            self.stderr_file.close()
            raise
        finally:
            os.close(write_fd)

        ready, _, _ = select.select([read_fd], [], [], START_TIMEOUT)
        if not ready:
            os.close(read_fd)
            self.stop()
            raise RuntimeError("nested Xvfb startup timed out")
        number = os.read(read_fd, 32).decode("ascii", errors="strict").strip()
        os.close(read_fd)
        if not number.isdecimal() or self.process.poll() is not None:
            detail = ""
            if self.process.poll() is not None:
                self.stderr_file.seek(0)
                detail = self.stderr_file.read(4096).decode("utf-8", errors="replace")
            self.stop()
            raise RuntimeError(
                "nested Xvfb did not publish a display"
                + (f": {detail.strip()}" if detail else "")
            )
        self.display = f":{number}"

    def stop(self) -> None:
        if self.process is None:
            self.stderr_file.close()
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        self.stderr_file.close()
        self.process = None


class BlackholeX11:
    """Accept local X11 sockets without completing the handshake."""

    def __init__(self) -> None:
        self.listener: socket.socket | None = None
        self.connections: list[socket.socket] = []
        self.stop_requested = threading.Event()
        self.thread: threading.Thread | None = None
        self.path: pathlib.Path | None = None
        self.display = ""

    def start(self) -> None:
        socket_dir = pathlib.Path("/tmp/.X11-unix")
        socket_dir.mkdir(parents=True, exist_ok=True)
        for number in range(200, 256):
            path = socket_dir / f"X{number}"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(path))
            except OSError:
                listener.close()
                continue
            self.listener = listener
            self.path = path
            self.display = f":{number}"
            break
        if self.listener is None:
            raise RuntimeError("no private X11 socket number available")

        self.listener.listen(8)
        self.listener.settimeout(0.05)
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        assert self.listener is not None
        while not self.stop_requested.is_set():
            try:
                connection, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections.append(connection)

    def stop(self) -> None:
        self.stop_requested.set()
        if self.listener is not None:
            self.listener.close()
        if self.thread is not None:
            self.thread.join(timeout=1)
        for connection in self.connections:
            connection.close()
        if self.path is not None:
            self.path.unlink(missing_ok=True)


class XTestRelay:
    def __init__(self, stream, display: str) -> None:
        self.stream = stream
        self.display = display
        self.events: list[tuple[float, int, int, int]] = []
        self.events_lock = threading.Lock()
        self.output_queue: queue.Queue[tuple[int, int, int] | None] = queue.Queue()
        self.stop_requested = threading.Event()
        self.delay_next_paste = threading.Event()
        self.paste_blocked = threading.Event()
        self.permit_paste = threading.Event()
        self.blocked_at = 0.0
        self.delayed_key_release: tuple[int, float | None] | None = None
        self.key_release_blocked = threading.Event()
        self.permit_key_release = threading.Event()
        self.key_release_delivered = threading.Event()
        self.key_release_blocked_at = 0.0
        self.key_release_delivered_at = 0.0
        self.error: BaseException | None = None
        self.stopped = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.injector = threading.Thread(target=self._inject, daemon=True)

    def start(self) -> None:
        self.reader.start()
        self.injector.start()

    def arm_delayed_paste(self) -> None:
        self.delay_next_paste.set()
        self.paste_blocked.clear()
        self.permit_paste.clear()
        self.blocked_at = 0.0

    def snapshot(self) -> list[tuple[float, int, int, int]]:
        with self.events_lock:
            return list(self.events)

    def arm_delayed_key_release(self, code: int, delay: float | None = None) -> None:
        self.key_release_blocked.clear()
        self.permit_key_release.clear()
        self.key_release_delivered.clear()
        self.delayed_key_release = (code, delay)

    def _read_exact(self, size: int) -> bytes | None:
        data = bytearray()
        descriptor = self.stream.fileno()
        while len(data) < size and not self.stop_requested.is_set():
            ready, _, _ = select.select([descriptor], [], [], 0.05)
            if not ready:
                continue
            chunk = os.read(descriptor, size - len(data))
            if not chunk:
                return None if not data else bytes(data)
            data.extend(chunk)
        return bytes(data) if len(data) == size else None

    def _read(self) -> None:
        try:
            size = ctypes.sizeof(InputEvent)
            while not self.stop_requested.is_set():
                raw = self._read_exact(size)
                if raw is None:
                    break
                if len(raw) != size:
                    raise RuntimeError("truncated input_event on EventLoop stdout")
                event = InputEvent.from_buffer_copy(raw)
                observed = (event.type, event.code, event.value)
                with self.events_lock:
                    self.events.append((time.monotonic(), *observed))
                self.output_queue.put(observed)
        except BaseException as error:
            if not self.stop_requested.is_set():
                self.error = error
        finally:
            self.output_queue.put(None)

    def handle_non_key(self, event_type: int, code: int, value: int,
                       connection: int, x11) -> None:
        pass

    def handle_key_delivered(self, code: int, value: int) -> None:
        pass

    def _inject(self) -> None:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        xtst = ctypes.CDLL(ctypes.util.find_library("Xtst"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        xtst.XTestFakeKeyEvent.restype = ctypes.c_int

        connection = x11.XOpenDisplay(self.display.encode("ascii"))
        if not connection:
            self.error = RuntimeError("XTest relay could not open Xvfb")
            return
        ctrl_down = False
        keys_down: set[int] = set()
        try:
            while True:
                event = self.output_queue.get()
                if event is None:
                    return
                event_type, code, value = event
                if event_type != EV_KEY:
                    self.handle_non_key(event_type, code, value,
                                        connection, x11)
                    continue
                if (
                    code == KEY_V
                    and value == 1
                    and ctrl_down
                    and self.delay_next_paste.is_set()
                ):
                    self.delay_next_paste.clear()
                    self.blocked_at = time.monotonic()
                    self.paste_blocked.set()
                    if not self.permit_paste.wait(timeout=EVENT_TIMEOUT):
                        raise RuntimeError("delayed Ctrl+V was never released")

                pressed = value != 0
                delayed_release = (value == 0 and self.delayed_key_release is not None
                                   and self.delayed_key_release[0] == code)
                if delayed_release:
                    _, delay = self.delayed_key_release
                    self.delayed_key_release = None
                    self.key_release_blocked_at = time.monotonic()
                    self.key_release_blocked.set()
                    permitted = self.permit_key_release.wait(
                        timeout=EVENT_TIMEOUT if delay is None else delay)
                    if delay is None and not permitted:
                        raise RuntimeError("delayed key release was never permitted")
                # XTest ignores a second press of an already held key. Evdev
                # repeat is a delivered keystroke, represented by X11's pair.
                if value == 2 and code in keys_down:
                    if xtst.XTestFakeKeyEvent(connection, code + 8, False, 0) == 0:
                        raise RuntimeError(f"XTest rejected repeat release {code}")
                if xtst.XTestFakeKeyEvent(connection, code + 8, pressed, 0) == 0:
                    raise RuntimeError(f"XTest rejected evdev code {code}")
                x11.XFlush(connection)
                self.handle_key_delivered(code, value)
                if delayed_release:
                    self.key_release_delivered_at = time.monotonic()
                    self.key_release_delivered.set()
                if pressed:
                    keys_down.add(code)
                else:
                    keys_down.discard(code)
                if code in (KEY_LEFTCTRL, KEY_RIGHTCTRL):
                    ctrl_down = pressed
        except BaseException as error:
            if not self.stop_requested.is_set():
                self.error = error
        finally:
            for code in keys_down:
                xtst.XTestFakeKeyEvent(connection, code + 8, False, 0)
            x11.XFlush(connection)
            x11.XCloseDisplay(connection)

    def stop(self, break_pipe: bool = False) -> None:
        if self.stopped:
            if break_pipe and not self.stream.closed:
                self.stream.close()
            return
        self.stopped = True
        self.stop_requested.set()
        self.permit_paste.set()
        self.permit_key_release.set()
        self.reader.join(timeout=1)
        if break_pipe and not self.stream.closed:
            self.stream.close()
        self.injector.join(timeout=1)


class DesktopLayoutShortcut:
    """Private X11 stand-in for a desktop input-source shortcut manager."""

    def __init__(self, display: str, *, captured: bool = True,
                 handling_delay: float = 0.0, modifier: int = KEY_LEFTCTRL,
                 key: int = KEY_GRAVE, modifier_mask: int = 4) -> None:
        self.display = display
        self.captured = captured
        self.handling_delay = handling_delay
        self.modifier = modifier
        self.key = key
        self.modifier_mask = modifier_mask
        self.activations = 0
        self.source_index = 0
        self.enabled = True
        self.activation_limit: int | None = None
        self.focus_transition: tuple[int, int] | None = None
        self.focus_transitions = 0
        self.selection_disturbance = False
        self.selection_disturbances = 0
        self.reassert_source = False
        self.source_reassertions = 0
        self.before_activation = None
        self.block_next_activation = threading.Event()
        self.activation_started = threading.Event()
        self.permit_activation = threading.Event()
        self.source_only_next_activation = threading.Event()
        self.error: BaseException | None = None
        self.ready = threading.Event()
        self.stop_requested = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        if not self.ready.wait(timeout=START_TIMEOUT):
            raise RuntimeError("desktop layout shortcut did not start")
        if self.error is not None:
            raise self.error

    def _run(self) -> None:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint,
                                 ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int]
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XPending.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(XEvent)]
        x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                    ctypes.POINTER(XkbState)]
        x11.XkbGetState.restype = ctypes.c_int
        x11.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.c_uint]
        x11.XkbLockGroup.restype = ctypes.c_int
        x11.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                       ctypes.c_int, ctypes.c_ulong]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        xtst = ctypes.CDLL(ctypes.util.find_library("Xtst"))
        xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_int, ctypes.c_ulong]
        xtst.XTestFakeKeyEvent.restype = ctypes.c_int

        connection = x11.XOpenDisplay(self.display.encode("ascii"))
        if not connection:
            self.error = RuntimeError("desktop layout shortcut could not open Xvfb")
            self.ready.set()
            return
        root = x11.XDefaultRootWindow(connection)
        try:
            state = XkbState()
            if x11.XkbGetState(connection, 0x0100, ctypes.byref(state)) != 0:
                raise RuntimeError("desktop shortcut could not read initial XKB group")
            if state.group != self.source_index:
                raise RuntimeError("desktop source and initial XKB group differ")
            # ControlMask=4, LockMask=2, Mod2Mask=16, Mod3Mask=32,
            # GrabModeAsync=1. The suite also remaps NumLock from Mod2 to Mod3,
            # so the desktop stand-in owns both valid lock variants.
            if self.captured:
                for locks in (0, 2, 16, 18, 32, 34):
                    x11.XGrabKey(connection, self.key + 8,
                                 self.modifier_mask | locks, root,
                                 False, 1, 1)
            x11.XSync(connection, False)
            self.ready.set()
            while not self.stop_requested.is_set():
                while x11.XPending(connection):
                    event = XEvent()
                    x11.XNextEvent(connection, ctypes.byref(event))
                    if event.type != 2 or event.key.keycode != self.key + 8:
                        continue
                    if not self.enabled:
                        continue
                    if (self.activation_limit is not None and
                            self.activations >= self.activation_limit):
                        continue
                    if self.block_next_activation.is_set():
                        self.block_next_activation.clear()
                        self.activation_started.set()
                        if not self.permit_activation.wait(
                                timeout=EVENT_TIMEOUT + 8.0):
                            raise RuntimeError("blocked desktop activation was never released")
                    if self.focus_transition is not None:
                        transient, restore = self.focus_transition
                        x11.XSetInputFocus(connection, transient, 1, 0)
                        x11.XSync(connection, False)
                        self.focus_transitions += 1
                        time.sleep(0.1)
                        x11.XSetInputFocus(connection, restore, 1, 0)
                        x11.XSync(connection, False)
                    if self.selection_disturbance:
                        if (xtst.XTestFakeKeyEvent(connection, KEY_RIGHT + 8,
                                                  True, 0) == 0 or
                                xtst.XTestFakeKeyEvent(connection, KEY_RIGHT + 8,
                                                      False, 0) == 0):
                            raise RuntimeError(
                                "desktop shortcut could not disturb selection")
                        x11.XSync(connection, False)
                        self.selection_disturbances += 1
                    if self.handling_delay:
                        time.sleep(self.handling_delay)
                    if self.before_activation is not None:
                        completed = threading.Event()

                        def apply_transition():
                            try:
                                self.before_activation()
                            except BaseException as error:
                                self.error = error
                            finally:
                                completed.set()
                            return False

                        GLib.idle_add(apply_transition)
                        if not completed.wait(timeout=2.0):
                            raise RuntimeError("desktop transition callback did not complete")
                        if self.error is not None:
                            raise self.error
                    self.source_index = 1 - self.source_index
                    if not self.source_only_next_activation.is_set():
                        if x11.XkbLockGroup(connection, 0x0100,
                                            self.source_index) == 0:
                            raise RuntimeError(
                                "desktop shortcut could not switch XKB group")
                    else:
                        self.source_only_next_activation.clear()
                    x11.XSync(connection, False)
                    self.activations += 1
                if self.reassert_source:
                    state = XkbState()
                    if x11.XkbGetState(connection, 0x0100, ctypes.byref(state)) != 0:
                        raise RuntimeError("desktop owner could not observe XKB group")
                    if state.group != self.source_index:
                        if x11.XkbLockGroup(connection, 0x0100, self.source_index) == 0:
                            raise RuntimeError("desktop owner could not reassert its source")
                        x11.XSync(connection, False)
                        self.source_reassertions += 1
                time.sleep(0.001)
        except BaseException as error:
            if not self.stop_requested.is_set():
                self.error = error
        finally:
            self.ready.set()
            x11.XCloseDisplay(connection)

    def stop(self) -> None:
        if not self.thread.is_alive():
            if self.error is not None:
                raise self.error
            return
        self.stop_requested.set()
        self.permit_activation.set()
        self.thread.join(timeout=1)
        if self.thread.is_alive():
            raise RuntimeError("desktop layout shortcut did not stop")
        if self.error is not None:
            raise self.error

    def align_source(self, group: int) -> None:
        if group not in (0, 1):
            raise ValueError("desktop source group must be 0 or 1")
        self.source_index = group

    def arm_blocked_activation(self) -> None:
        self.activation_started.clear()
        self.permit_activation.clear()
        self.block_next_activation.set()

    def arm_source_only_activation(self) -> None:
        self.source_only_next_activation.set()


class EventLoopHarness:
    def __init__(
        self,
        driver: pathlib.Path,
        display: str,
        extra_environment: dict[str, str] | None = None,
        relay_class: type[XTestRelay] = XTestRelay,
    ) -> None:
        self.stopped = False
        environment = os.environ.copy()
        if extra_environment:
            environment.update(extra_environment)
        self.process = subprocess.Popen(
            [str(driver)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        assert self.process.stdout is not None
        assert self.process.stderr is not None
        self.relay = relay_class(self.process.stdout, display)
        self.relay.start()
        self.stderr = bytearray()
        self.stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self.stderr_thread.start()

    def _drain_stderr(self) -> None:
        assert self.process.stderr is not None
        descriptor = self.process.stderr.fileno()
        while True:
            chunk = os.read(descriptor, 4096)
            if not chunk:
                return
            self.stderr.extend(chunk)

    def diagnostic(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")[-4000:]

    def send_events(self, events: list[tuple[int, int, int]]) -> None:
        if self.process.stdin is None:
            raise RuntimeError("EventLoop stdin is closed")
        payload = bytearray()
        for event_type, code, value in events:
            event = InputEvent(0, 0, event_type, code, value)
            payload.extend(bytes(event))
        view = memoryview(payload)
        while view:
            written = os.write(self.process.stdin.fileno(), view)
            if written <= 0:
                raise RuntimeError("EventLoop stdin write made no progress")
            view = view[written:]

    def send_key(self, code: int, shifted: bool = False) -> None:
        events: list[tuple[int, int, int]] = []
        if shifted:
            events.extend(((EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0)))
        events.extend(
            (
                (EV_KEY, code, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, code, 0),
                (EV_SYN, SYN_REPORT, 0),
            )
        )
        if shifted:
            events.extend(((EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)))
        self.send_events(events)

    def type_word(self, text: str) -> None:
        for character in text:
            self.send_key(LETTER_CODES[character.lower()], character.isupper())

    def hotkey(self, modifier: int, repeat: bool) -> None:
        events = [
            (EV_KEY, modifier, 1),
            (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_PAUSE, 1),
            (EV_SYN, SYN_REPORT, 0),
        ]
        if repeat:
            events.extend(((EV_KEY, KEY_PAUSE, 2), (EV_SYN, SYN_REPORT, 0)))
        events.extend(
            (
                (EV_KEY, KEY_PAUSE, 0),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, modifier, 0),
                (EV_SYN, SYN_REPORT, 0),
            )
        )
        self.send_events(events)

    def wait_ready(self, pump) -> None:
        deadline = time.monotonic() + START_TIMEOUT
        last_error = "IPC socket absent"
        while time.monotonic() < deadline:
            pump()
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"EventLoop exited during startup: {self.process.returncode}\n"
                    + self.diagnostic()
                )
            try:
                response = ipc_request(b"STATS\n", timeout=0.5)
                if b"x11_health=ready" in response:
                    return
                last_error = response.decode("ascii", errors="replace").strip()
            except (FileNotFoundError, ConnectionRefusedError, socket.timeout) as error:
                last_error = str(error)
            time.sleep(0.01)
        raise RuntimeError(
            f"EventLoop X11 readiness timed out: {last_error}\n" + self.diagnostic()
        )

    def break_output(self) -> None:
        self.relay.stop(break_pipe=True)

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self.relay.permit_paste.set()
        self.relay.permit_key_release.set()
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        self.relay.stop()
        self.stderr_thread.join(timeout=1)
        if self.process.stdout is not None and not self.process.stdout.closed:
            self.process.stdout.close()
        if self.process.stderr is not None and not self.process.stderr.closed:
            self.process.stderr.close()


def ipc_request(command: bytes, timeout: float = EVENT_TIMEOUT, *, pump=None) -> bytes:
    return ipc_request_at("/run/punto.sock", command, timeout, pump=pump)


def ipc_request_at(path: str, command: bytes, timeout: float = EVENT_TIMEOUT,
                   *, pump=None) -> bytes:
    deadline = time.monotonic() + timeout if pump is not None else None

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("foreground IPC deadline expired")
        return left

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(remaining() if pump is not None else timeout)
        client.connect(path)
        if pump is not None:
            client.settimeout(remaining())
        client.sendall(command)
        if pump is not None:
            client.setblocking(False)
        response = bytearray()
        while b"\n" not in response:
            if pump is not None:
                # This process also serves the editor's AT-SPI requests.
                if not select.select([client], [], [], min(0.0005, remaining()))[0]:
                    pump()
                    remaining()
                    continue
                remaining()
            chunk = client.recv(512)
            if not chunk:
                break
            response.extend(chunk)
        if pump is not None:
            remaining()
        return bytes(response)


Gtk = None
Gdk = None
Vte = None
GLib = None
Gio = None
SESSION_BRIDGE = None


class RealLayoutBridgeFixture:
    """Private D-Bus endpoint that performs the adapter's XKB side effect."""

    EXTENSION_ID = "11" * 16
    LEASE_ID = "44" * 16

    def __init__(self, display: str) -> None:
        self.display = display
        self.role = 0
        self.state_generation = 8
        self.switches = 0
        self.suppress_xkb_once = False
        self.bound_helper: str | None = None
        self.operation_key: tuple[object, ...] | None = None
        self.operation_result: object | None = None
        self.hold_switch_reply = False
        self.hold_operation_reply = False
        self.switch_committed = threading.Event()
        self.operation_queried = threading.Event()
        self.switch_committed_us = 0
        self.switch_deadline_us = 0
        self.pending_invocations: list[object] = []
        self.hold_state_once = False
        self.state_requested = threading.Event()
        self.pending_state_invocation: object | None = None
        self.before_activation = None
        self.source_reassertions = 0
        self.reassert_timer = None
        self.error: BaseException | None = None
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = self.connection.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "RequestName",
            GLib.Variant("(su)", ("org.gnome.Shell", 4)),
            GLib.VariantType("(u)"), Gio.DBusCallFlags.NO_AUTO_START,
            1000, None)
        if reply.unpack()[0] != 1:
            raise RuntimeError("real layout fixture could not own Shell name")
        protocol = pathlib.Path(__file__).resolve().parents[1] / "protocol" / "punto-dbus-v1.xml"
        node = Gio.DBusNodeInfo.new_for_xml(protocol.read_text(encoding="ascii"))
        interface = node.lookup_interface("org.punto.Switcher.InputSource1")
        if interface is None:
            raise RuntimeError("layout bridge protocol interface missing")
        self.registration = self.connection.register_object(
            "/org/punto/Switcher/InputSource1", interface,
            self._call, None, None)

    def _lock_group(self, group: int) -> None:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.c_uint]
        x11.XkbLockGroup.restype = ctypes.c_int
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.display.encode("ascii"))
        if not connection:
            raise RuntimeError("layout bridge fixture could not open Xvfb")
        try:
            if x11.XkbLockGroup(connection, 0x0100, group) == 0:
                raise RuntimeError("layout bridge fixture could not lock group")
            x11.XSync(connection, False)
        finally:
            x11.XCloseDisplay(connection)

    def _operation(self, outcome: int, digest: str) -> object:
        return GLib.Variant(
            "(usstty)", (outcome, self.EXTENSION_ID, digest, 7,
                          self.state_generation, self.role))

    def _call(self, _connection, _sender, _path, _interface, method,
              parameters, invocation) -> None:
        values = parameters.unpack()
        if method == "BindHelper":
            self.bound_helper = values[0]
            invocation.return_value(GLib.Variant(
                "(us)", (0, self.EXTENSION_ID)))
            return
        if method == "GetState":
            if self.hold_state_once:
                self.hold_state_once = False
                self.pending_state_invocation = invocation
                self.state_requested.set()
                return
            invocation.return_value(GLib.Variant(
                "(ussttty)", (0, self.EXTENSION_ID, self.LEASE_ID,
                               GLib.get_monotonic_time() + 30_000_000,
                               7, self.state_generation, self.role)))
            return
        if method == "Switch":
            unresolved = pathlib.Path("/run/punto-e2e-force-layout-bridge-unresolved")
            if unresolved.exists():
                unresolved.unlink()
                self.operation_key = values[1:6]
                self.operation_result = self._operation(22, values[5])
                invocation.return_value(self.operation_result)
                return
            target = values[10]
            if self.before_activation is not None:
                try:
                    self.before_activation()
                except BaseException as error:
                    self.error = error
                    invocation.return_dbus_error("org.punto.Test.FixtureError", str(error))
                    return
            self.role = target
            self.state_generation += 1
            self.switches += 1
            self.operation_key = values[1:6]
            if self.suppress_xkb_once:
                self.suppress_xkb_once = False
            else:
                self._lock_group(target)
            self.operation_result = self._operation(1, values[5])
            if self.hold_switch_reply:
                self.switch_deadline_us = values[6]
                self.switch_committed_us = GLib.get_monotonic_time()
                self.pending_invocations.append(invocation)
                self.switch_committed.set()
                return
            invocation.return_value(self.operation_result)
            return
        if method == "GetOperation":
            if (values[0] == self.bound_helper and
                    values[1:6] == self.operation_key and
                    self.operation_result is not None):
                self.operation_queried.set()
                if self.hold_operation_reply:
                    self.pending_invocations.append(invocation)
                    return
                invocation.return_value(self.operation_result)
            else:
                invocation.return_value(self._operation(18, values[5]))
            return
        invocation.return_value(self._operation(18, values[5]))

    def arm_result_loss(self) -> None:
        self.switch_committed.clear()
        self.operation_queried.clear()
        self.switch_committed_us = 0
        self.switch_deadline_us = 0
        self.hold_switch_reply = True
        self.hold_operation_reply = True

    def release_result_loss(self) -> None:
        self.hold_switch_reply = False
        self.hold_operation_reply = False
        self.pending_invocations.clear()

    def release_state(self) -> None:
        if self.pending_state_invocation is None:
            raise RuntimeError("no held GetState invocation")
        invocation = self.pending_state_invocation
        self.pending_state_invocation = None
        invocation.return_value(GLib.Variant(
            "(ussttty)", (0, self.EXTENSION_ID, self.LEASE_ID,
                           GLib.get_monotonic_time() + 30_000_000,
                           7, self.state_generation, self.role)))

    def close(self) -> None:
        self.stop_reasserting()
        self.connection.unregister_object(self.registration)
        self.connection.close_sync(None)

    def start_reasserting(self, observe_group) -> None:
        self.stop_reasserting()
        self.source_reassertions = 0

        def reassert():
            try:
                if observe_group() != self.role:
                    self._lock_group(self.role)
                    self.source_reassertions += 1
                self.reassert_timer = GLib.timeout_add(2, reassert)
                return False
            except BaseException as error:
                self.error = error
                self.reassert_timer = None
                return False

        self.reassert_timer = GLib.timeout_add(2, reassert)

    def stop_reasserting(self) -> None:
        if self.reassert_timer is not None:
            GLib.source_remove(self.reassert_timer)
            self.reassert_timer = None
        if self.error is not None:
            raise self.error


class EventLoopGtkE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if (
            pathlib.Path("/run/systemd/private").exists()
            or pathlib.Path("/run/dbus/system_bus_socket").exists()
        ):
            raise RuntimeError("test must run without host systemd/system bus")
        if pathlib.Path("/run/service").exists():
            raise RuntimeError("test must run without host service supervision tree")
        if pathlib.Path("/run/punto.sock").exists():
            raise RuntimeError("private /run unexpectedly contains punto.sock")

        pathlib.Path("/run/user/0").mkdir(parents=True, mode=0o700, exist_ok=True)
        pathlib.Path("/run/user/0").chmod(0o700)
        config_dir = pathlib.Path("/tmp/punto-home/.config/punto")
        config_dir.mkdir(parents=True, mode=0o700)
        pathlib.Path("/tmp/punto-home/.Xauthority").write_bytes(b"")
        pathlib.Path("/tmp/punto-home/.Xauthority").chmod(0o600)
        (config_dir / "config.yaml").write_text(
            "hotkey:\n"
            "  modifier: leftctrl\n"
            "  key: grave\n"
            "auto_switch:\n"
            "  enabled: true\n"
            "  threshold: 3.5\n"
            "  min_word_len: 2\n"
            "  min_score: 5.0\n"
            "  max_rollback_words: 5\n"
            "  typo_correction_enabled: false\n"
            "  max_typo_diff: 2\n"
            "  sticky_shift_correction_enabled: false\n"
            "sound:\n"
            "  enabled: false\n"
            "logging:\n"
            "  level: error\n"
            "runtime:\n"
            "  analysis_threads: 1\n"
            "  max_analysis_threads_per_daemon: 1\n",
            encoding="utf-8",
        )

        cls.x11 = NestedX11()
        cls.x11.start()
        cls.addClassCleanup(cls.x11.stop)
        os.environ["DISPLAY"] = cls.x11.display
        os.environ["XAUTHORITY"] = "/tmp/punto-home/.Xauthority"

        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XInitThreads.restype = ctypes.c_int
        if x11.XInitThreads() == 0:
            raise RuntimeError("XInitThreads failed before GTK initialization")

        global Gtk, Gdk, Vte, GLib, Gio
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("Vte", "2.91")
        from gi.repository import GLib as imported_glib
        from gi.repository import Gio as imported_gio

        GLib = imported_glib
        Gio = imported_gio
        cls.real_layout_bridge = None
        cls.helper_layout_bridge = None
        cls.session_bridge_process = None
        if os.environ.get("PUNTO_REAL_LAYOUT_BRIDGE_E2E") == "1" and SESSION_BRIDGE is None:
            raise RuntimeError("real layout bridge helper was not provided")
        if SESSION_BRIDGE is not None:
            cls.helper_layout_bridge = RealLayoutBridgeFixture(cls.x11.display)
            if os.environ.get("PUNTO_REAL_LAYOUT_BRIDGE_E2E") == "1":
                cls.real_layout_bridge = cls.helper_layout_bridge
            environment = os.environ.copy()
            environment["XDG_RUNTIME_DIR"] = "/run/user/0"
            state_directory = pathlib.Path("/tmp/punto-helper-state")
            state_directory.mkdir(mode=0o700)
            environment["STATE_DIRECTORY"] = str(state_directory)
            # This helper test binary supplies logind/proc fixtures. Real peer
            # admission is covered separately outside the private user namespace.
            proc_root = pathlib.Path("/tmp/punto-helper-auth")
            (proc_root / "self").mkdir(parents=True, exist_ok=True)
            (proc_root / "self" / "uid_map").write_text("0 0 4294967295\n")
            environment["PUNTO_TEST_PROC_ROOT"] = str(proc_root)
            cls.session_bridge_environment = environment
            cls.session_bridge_process = subprocess.Popen(
                [str(SESSION_BRIDGE)], env=environment,
                stdout=subprocess.PIPE, stderr=None, text=True)
            descriptor = pathlib.Path(
                "/run/user/0/punto/session-bridge.json")
            deadline = time.monotonic() + START_TIMEOUT
            while time.monotonic() < deadline and not descriptor.exists():
                GLib.MainContext.default().iteration(False)
                if cls.session_bridge_process.poll() is not None:
                    stdout, stderr = cls.session_bridge_process.communicate()
                    raise RuntimeError(
                        f"session bridge exited early: {stdout!r} {stderr!r}")
                time.sleep(0.005)
            if not descriptor.exists():
                raise RuntimeError("session bridge descriptor was not published")

        from gi.repository import Gdk as imported_gdk
        from gi.repository import Gtk as imported_gtk
        from gi.repository import Vte as imported_vte
        Gtk = imported_gtk
        Gdk = imported_gdk
        Vte = imported_vte
        initialized, _ = Gtk.init_check([])
        if not initialized:
            raise RuntimeError("GTK could not open nested Xvfb")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.session_bridge_process is not None:
            cls.session_bridge_process.send_signal(signal.SIGTERM)
            cls.session_bridge_process.wait(timeout=3)
            if cls.session_bridge_process.returncode != 0:
                stdout, stderr = cls.session_bridge_process.communicate()
                raise RuntimeError(
                    f"session bridge teardown failed: {stdout!r} {stderr!r}")
        if cls.helper_layout_bridge is not None:
            cls.helper_layout_bridge.close()
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def setUp(self) -> None:
        subprocess.run(
            ["setxkbmap", "-display", self.x11.display, "-option", "", "-layout", "us"],
            check=True,
            timeout=3,
        )
        # Replacing the map does not clear the locked group left by a previous
        # correction. Reset server state, not just the map, between scenarios.
        self.lock_keyboard_group(0)
        self.keyboard_locks(0)
        if self.real_layout_bridge is None:
            self.layout_shortcut = DesktopLayoutShortcut(self.x11.display)
            self.layout_shortcut.start()
            self.addCleanup(self.layout_shortcut.stop)
            self.filter_shortcut_grab_focus = True
            self.shortcut_grab_focus_events = []
            self._install_shortcut_focus_filter()
        else:
            self.layout_shortcut = None
            self.real_layout_bridge.role = 0
            self.real_layout_bridge.before_activation = None
            self.real_layout_bridge.error = None
            self.addCleanup(self.real_layout_bridge.stop_reasserting)
            self.addCleanup(setattr, self.real_layout_bridge, "before_activation", None)
        # The outer bwrap gives this suite a private /run. Start each case with
        # a fresh control-plane epoch after the prior harness has been stopped.
        for runtime_name in ("punto-control.state", "punto-control.lock"):
            pathlib.Path("/run", runtime_name).unlink(missing_ok=True)
        for exclusion_name in ("undo_exclusions.txt", ".undo_exclusions.txt.lock"):
            pathlib.Path("/etc/punto", exclusion_name).unlink(missing_ok=True)
        self.window = Gtk.Window(title="punto-event-loop-e2e")
        self.addCleanup(self._destroy_window)
        self.window.set_wmclass("gedit", "Gedit")
        self.entry = Gtk.Entry()
        self.window.add(self.entry)
        self.key_events: list[tuple[str, str | None, float]] = []
        self.entry.connect("key-press-event", self._record_key, "press")
        self.entry.connect("key-release-event", self._record_key, "release")
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(
            lambda: self.window.get_window() is not None,
            "GTK window realization",
        )
        xid = self.window.get_window().get_xid()
        self.xdo("windowfocus", "--sync", str(xid))
        self.publish_active_window(xid)
        self.pump_until(self.entry.has_focus, "GTK entry focus")

        # The production manager subscribes after desktop applications already
        # own selections. Keep both owners live before EventLoop starts so every
        # scenario exercises timestamp-fenced startup baselining.
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "startup clipboard baseline")
        self.set_selection(Gdk.SELECTION_PRIMARY, "startup primary baseline")

        harness_environment: dict[str, str] = {}
        history_limits = {
            "test_word_history_bound_one_survives_no_correction_stream": 1,
            "test_word_history_bound_five_survives_no_correction_stream": 5,
            "test_history_rollover_keeps_newest_delayed_observation": 1,
            "test_raw_candidate_bound_one_keeps_newest_delayed_word": 1,
            "test_raw_candidate_bound_five_keeps_newest_delayed_word": 5,
            "test_contextual_single_letter_uses_both_neighbors": 2,
            "test_contextual_single_letter_after_backspace": 2,
            "test_undo_keeps_right_neighbor_after_contextual_edit": 2,
            "test_contextual_single_letter_and_following_word_correct_serially": 2,
            "test_contextual_single_letter_after_corrected_right_keeps_ru_layout": 2,
            "test_contextual_single_letter_requires_history_capacity": 1,
            "test_contextual_single_letter_ignores_ordinary_minimum": 2,
        }
        if self._testMethodName in history_limits:
            path = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
            original = path.read_text(encoding="utf-8")
            self.addCleanup(path.write_text, original, encoding="utf-8")
            path.write_text(
                original.replace(
                    "  max_rollback_words: 5\n",
                    f"  max_rollback_words: {history_limits[self._testMethodName]}\n",
                ),
                encoding="utf-8",
            )
        if self._testMethodName == "test_vte_reopen_after_multiword_case_correction":
            path = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
            original = path.read_text(encoding="utf-8")
            self.addCleanup(path.write_text, original, encoding="utf-8")
            path.write_text(original.replace("sticky_shift_correction_enabled: false",
                                             "sticky_shift_correction_enabled: true"),
                            encoding="utf-8")
        if self._testMethodName == "test_contextual_single_letter_ignores_ordinary_minimum":
            path = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
            original = path.read_text(encoding="utf-8")
            self.addCleanup(path.write_text, original, encoding="utf-8")
            path.write_text(original.replace("  min_word_len: 2\n", "  min_word_len: 8\n"),
                            encoding="utf-8")
        if self._testMethodName == "test_initial_user_config_sets_auto_default":
            path = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
            original = path.read_text(encoding="utf-8")
            self.addCleanup(path.write_text, original, encoding="utf-8")
            path.write_text(
                original.replace("enabled: true", "enabled: false", 1),
                encoding="utf-8",
            )
        if self._testMethodName in {
            "test_auto_candidate_delimiter_bypasses_unresponsive_x11",
            "test_ru_layout_snapshot_drives_analysis_without_input_x11",
            "test_keyboard_observation_stall_keeps_input_live_and_recovers",
        }:
            blackhole = BlackholeX11()
            blackhole.start()
            self.addCleanup(blackhole.stop)
            self.blackhole = blackhole
            harness_environment["PUNTO_E2E_PROBE_DISPLAY"] = blackhole.display
        if self._testMethodName == "test_blocking_config_io_keeps_input_responsive":
            pathlib.Path("/run/punto-e2e-stuck-config-ready").unlink(missing_ok=True)
            harness_environment["PUNTO_E2E_STUCK_CONFIG"] = "1"
        if self._testMethodName in {
            "test_session_config_reload_retries_after_obsolete_load",
            "test_config_completion_does_not_override_newer_status",
            "test_post_cleanup_right_session_change_invalidates_receipt",
        }:
            for marker_name in (
                "punto-e2e-switch-session",
                "punto-e2e-new-session-observed",
                "punto-e2e-new-session-committed",
                "punto-e2e-old-config-ready",
                "punto-e2e-release-old-config",
                "punto-e2e-new-config-loaded",
            ):
                pathlib.Path("/run", marker_name).unlink(missing_ok=True)
            release = pathlib.Path("/run/punto-e2e-release-old-config")
            self.addCleanup(release.touch, exist_ok=True)
            if self._testMethodName == (
                "test_post_cleanup_right_session_change_invalidates_receipt"
            ):
                release.touch(mode=0o600)
            harness_environment["PUNTO_E2E_CONFIG_SESSION_RACE"] = "1"
        if self._testMethodName == (
            "test_ru_layout_snapshot_drives_analysis_without_input_x11"
        ):
            harness_environment["PUNTO_E2E_OBSERVED_LAYOUT"] = "1"
        if self._testMethodName == (
            "test_twenty_six_initial_failures_recover_from_zero_dispatches"
        ):
            harness_environment["PUNTO_E2E_DIRECT_LAYOUT_SWITCH"] = "1"
        self.harness = EventLoopHarness(
            DRIVER, self.x11.display, harness_environment or None,
            relay_class=getattr(self, "relay_class", XTestRelay),
        )
        self.addCleanup(self.harness.stop)
        self.harness.wait_ready(self.pump_once)

    def _install_shortcut_focus_filter(self) -> None:
        class FocusChange(ctypes.Structure):
            _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong),
                        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
                        ("window", ctypes.c_ulong), ("mode", ctypes.c_int),
                        ("detail", ctypes.c_int)]

        class GenericCookie(ctypes.Structure):
            _fields_ = FocusChange._fields_[:4] + [
                ("extension", ctypes.c_int), ("evtype", ctypes.c_int),
                ("cookie", ctypes.c_uint), ("data", ctypes.c_void_p)]

        class XIFocusChange(ctypes.Structure):
            _fields_ = FocusChange._fields_[:4] + [
                ("extension", ctypes.c_int), ("evtype", ctypes.c_int),
                ("time", ctypes.c_ulong), ("deviceid", ctypes.c_int),
                ("sourceid", ctypes.c_int), ("detail", ctypes.c_int),
                ("root", ctypes.c_ulong), ("event", ctypes.c_ulong),
                ("child", ctypes.c_ulong), ("root_x", ctypes.c_double),
                ("root_y", ctypes.c_double), ("event_x", ctypes.c_double),
                ("event_y", ctypes.c_double), ("mode", ctypes.c_int)]

        gdk = ctypes.CDLL(ctypes.util.find_library("gdk-3"))
        xlib = ctypes.CDLL(ctypes.util.find_library("X11"))
        xlib.XQueryExtension.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                       ctypes.POINTER(ctypes.c_int),
                                       ctypes.POINTER(ctypes.c_int),
                                       ctypes.POINTER(ctypes.c_int)]
        xi_opcode = ctypes.c_int()
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p)

        @callback_type
        def filter_focus(raw_event, _event, _data):
            event = ctypes.cast(raw_event, ctypes.POINTER(FocusChange)).contents
            mode = event.mode if event.type in (9, 10) else None
            if event.type == 35:
                cookie = ctypes.cast(raw_event, ctypes.POINTER(GenericCookie)).contents
                if cookie.evtype in (9, 10) and cookie.data:
                    if not xi_opcode.value:
                        event_base, error_base = ctypes.c_int(), ctypes.c_int()
                        xlib.XQueryExtension(cookie.display, b"XInputExtension",
                                            ctypes.byref(xi_opcode),
                                            ctypes.byref(event_base), ctypes.byref(error_base))
                    if cookie.extension == xi_opcode.value:
                        mode = ctypes.cast(cookie.data,
                                           ctypes.POINTER(XIFocusChange)).contents.mode
            if mode in (1, 2):
                self.shortcut_grab_focus_events.append((event.type, mode))
                # The legacy grab stand-in must not add focus loss absent from the real bridge.
                if self.filter_shortcut_grab_focus:
                    return 2
            return 0

        for name in ("gdk_window_add_filter", "gdk_window_remove_filter"):
            getattr(gdk, name).argtypes = [ctypes.c_void_p, callback_type, ctypes.c_void_p]
            getattr(gdk, name).restype = None
        gdk.gdk_window_add_filter(None, filter_focus, None)
        self.addCleanup(gdk.gdk_window_remove_filter, None, filter_focus, None)

    def _destroy_window(self) -> None:
        if self.window is None:
            return
        self.window.destroy()
        self.window = None
        self.pump_for(0.02)

    def _record_key(self, _widget, event, phase: str) -> bool:
        self.key_events.append((phase, Gdk.keyval_name(event.keyval), time.monotonic()))
        return False

    def pump_once(self) -> None:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def pump_interval(self) -> None:
        loop = GLib.MainLoop()
        GLib.timeout_add(2, loop.quit)
        loop.run()

    def pump_for(self, duration: float) -> None:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            self.pump_once()
            self.pump_interval()

    def pump_until(
        self, predicate, description: str, timeout: float = EVENT_TIMEOUT
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump_once()
            if predicate():
                return
            if hasattr(self, "harness") and self.harness.relay.error is not None:
                raise self.harness.relay.error
            if (getattr(self, "layout_shortcut", None) is not None and
                    self.layout_shortcut.error is not None):
                raise self.layout_shortcut.error
            if (self.real_layout_bridge is not None and
                    self.real_layout_bridge.error is not None):
                raise self.real_layout_bridge.error
            self.pump_interval()
        diagnostic = ""
        if hasattr(self, "harness"):
            diagnostic = self.harness.stderr[-32000:].decode("utf-8", errors="replace")
            diagnostic += f"\nprocess={self.harness.process.poll()}"
            diagnostic += f"\nrelay={self.harness.relay.snapshot()[-40:]}"
        if hasattr(self, "browser_state"):
            try:
                diagnostic += f"\nbrowser={self.browser_state()!r}"
            except Exception as error:
                diagnostic += f"\nbrowser_state_error={error!r}"
        diagnostic += f"\neditor={self.entry.get_text()!r} keys={self.key_events[-20:]}"
        self.fail(f"timed out waiting for {description}\n{diagnostic}")

    def xdo(self, *arguments: str) -> str:
        result = subprocess.run(
            [shutil.which("xdotool") or "xdotool", *arguments],
            env={"DISPLAY": self.x11.display, "PATH": "/usr/bin:/bin"},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=EVENT_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.strip())
        return result.stdout.strip()

    def pointer_position(self) -> tuple[int, int]:
        fields = dict(line.split("=", 1) for line in
                      self.xdo("getmouselocation", "--shell").splitlines())
        return int(fields["X"]), int(fields["Y"])

    def publish_active_window(self, xid: int) -> None:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        root = x11.XDefaultRootWindow(connection)
        prop = x11.XInternAtom(connection, b"_NET_ACTIVE_WINDOW", 0)
        window_type = x11.XInternAtom(connection, b"WINDOW", 0)
        value = (ctypes.c_ulong * 1)(xid)
        x11.XChangeProperty(
            connection,
            root,
            prop,
            window_type,
            32,
            0,
            ctypes.cast(value, ctypes.c_void_p),
            1,
        )
        x11.XSync(connection, 0)
        x11.XCloseDisplay(connection)
        self.assertEqual(self.xdo("getwindowfocus"), str(xid))

    def selection_owner(self, name: str = "PRIMARY") -> int:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XGetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XGetSelectionOwner.restype = ctypes.c_ulong
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        try:
            atom = x11.XInternAtom(connection, name.encode("ascii"), 0)
            return x11.XGetSelectionOwner(connection, atom)
        finally:
            x11.XCloseDisplay(connection)

    def set_selection(self, atom, text: str) -> None:
        Gtk.Clipboard.get(atom).set_text(text, -1)
        Gdk.flush()
        self.pump_for(0.02)
        selection = "primary" if atom == Gdk.SELECTION_PRIMARY else "clipboard"
        reader = subprocess.Popen(
            ["xclip", "-selection", selection, "-out"],
            env={"DISPLAY": self.x11.display, "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.pump_until(
            lambda: reader.poll() is not None,
            f"external {selection} fixture read",
        )
        stdout, stderr = reader.communicate(timeout=1)
        self.assertEqual(reader.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout.decode("utf-8"), text)

    def selection_text(self, atom) -> str | None:
        values: list[str | None] = []
        Gtk.Clipboard.get(atom).request_text(
            lambda _clipboard, text, _data: values.append(text), None
        )
        self.pump_until(lambda: bool(values), "selection text")
        return values[0]

    def external_selection_text(self, selection: str = "clipboard") -> str:
        reader = subprocess.Popen(
            ["xclip", "-selection", selection, "-out"],
            env={"DISPLAY": self.x11.display, "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.pump_until(
            lambda: reader.poll() is not None,
            f"external {selection} read",
        )
        stdout, stderr = reader.communicate(timeout=1)
        self.assertEqual(reader.returncode, 0, stderr.decode(errors="replace"))
        return stdout.decode("utf-8")

    def output_count(self, code: int, value: int = 1) -> int:
        return sum(
            event_type == EV_KEY and event_code == code and event_value == value
            for _, event_type, event_code, event_value in self.harness.relay.snapshot()
        )

    def wait_event_loop_idle(self, description: str) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(EVENT_TIMEOUT)
            client.connect("/run/punto.sock")
            client.sendall(b"GET_STATUS\n")
            self.pump_until(
                lambda: bool(select.select([client], [], [], 0)[0]), description
            )
            self.assertIn(client.recv(512), (b"OK ENABLED\n", b"OK DISABLED\n"))

    def pump_stats_once(self) -> None:
        if Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def stats_fields(self) -> tuple[bytes, dict[str, str]]:
        if getattr(self, "_stats_wait_active", False):
            raise RuntimeError("nested foreground STATS wait")
        self._stats_wait_active = True
        try:
            response = ipc_request(b"STATS\n", timeout=0.5,
                                   pump=self.pump_stats_once)
        finally:
            self._stats_wait_active = False
        parts = response.decode("ascii", errors="strict").strip().split()
        self.assertGreater(len(parts), 1)
        self.assertEqual(parts[0], "OK")
        return response, dict(part.split("=", 1) for part in parts[1:])

    def wait_word_dispatches(self, expected: int, description: str, *,
                             ready: Callable[[], bool] | None = None) -> None:
        def dispatch_count_reached() -> bool:
            try:
                count = int(self.stats_fields()[1]["word_dispatches"])
            except (ConnectionRefusedError, FileNotFoundError,
                    TimeoutError, socket.timeout):
                return False
            return count == expected and (ready is None or ready())

        self.pump_until(dispatch_count_reached, description)

    def wait_analysis_ready(self) -> None:
        def diagnostic_analysis_ready() -> bool:
            _, fields = self.stats_fields()
            return (
                fields["config_pending"] == "0"
                and fields["config_result"] == "ok"
                and fields["analysis_health"] == "ready"
                and fields["worker_threads"] == "1"
                and fields["x11_health"] == "ready"
            )

        self.pump_until(diagnostic_analysis_ready, "initialized diagnostic analysis")

    def assert_no_correction_history_is_bounded(self, limit: int) -> None:
        self.prepare_word_editor()
        analyzed = int(self.stats_fields()[1]["analyzed"])
        word_count = 64
        for index in range(word_count):
            self.harness.type_word("hello")
            self.harness.send_key(KEY_SPACE)
            analyzed += 1
            self.pump_until(
                lambda: int(self.stats_fields()[1]["analyzed"]) >= analyzed,
                f"NoCorrection result {index + 1}",
            )
            fields = self.stats_fields()[1]
            self.assertLessEqual(int(fields["history_words"]), limit)
            self.assertLessEqual(int(fields["history_max_words"]), limit)

        prefix = "hello " * word_count
        self.assertEqual(self.entry.get_text(), prefix)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == prefix + "привет ",
            "automatic correction after bounded NoCorrection stream",
        )
        self.assertEqual(self.entry.get_position(), len(prefix + "привет "))
        self.harness.type_word("a")
        self.pump_until(
            lambda: self.entry.get_text() == prefix + "привет ф",
            "physical input after bounded-history correction",
        )

    def test_word_history_bound_one_survives_no_correction_stream(self) -> None:
        self.assert_no_correction_history_is_bounded(1)

    def test_word_history_bound_five_survives_no_correction_stream(self) -> None:
        self.assert_no_correction_history_is_bounded(5)

    def test_history_rollover_keeps_newest_delayed_observation(self) -> None:
        self.prepare_word_editor()
        ready, release = self.arm_keyboard_observation(hold=True)
        self.harness.type_word("hello")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(ready.exists, "oldest word observation held")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "hello ghbdtn ",
            "newest word entered across history rollover",
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["history_words"], "1")
        self.assertEqual(fields["history_max_words"], "1")
        release.touch(mode=0o600)
        self.pump_until(lambda: not release.exists(), "old observation released")
        self.pump_until(
            lambda: self.entry.get_text() == "hello привет ",
            "newest delayed observation remains correctable",
        )
        self.assertEqual(self.entry.get_position(), len("hello привет "))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def assert_raw_candidate_queue_is_bounded(self, limit: int) -> None:
        self.prepare_word_editor()
        ready, release = self.arm_keyboard_observation(hold=True)
        source_words = ["ghbdtn"] + ["hello"] * 7 + ["ghbdtn"]
        self.harness.type_word(source_words[0])
        self.harness.send_key(KEY_SPACE)
        self.pump_until(ready.exists, "old raw candidate observation held")

        for word in source_words[1:]:
            self.harness.type_word(word)
            self.harness.send_key(KEY_SPACE)
        source_text = " ".join(source_words) + " "
        self.pump_until(lambda: self.entry.get_text() == source_text,
                        "raw candidate burst entered without analysis waits")

        fields = self.stats_fields()[1]
        self.assertLessEqual(int(fields["history_words"]), limit)
        self.assertLessEqual(int(fields["raw_queued_candidates"]), limit)
        self.assertLessEqual(int(fields["raw_candidates"]), limit + 1)

        release.touch(mode=0o600)
        self.pump_until(lambda: not release.exists(), "old raw observation released")
        expected = " ".join(source_words[:-1] + ["привет"]) + " "
        self.pump_until(lambda: self.entry.get_text() == expected,
                        "newest retained raw candidate corrected")
        self.assertEqual(self.entry.get_position(), len(expected))
        self.harness.type_word("a")
        self.pump_until(lambda: self.entry.get_text() == expected + "ф",
                        "physical input follows bounded raw recovery")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_raw_candidate_bound_one_keeps_newest_delayed_word(self) -> None:
        self.assert_raw_candidate_queue_is_bounded(1)

    def test_raw_candidate_bound_five_keeps_newest_delayed_word(self) -> None:
        self.assert_raw_candidate_queue_is_bounded(5)

    def test_auto_candidate_delimiter_bypasses_unresponsive_x11(self) -> None:
        self.wait_analysis_ready()
        clipboard_before = "auto clipboard sentinel"
        primary_before = "auto primary sentinel"
        self.set_selection(Gdk.SELECTION_CLIPBOARD, clipboard_before)
        self.set_selection(Gdk.SELECTION_PRIMARY, primary_before)

        _, initial_fields = self.stats_fields()
        self.assertEqual(initial_fields["configured_enabled"], "1")

        self.harness.type_word("ghbdtn")
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn", "auto candidate source word"
        )
        before = self.harness.relay.snapshot()

        started = time.monotonic()
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn ",
            "delimiter passthrough with unresponsive X11",
            timeout=0.2,
        )
        self.assertLess(time.monotonic() - started, 0.2)

        observed = [event[1:] for event in self.harness.relay.snapshot()[len(before) :]]
        self.assertEqual(
            observed,
            [
                (EV_KEY, KEY_SPACE, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_SPACE, 0),
                (EV_SYN, SYN_REPORT, 0),
            ],
        )

        before_punctuation = self.harness.relay.snapshot()
        started = time.monotonic()
        self.harness.send_key(KEY_DOT)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn .",
            "punctuation passthrough with unresponsive X11",
            timeout=0.2,
        )
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(
            [
                event[1:]
                for event in self.harness.relay.snapshot()[len(before_punctuation) :]
            ],
            [
                (EV_KEY, KEY_DOT, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_DOT, 0),
                (EV_SYN, SYN_REPORT, 0),
            ],
        )

        latest: tuple[bytes, dict[str, str]] | None = None

        def candidate_was_analyzed() -> bool:
            nonlocal latest
            latest = self.stats_fields()
            return int(latest[1].get("need_switch", "0")) >= 1

        self.pump_until(candidate_was_analyzed, "positive auto-switch candidate")
        assert latest is not None
        response, fields = latest
        status_keys = [part.split(b"=", 1)[0] for part in response.split()[1:]]
        capability_index = status_keys.index(b"text_mutation")
        self.assertEqual(
            status_keys[capability_index - 2 : capability_index + 7],
            [
                b"input_in_flight",
                b"log_dropped",
                b"text_mutation",
                b"enabled",
                b"configured_enabled",
                b"config_pending",
                b"config_generation",
                b"config_result",
                b"analyzed",
            ],
        )
        self.assertEqual(fields["corrections"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK ENABLED\n")
        self.assertEqual(
            ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n"
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn .")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard_before)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), primary_before)

    def test_secondary_status_sync_cannot_override_configured_analysis(self) -> None:
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "initial config commit",
        )
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        environment = os.environ.copy()
        secondary = subprocess.Popen(
            [str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )
        socket_path = f"/run/punto-{secondary.pid}.sock"

        def stop_secondary() -> None:
            if secondary.stdin is not None and not secondary.stdin.closed:
                secondary.stdin.close()
            if secondary.poll() is None:
                try:
                    secondary.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    secondary.kill()
                    secondary.wait(timeout=2)

        self.addCleanup(stop_secondary)

        latest: dict[str, str] = {}

        def secondary_config_committed() -> bool:
            if secondary.poll() is not None:
                self.fail(f"secondary exited unexpectedly: {secondary.returncode}")
            if not pathlib.Path(socket_path).exists():
                return False
            try:
                response = ipc_request_at(socket_path, b"STATS\n", timeout=0.2)
            except (FileNotFoundError, ConnectionRefusedError, socket.timeout):
                return False
            parts = response.decode("ascii", errors="strict").strip().split()
            latest.clear()
            latest.update(part.split("=", 1) for part in parts[1:])
            return latest.get("config_pending") == "0"

        self.pump_until(
            secondary_config_committed,
            "secondary immutable config commit after shared status sync",
        )
        self.assertEqual(latest["control_plane"], "secondary")
        self.assertEqual(latest["enabled"], "0")
        self.assertEqual(latest["configured_enabled"], "1")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")

    def test_secondary_redundant_status_preserves_word_origin(self) -> None:
        self.prepare_word_editor()
        primary = self.stats_fields()[1]
        self.assertEqual(primary["control_plane"], "primary")
        self.assertEqual(primary["enabled"], "1")
        primary_pid = self.harness.process.pid
        primary_start = process_start_time(primary_pid)
        self.assertIsNotNone(primary_start)
        primary_output = self.harness.relay.snapshot()
        self.assertEqual(primary_output, [])
        secondary = EventLoopHarness(
            DRIVER, self.x11.display,
            relay_class=getattr(self, "relay_class", XTestRelay),
        )
        self.addCleanup(secondary.stop)
        secondary_pid = secondary.process.pid
        secondary_start = process_start_time(secondary_pid)
        self.assertIsNotNone(secondary_start)
        socket_path = f"/run/punto-{secondary_pid}.sock"
        settled: dict[str, dict[str, str]] = {}

        def secondary_fields() -> dict[str, str]:
            self.assertIsNone(secondary.process.poll(), secondary.diagnostic())
            self.assertEqual(process_start_time(secondary_pid), secondary_start)
            if secondary.relay.error is not None:
                raise secondary.relay.error
            if not pathlib.Path(socket_path).exists():
                return {}
            response = ipc_request_at(socket_path, b"STATS\n", timeout=0.5,
                                      pump=self.pump_stats_once)
            parts = response.decode("ascii", errors="strict").strip().split()
            self.assertEqual(parts[0], "OK")
            fields = dict(part.split("=", 1) for part in parts[1:])
            self.assertEqual(fields["control_plane"], "secondary")
            return fields

        def paired_config_committed() -> bool:
            first = self.stats_fields()[1]
            peer = secondary_fields()
            if not peer:
                return False
            ready = {"config_pending": "0", "config_result": "ok", "enabled": "1",
                     "configured_enabled": "1", "x11_health": "ready", "analysis_health": "ready"}
            if any(fields.get(key) != value for fields in (first, peer)
                   for key, value in ready.items()):
                return False
            if any(first[key] != peer[key]
                   for key in ("applied_config_generation", "status_generation")):
                return False
            last = self.stats_fields()[1]
            if any(last[key] != first[key] for key in
                   ("config_generation", "applied_config_generation", "status_generation",
                    "config_pending", "config_result")):
                return False
            self.assertEqual(last["control_plane"], "primary")
            settled.update(primary=last, secondary=peer)
            return True

        def await_secondary_status(generation: str, enabled: str) -> None:
            self.pump_until(
                lambda: secondary_fields().get("status_generation") == generation,
                f"secondary applied status generation {generation}",
            )
            fields = secondary_fields()
            self.assertEqual(fields["enabled"], enabled)
            self.assertEqual(fields["configured_enabled"], "1")
            self.assertEqual(fields["config_pending"], "0")
            self.assertEqual(fields["config_result"], "ok")
            self.assertEqual(fields["x11_health"], "ready")
            self.assertEqual(fields["analysis_health"], "ready")
            for key in ("config_generation", "applied_config_generation"):
                self.assertEqual(fields[key], settled["secondary"][key])

        def publish_status(enabled: str) -> None:
            before = self.stats_fields()[1]
            for key in ("config_generation", "applied_config_generation"):
                self.assertEqual(before[key], settled["primary"][key])
            self.assertEqual(ipc_request(f"SET_STATUS {enabled}\n".encode("ascii"),
                                        pump=self.pump_stats_once),
                             b"OK ENABLED\n" if enabled == "1" else b"OK DISABLED\n")
            after = self.stats_fields()[1]
            self.assertEqual(int(after["status_generation"]),
                             int(before["status_generation"]) + 1)
            for key in ("config_generation", "applied_config_generation"):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after["config_pending"], "0")
            self.assertEqual(after["config_result"], "ok")
            await_secondary_status(after["status_generation"], enabled)

        try:
            self.pump_until(paired_config_committed,
                            "primary and secondary consumed the same settled config and status")
            self.assertTrue(self.entry.has_focus(), "owned editor receives the secondary input")
            self.assertEqual(self.entry.get_text(), "")
            self.assertEqual(self.entry.get_selection_bounds(), ())
            origin_offset = len(secondary.stderr)
            secondary.type_word("ghbdtn")
            self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                            "physical secondary origin word")
            self.pump_until(
                lambda: any(line.startswith(b"[punto-e2e] origin_capture_result ")
                            and line.endswith(b" present=1")
                            for line in bytes(secondary.stderr)[origin_offset:].splitlines()),
                "secondary first physical character captured an editor origin",
            )
            for name, fields in (("primary", self.stats_fields()[1]),
                                 ("secondary", secondary_fields())):
                for key in ("config_generation", "applied_config_generation", "status_generation",
                            "config_pending", "config_result"):
                    self.assertEqual(fields[key], settled[name][key])
            publish_status("1")
            secondary.send_key(KEY_SPACE)
            self.pump_until(lambda: self.entry.get_text() == "привет ",
                            "secondary auto correction after redundant SET_STATUS 1")
            self.pump_until(lambda: secondary_fields()["word_dispatches"] == "1",
                            "secondary automatic dispatch completion")
            secondary.type_word("a")
            self.pump_until(lambda: self.entry.get_text() == "привет ф",
                            "secondary next physical glyph uses corrected RU source")
            self.assertEqual(self.keyboard_group(), 1)
            self.pump_until(lambda: self.external_selection_text() == "startup clipboard baseline",
                            "redundant ON preserved secondary clipboard")

            secondary.send_key(KEY_SPACE)
            self.pump_until(lambda: self.entry.get_text() == "привет ф ",
                            "secondary delimiter before OFF contrast")
            self.set_desktop_layout(0)
            secondary.type_word("ghbdtn")
            self.pump_until(lambda: self.entry.get_text() == "привет ф ghbdtn",
                            "secondary source before actual OFF transition")
            publish_status("0")
            secondary.send_key(KEY_SPACE)
            self.pump_until(lambda: self.entry.get_text() == "привет ф ghbdtn ",
                            "consumed OFF preserves ordinary secondary word")
            self.pump_until(lambda: secondary_fields()["input_in_flight"] == "0",
                            "disabled secondary input drained")
            self.assertEqual(secondary_fields()["word_dispatches"], "1")
            self.assertEqual(self.entry.get_text(), "привет ф ghbdtn ")
            publish_status("1")
            secondary.type_word("ghbdtn")
            self.pump_until(lambda: self.entry.get_text() == "привет ф ghbdtn ghbdtn",
                            "fresh secondary source after enabling")
            secondary.send_key(KEY_SPACE)
            self.pump_until(lambda: self.entry.get_text() == "привет ф ghbdtn привет ",
                            "same secondary automatic recovery after actual ON transition")
            self.pump_until(lambda: secondary_fields()["word_dispatches"] == "2",
                            "secondary recovery dispatch completion")
            secondary.type_word("a")
            self.pump_until(lambda: self.entry.get_text() == "привет ф ghbdtn привет ф",
                            "fresh recovery next glyph follows RU source")
            self.pump_until(lambda: self.external_selection_text() == "startup clipboard baseline",
                            "secondary corrections restored unchanged clipboard")
            for code in (KEY_LEFTCTRL, KEY_RIGHTCTRL, KEY_LEFTSHIFT, KEY_RIGHTSHIFT,
                         KEY_LEFTALT, KEY_RIGHTALT, KEY_LEFTMETA, KEY_RIGHTMETA):
                self.assertFalse(self.key_is_down(code), f"modifier remains held: {code}")
            self.assertIsNone(secondary.process.poll())
            self.assertEqual(process_start_time(secondary_pid), secondary_start)
            self.assertIsNone(self.harness.process.poll())
            self.assertEqual(process_start_time(primary_pid), primary_start)
            self.assertEqual(self.harness.relay.snapshot(), primary_output)
        except Exception:
            print("[punto-e2e] secondary full diagnostic\n" +
                  bytes(secondary.stderr).decode("utf-8", errors="replace"), file=sys.stderr)
            raise

    def test_config_completion_does_not_override_newer_status(self) -> None:
        ready = pathlib.Path("/run/punto-e2e-old-config-ready")
        release = pathlib.Path("/run/punto-e2e-release-old-config")
        self.pump_until(ready.exists, "old config load paused")
        self.assertEqual(self.stats_fields()[1]["config_pending"], "1")
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        release.touch()
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "older config completion",
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["config_result"], "ok")
        self.assertEqual(fields["configured_enabled"], "1")
        self.assertEqual(fields["enabled"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "auto disabled")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())

    def test_x11_refresh_preserves_runtime_disable(self) -> None:
        def diagnostic() -> str:
            return bytes(self.harness.stderr).decode("utf-8", errors="replace")

        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        config_generation = self.stats_fields()[1]["config_generation"]
        self.pump_until(
            lambda: "Configuration reloaded:" in diagnostic(),
            "initial config diagnostic delivered",
        )
        config_loads = diagnostic().count("Configuration reloaded:")
        block = pathlib.Path("/run/punto-e2e-block-refresh")
        blocked = pathlib.Path("/run/punto-e2e-refresh-blocked")
        self.addCleanup(block.unlink, missing_ok=True)
        self.addCleanup(blocked.unlink, missing_ok=True)
        block.touch(mode=0o600)
        self.pump_until(blocked.exists, "periodic session refresh held", timeout=4.5)
        progress = int(self.stats_fields()[1]["x11_last_progress_ms"])
        self.set_desktop_layout(1)
        self.assertEqual(self.keyboard_group(), 1)
        offset = len(self.harness.stderr)

        def fresh_group() -> bytes | None:
            data = self.harness.stderr[offset:]
            value, end, _ = data.partition(b"[fixture] session_snapshot group=")[2].partition(b"\n")
            return bytes(value) if end else None

        block.unlink()
        self.pump_until(
            lambda: fresh_group() is not None,
            "fresh actual session snapshot after releasing refresh",
        )
        self.assertEqual(
            fresh_group(), b"1", "session refresh must sample current XKB, not a startup constant",
        )
        self.pump_until(
            lambda: int(self.stats_fields()[1]["x11_last_progress_ms"]) > progress
            and self.stats_fields()[1]["x11_health"] == "ready",
            "changed layout observed by session refresh",
        )
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "session refresh config completion",
        )
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")
        self.assertEqual(self.stats_fields()[1]["config_generation"], config_generation)
        self.assertEqual(diagnostic().count("Configuration reloaded:"), config_loads)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "руддщ", "Russian source")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "руддщ ", "auto stays off")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "руддщ ")
        self.assertNotIn("Word edit dispatch status=", diagnostic())

    def test_config_publication_failure_preserves_runtime_and_recovers(self) -> None:
        self.prepare_word_editor()
        config_path = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
        previous_config = config_path.read_text(encoding="utf-8")
        self.addCleanup(config_path.write_text, previous_config, encoding="utf-8")
        config_path.write_text(
            previous_config.replace("enabled: true", "enabled: false", 1),
            encoding="utf-8",
        )
        state_path = pathlib.Path("/run/punto-control.state")
        previous_state = state_path.read_bytes()
        self.addCleanup(state_path.chmod, 0o660)
        state_path.chmod(0o666)
        self.assertEqual(ipc_request(b"RELOAD\n"), b"OK Scheduled\n")
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "failed config publication",
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["config_result"], "error")
        self.assertEqual(fields["configured_enabled"], "1")
        self.assertEqual(fields["enabled"], "1")
        self.assertEqual(state_path.read_bytes(), previous_state)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "old config source")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет ", "old auto still on")
        state_path.chmod(0o660)
        self.assertEqual(ipc_request(b"RELOAD\n"), b"OK Scheduled\n")
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "config publication recovered",
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["config_result"], "ok")
        self.assertEqual(fields["configured_enabled"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "привет руддщ", "new source")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет руддщ ", "auto off")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "привет руддщ ")

    def test_initial_user_config_sets_auto_default(self) -> None:
        self.prepare_word_editor()
        fields = self.stats_fields()[1]
        self.assertEqual(fields["configured_enabled"], "0")
        self.assertEqual(fields["enabled"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "auto default off")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")

    def test_xvfb_repeated_keymaps_do_not_block_diagnostic_output(self) -> None:
        for index in range(40):
            subprocess.run(
                ["setxkbmap", "-display", self.x11.display, "-layout",
                 "us,ru" if index % 2 else "us"],
                check=True,
                timeout=1,
            )
        self.lock_keyboard_group(0)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "Xvfb still responsive")

    def test_nondurable_status_and_config_keep_visible_state(self) -> None:
        self.prepare_word_editor()
        marker = pathlib.Path("/run/punto-e2e-fail-directory-fsync")
        self.addCleanup(marker.unlink, missing_ok=True)
        state_path = pathlib.Path("/run/punto-control.state")

        def state() -> dict[str, str]:
            return dict(
                line.split("=", 1)
                for line in state_path.read_text(encoding="utf-8").splitlines()
            )

        previous = state()
        marker.touch(mode=0o600)
        self.assertEqual(
            ipc_request(b"SET_STATUS 0\n"),
            b"ERROR Status published but durability not confirmed\n",
        )
        self.assertFalse(marker.exists(), "exact directory-fsync fault was consumed")
        visible = state()
        self.assertEqual(visible["enabled"], "0")
        self.assertEqual(
            int(visible["status_generation"]), int(previous["status_generation"]) + 1
        )
        self.assertEqual(visible["config_generation"], previous["config_generation"])
        self.assertEqual(visible["config_path"], previous["config_path"])
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "visible auto off")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")

        config_path = pathlib.Path("/tmp/punto-home/.config/punto/nondurable.yaml")
        self.addCleanup(config_path.unlink, missing_ok=True)
        original = config_path.with_name("config.yaml").read_text(encoding="utf-8")
        config_path.write_text(
            original.replace("enabled: true", "enabled: false", 1),
            encoding="utf-8",
        )
        previous = state()
        marker.touch(mode=0o600)
        self.assertEqual(
            ipc_request(f"RELOAD {config_path}\n".encode("ascii")), b"OK Scheduled\n"
        )
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "nondurable config completion",
        )
        self.assertFalse(marker.exists())
        visible = state()
        self.assertEqual(visible["enabled"], "0")
        self.assertEqual(visible["config_path"], str(config_path))
        self.assertEqual(
            int(visible["status_generation"]), int(previous["status_generation"]) + 1
        )
        self.assertEqual(
            int(visible["config_generation"]), int(previous["config_generation"]) + 1
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["config_result"], "error")
        self.assertEqual(fields["configured_enabled"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")

        self.assertEqual(ipc_request(b"RELOAD\n"), b"OK Scheduled\n")
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "durable config retry",
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["config_result"], "ok")
        self.assertEqual(fields["configured_enabled"], "1")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK ENABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ghbdtn", "retry source")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn привет ", "auto recovered")

    def test_dictionary_oversize_fails_once_without_ipc_readiness(self) -> None:
        sockets_before = {
            str(path) for path in pathlib.Path("/run").glob("punto*.sock")
        }
        environment = os.environ.copy()
        environment["PUNTO_E2E_OVERSIZE_DICTIONARY"] = "1"
        started = time.monotonic()
        process = subprocess.Popen(
            [str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )

        def stop_oversize_driver() -> None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            if process.stdout is not None and not process.stdout.closed:
                process.stdout.close()
            if process.stderr is not None and not process.stderr.closed:
                process.stderr.close()

        self.addCleanup(stop_oversize_driver)
        process.wait(timeout=4)
        assert process.stderr is not None
        diagnostic = process.stderr.read().decode("utf-8", errors="replace")
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        process.stderr.close()
        self.assertEqual(process.returncode, 2)
        self.assertLess(time.monotonic() - started, 4)
        exact = "[punto] FATAL: dictionary initialization failed: oversize"
        self.assertEqual(diagnostic.count(exact), 1, diagnostic)
        self.assertEqual(
            {str(path) for path in pathlib.Path("/run").glob("punto*.sock")},
            sockets_before,
        )

    def test_blocking_dictionary_keeps_passthrough_live_and_shutdown_bounded(
        self,
    ) -> None:
        marker = pathlib.Path("/run/punto-e2e-stuck-dictionary-ready")
        marker.unlink(missing_ok=True)
        sockets_before = {
            str(path) for path in pathlib.Path("/run").glob("punto*.sock")
        }
        environment = os.environ.copy()
        environment["PUNTO_E2E_STUCK_DICTIONARY"] = "1"
        process = subprocess.Popen(
            [str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=environment,
        )

        def stop_stuck_dictionary() -> None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            if process.stdout is not None and not process.stdout.closed:
                process.stdout.close()
            marker.unlink(missing_ok=True)

        self.addCleanup(stop_stuck_dictionary)
        self.pump_until(marker.exists, "blocking dictionary loader entry")
        socket_path = f"/run/punto-{process.pid}.sock"

        pending: dict[str, str] = {}

        def pending_stats_are_reachable() -> bool:
            if not pathlib.Path(socket_path).exists():
                return False
            try:
                response = ipc_request_at(socket_path, b"STATS\n", timeout=0.2)
            except (FileNotFoundError, ConnectionRefusedError, socket.timeout):
                return False
            pending.clear()
            pending.update(
                part.split("=", 1)
                for part in response.decode("ascii", errors="strict")
                .strip()
                .split()[1:]
            )
            return True

        self.pump_until(
            pending_stats_are_reachable,
            "diagnostic IPC while dictionary loading is pending",
        )
        self.assertEqual(pending["analysis_health"], "degraded")
        self.assertEqual(pending["analysis_outstanding"], "0")
        self.assertEqual(pending["worker_threads"], "0")
        self.assertEqual(
            {str(path) for path in pathlib.Path("/run").glob("punto*.sock")},
            sockets_before | {socket_path},
        )
        assert process.stdin is not None
        assert process.stdout is not None
        events = [
            (EV_KEY, KEY_SPACE, 1),
            (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_SPACE, 0),
            (EV_SYN, SYN_REPORT, 0),
        ]
        payload = b"".join(bytes(InputEvent(0, 0, *event)) for event in events)
        started = time.monotonic()
        os.write(process.stdin.fileno(), payload)
        observed = bytearray()
        deadline = started + 0.2
        while len(observed) < len(payload) and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], 0.01)
            if ready:
                observed.extend(
                    os.read(process.stdout.fileno(), len(payload) - len(observed))
                )
        self.assertEqual(bytes(observed), payload)
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertFalse(process.stdin.closed)
        shutdown_started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        self.pump_until(
            lambda: process.poll() is not None,
            "bounded SIGTERM fail-fast shutdown for blocking dictionary I/O",
            timeout=4.5,
        )
        self.assertEqual(process.returncode, 3)
        self.assertLess(time.monotonic() - shutdown_started, 4.0)
        self.assertEqual(
            {str(path) for path in pathlib.Path("/run").glob("punto*.sock")},
            sockets_before,
        )

    def test_proc_scan_candidate_cap_uses_conservative_fallback(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="punto-proc-contract-", dir="/tmp"
        ) as root:
            proc_root = pathlib.Path(root)
            (proc_root / "self").mkdir()
            (proc_root / "self" / "comm").write_text("punto-daemon\n", encoding="ascii")
            for pid in ("100", "101"):
                (proc_root / pid).mkdir()
                (proc_root / pid / "comm").write_text("other\n", encoding="ascii")
            environment = os.environ.copy()
            environment["PUNTO_E2E_PROC_SCAN_ROOT"] = str(proc_root)
            started = time.monotonic()
            completed = subprocess.run(
                [str(DRIVER)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=environment,
                timeout=0.5,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            self.assertLess(time.monotonic() - started, 0.5)

    def test_ru_layout_snapshot_drives_analysis_without_input_x11(self) -> None:
        self.wait_analysis_ready()
        self.harness.type_word("hello")
        self.pump_until(
            lambda: self.entry.get_text() == "hello", "RU-layout physical word"
        )
        before = self.harness.relay.snapshot()
        started = time.monotonic()
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "hello ",
            "RU-layout delimiter passthrough",
            timeout=0.2,
        )
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(
            [event[1:] for event in self.harness.relay.snapshot()[len(before) :]],
            [
                (EV_KEY, KEY_SPACE, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_SPACE, 0),
                (EV_SYN, SYN_REPORT, 0),
            ],
        )

        latest: dict[str, str] = {}

        def ru_candidate_was_analyzed() -> bool:
            _, fields = self.stats_fields()
            latest.update(fields)
            return int(fields.get("need_switch", "0")) >= 1

        self.pump_until(
            ru_candidate_was_analyzed,
            "RU snapshot interpreted physical hello as wrong-layout text",
        )
        self.assertEqual(latest["corrections"], "0")
        self.assertEqual(self.entry.get_text(), "hello ")

    def test_blocking_config_io_keeps_input_responsive(self) -> None:
        marker = pathlib.Path("/run/punto-e2e-stuck-config-ready")
        self.pump_until(marker.exists, "blocking config loader entry")
        before = self.harness.relay.snapshot()
        started = time.monotonic()
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == " ",
            "input passthrough while config I/O is blocked",
            timeout=0.2,
        )
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(
            [event[1:] for event in self.harness.relay.snapshot()[len(before) :]],
            [
                (EV_KEY, KEY_SPACE, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_SPACE, 0),
                (EV_SYN, SYN_REPORT, 0),
            ],
        )

        _, fields = self.stats_fields()
        self.assertEqual(fields["config_pending"], "1")
        self.assertEqual(fields["config_result"], "none")
        self.assertEqual(
            ipc_request(b"RELOAD /etc/punto/config.yaml\n"),
            b"ERROR Config reload in progress\n",
        )

        assert self.harness.process.stdin is not None
        shutdown_started = time.monotonic()
        self.harness.process.stdin.close()
        self.pump_until(
            lambda: self.harness.process.poll() is not None,
            "bounded fail-fast shutdown for blocking config I/O",
            timeout=4.5,
        )
        self.assertEqual(self.harness.process.returncode, 3)
        self.assertLess(time.monotonic() - shutdown_started, 4.0)
        marker.unlink(missing_ok=True)

    def test_session_config_reload_retries_after_obsolete_load(self) -> None:
        old_ready = pathlib.Path("/run/punto-e2e-old-config-ready")
        self.pump_until(old_ready.exists, "old-session config loader entry")

        _, initial = self.stats_fields()
        self.assertEqual(initial["config_pending"], "1")
        self.assertEqual(initial["config_generation"], "1")

        pathlib.Path("/run/punto-e2e-switch-session").touch()
        self.pump_until(
            pathlib.Path("/run/punto-e2e-new-session-observed").exists,
            "new session probe",
            timeout=5.0,
        )
        self.pump_until(
            pathlib.Path("/run/punto-e2e-new-session-committed").exists,
            "new session commit and deferred reload",
        )

        _, blocked = self.stats_fields()
        self.assertEqual(blocked["config_pending"], "1")
        self.assertEqual(blocked["config_generation"], "1")

        pathlib.Path("/run/punto-e2e-release-old-config").touch()
        self.pump_until(
            pathlib.Path("/run/punto-e2e-new-config-loaded").exists,
            "latest-session config load",
        )

        latest: dict[str, str] = {}

        def latest_config_committed() -> bool:
            _, fields = self.stats_fields()
            latest.update(fields)
            return (
                fields["config_pending"] == "0"
                and fields["config_result"] == "ok"
                and fields["config_generation"] == "2"
            )

        self.pump_until(latest_config_committed, "latest-session config commit")
        self.assertEqual(latest["configured_enabled"], "0")
        self.pump_until(
            lambda: 'Configuration reloaded: "/tmp/punto-new-config/punto/config.yaml"'
            in self.harness.diagnostic(),
            "latest-session configuration log delivery",
        )
        diagnostic = self.harness.diagnostic()
        self.assertIn("Config reload superseded by newer session", diagnostic)
        self.assertIn(
            'Configuration reloaded: "/tmp/punto-new-config/punto/config.yaml"',
            diagnostic,
        )

    def test_reload_rejects_paths_outside_authorized_roots_synchronously(
        self,
    ) -> None:
        latest: dict[str, str] = {}

        def initial_reload_completed() -> bool:
            _, fields = self.stats_fields()
            latest.update(fields)
            return fields["config_pending"] == "0"

        self.pump_until(initial_reload_completed, "initial config reload completion")
        generation = latest["config_generation"]

        self.assertEqual(
            ipc_request(b"RELOAD ../outside.yaml\n"), b"ERROR Invalid path\n"
        )
        self.assertEqual(
            ipc_request(b"RELOAD /tmp/outside.yaml\n"), b"ERROR Invalid path\n"
        )
        _, fields = self.stats_fields()
        self.assertEqual(fields["config_generation"], generation)
        self.assertEqual(fields["config_pending"], "0")

    def test_selection_gui_rejects_unsupported_single_layout(self) -> None:
        layout = subprocess.run(
            ["setxkbmap", "-display", self.x11.display, "-query"],
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout
        self.assertEqual(next(line.split(":", 1)[1].strip() for line in layout.splitlines()
                              if line.startswith("layout:")), "us")
        original = "before sEleCt after"
        self.entry.set_text(original)
        start = original.index("sEleCt")
        self.entry.select_region(start, start + len("sEleCt"))
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "sEleCt",
            "GTK PRIMARY selection",
        )
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "plain clipboard sentinel")
        before = self.harness.relay.snapshot()

        self.harness.hotkey(KEY_LEFTALT, repeat=True)
        self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
                        "unsupported single-layout selection rejection")
        diagnostic = self.harness.stderr.decode("utf-8", errors="replace")
        self.assertIn("Word edit dispatch status=0 rejection_stage=keymap", diagnostic)
        for private_text in (original, "sEleCt", "plain clipboard sentinel"):
            self.assertNotIn(private_text, diagnostic)

        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(self.entry.get_selection_bounds(), (start, start + 6))
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "plain clipboard sentinel",
        )
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "sEleCt")
        mutating_codes = {
            KEY_C,
            KEY_V,
            KEY_LEFT,
            KEY_RIGHT,
            KEY_BACKSPACE,
            KEY_PAUSE,
        }
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code in mutating_codes
                for _, event_type, event_code, _ in self.harness.relay.snapshot()[
                    len(before) :
                ]
            )
        )

        self.harness.hotkey(KEY_LEFTALT, repeat=False)
        self.wait_event_loop_idle("second GUI selection pre-dispatch skip")
        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.output_count(KEY_C), 0)
        self.assertEqual(self.output_count(KEY_V), 0)

    def test_pause_repeat_and_release_only_are_swallowed(self) -> None:
        original = "release-only selection"
        self.entry.set_text(original)
        self.entry.select_region(0, len(original))
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == original,
            "PRIMARY before standalone Pause events",
        )
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "pause clipboard sentinel")
        before = self.harness.relay.snapshot()

        self.harness.send_events(
            [
                (EV_KEY, KEY_PAUSE, 2),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_PAUSE, 0),
                (EV_SYN, SYN_REPORT, 0),
            ]
        )
        self.wait_event_loop_idle("standalone Pause repeat/release")

        after = self.harness.relay.snapshot()[len(before) :]
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code == KEY_PAUSE
                for _, event_type, event_code, _ in after
            )
        )
        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(self.entry.get_selection_bounds(), (0, len(original)))
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "pause clipboard sentinel",
        )
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), original)

    def test_combined_same_client_race_is_closed_before_paste_dispatch(self) -> None:
        original = "before sEleCt after"
        self.entry.set_text(original)
        start = original.index("sEleCt")
        self.entry.select_region(start, start + len("sEleCt"))
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "sEleCt",
            "GTK source selection before combined race",
        )
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "combined-race clipboard")
        before = self.harness.relay.snapshot()
        self.harness.relay.arm_delayed_paste()

        self.harness.hotkey(KEY_LEFTALT, repeat=False)
        early: list[str | None] = []
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).request_text(
            lambda _clipboard, text, _data: early.append(text), None
        )
        self.set_selection(Gdk.SELECTION_PRIMARY, "unrelated same-client primary")
        self.pump_until(lambda: bool(early), "same-client background request")
        self.wait_event_loop_idle("combined race pre-dispatch skip")

        self.assertEqual(early[0], "combined-race clipboard")
        self.assertFalse(self.harness.relay.paste_blocked.is_set())
        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "combined-race clipboard",
        )
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_PRIMARY),
            "unrelated same-client primary",
        )
        mutating_codes = {
            KEY_C,
            KEY_V,
            KEY_LEFT,
            KEY_RIGHT,
            KEY_BACKSPACE,
            KEY_PAUSE,
        }
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code in mutating_codes
                for _, event_type, event_code, _ in self.harness.relay.snapshot()[
                    len(before) :
                ]
            )
        )

    def test_word_gui_hotkey_is_swallowed_before_dispatch(self) -> None:
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "word clipboard sentinel")
        self.set_selection(Gdk.SELECTION_PRIMARY, "word primary sentinel")
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "typed source word")
        before = self.harness.relay.snapshot()

        self.harness.hotkey(KEY_LEFTCTRL, repeat=True)
        self.wait_event_loop_idle("GUI word pre-dispatch skip")

        self.assertEqual(self.entry.get_text(), "hELLo")
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "word clipboard sentinel",
        )
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_PRIMARY), "word primary sentinel"
        )
        mutating_codes = {
            KEY_C,
            KEY_V,
            KEY_LEFT,
            KEY_RIGHT,
            KEY_BACKSPACE,
            KEY_PAUSE,
        }
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code in mutating_codes
                for _, event_type, event_code, _ in self.harness.relay.snapshot()[
                    len(before) :
                ]
            )
        )
        self.assertFalse(any(name == "Pause" for _, name, _ in self.key_events))

    def prepare_word_editor(self) -> None:
        self.wait_analysis_ready()
        subprocess.run(
            ["setxkbmap", "-display", self.x11.display, "-layout", "us,ru"],
            check=True,
            timeout=3,
        )
        # An active PRIMARY owned by this application is deliberately excluded
        # by the first word-editor stage. Selection support has a separate gate.
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
            "empty primary selection",
        )

    def prepare_entry_selection(self) -> None:
        # Programmatic selections can precede the first idle AT-SPI probe.
        self.prepare_word_editor()
        self.wait_source_entry("selection source Entry focus")

    def real_layout_bridge_manual_correction(self) -> None:
        self.prepare_word_editor()
        before = self.real_layout_bridge.switches
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "real bridge source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "real bridge manual correction")
        self.assertEqual(self.real_layout_bridge.switches, before + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.wait_word_dispatches(1, "manual bridge dispatch completion")

    def real_layout_bridge_automatic_correction(self) -> None:
        self.prepare_word_editor()
        before = self.real_layout_bridge.switches
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет ",
                        "real bridge automatic correction")
        self.assertEqual(self.real_layout_bridge.switches, before + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.wait_word_dispatches(1, "automatic bridge dispatch completion")

    def real_layout_bridge_helper_replacement_replays_once(self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        fixture = self.real_layout_bridge
        self.addCleanup(fixture.pending_invocations.clear)
        self.addCleanup(setattr, fixture, "hold_switch_reply", False)
        fixture.hold_switch_reply = True
        fixture.switch_committed.clear()
        before = fixture.switches
        replacement_errors: list[BaseException] = []

        def replace_helper() -> None:
            try:
                if not fixture.switch_committed.wait(timeout=2):
                    raise RuntimeError("layout operation was not committed")
                old_process = self.__class__.session_bridge_process
                old_process.kill()
                old_process.wait(timeout=2)
                time.sleep(0.15)
                new_process = subprocess.Popen(
                    [str(SESSION_BRIDGE)],
                    env=self.__class__.session_bridge_environment,
                    stdout=subprocess.PIPE, stderr=None, text=True)
                self.__class__.session_bridge_process = new_process
            except BaseException as error:
                replacement_errors.append(error)

        replacement = threading.Thread(target=replace_helper, daemon=True)
        self.addCleanup(replacement.join, timeout=3)
        replacement.start()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "replacement source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "Word edit dispatch status=1" in self.harness.diagnostic(),
            "old helper child proof refuses before replacement", timeout=6)
        replacement.join(timeout=2)
        self.assertFalse(replacement.is_alive())
        self.assertEqual(replacement_errors, [])
        self.assertIsNone(self.__class__.session_bridge_process.stderr,
                          "replacement diagnostics must not use an unread pipe")
        self.assertEqual(fixture.switches, before + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_V), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        fixture.hold_switch_reply = False
        fixture.pending_invocations.clear()

        self.harness.send_key(KEY_RIGHT)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "physical navigation collapses old preparation")
        fail_read = pathlib.Path("/run/punto-e2e-fail-next-primary-payload-read")
        failed_read = pathlib.Path("/run/punto-e2e-primary-payload-read-failed")
        for marker in (fail_read, failed_read):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        timeouts = self.harness.diagnostic().count(
            "Clipboard read failed selection=primary stage=selection_notify_timeout")
        lefts = sum(phase == "press" and name == "Left"
                    for phase, name, _time in self.key_events)
        fail_read.touch(mode=0o600)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "unknown PRIMARY cannot authorize a fresh manual range")
        self.assertTrue(failed_read.exists())
        self.assertFalse(fail_read.exists())
        self.assertGreater(self.harness.diagnostic().count(
            "Clipboard read failed selection=primary stage=selection_notify_timeout"),
            timeouts)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(sum(phase == "press" and name == "Left"
                             for phase, name, _time in self.key_events), lefts)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for code in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh manual command after helper replacement")
        self.wait_word_dispatches(1, "replacement correction dispatch completion")
        self.assertEqual(fixture.switches, before + 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета",
                        "next physical character uses recovered RU source")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def real_layout_bridge_stalled_state_preserves_input_order(self) -> None:
        self.prepare_word_editor()
        fixture = self.real_layout_bridge
        fixture.hold_state_once = True
        fixture.state_requested.clear()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "stalled bridge source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(fixture.state_requested.is_set,
                        "held real bridge GetState")
        before_output = len(self.harness.relay.snapshot())
        self.harness.type_word("ab")
        fixture.release_state()
        self.pump_until(lambda: self.entry.get_text() == "приветфи",
                        "buffered physical input after bridge correction")
        letter_presses = [code for _timestamp, event_type, code, value
                          in self.harness.relay.snapshot()[before_output:]
                          if event_type == EV_KEY and value == 1 and
                          code in {LETTER_CODES["a"], LETTER_CODES["b"]}]
        self.assertEqual(letter_presses,
                         [LETTER_CODES["a"], LETTER_CODES["b"]])
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def real_layout_bridge_xkb_mismatch_recovers(self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        self.real_layout_bridge.suppress_xkb_once = True
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "real bridge mismatch source word")
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0") > rejected,
            "real bridge XKB mismatch rejection")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

        self.real_layout_bridge.role = 0
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn привет",
                        "real bridge recovery without daemon restart")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.wait_word_dispatches(1, "real bridge recovery dispatch completion")

    def test_manual_word_hotkey_survives_concurrent_session_refresh(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "source word")
        block = pathlib.Path("/run/punto-e2e-block-refresh")
        blocked = pathlib.Path("/run/punto-e2e-refresh-blocked")
        block.touch(mode=0o600)
        self.addCleanup(block.unlink, missing_ok=True)
        self.addCleanup(blocked.unlink, missing_ok=True)
        self.pump_until(blocked.exists, "periodic discovery overlap", timeout=4.5)
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(
            lambda: self.entry.get_text() == "HELLO",
            "manual edit while discovery remains blocked",
        )
        block.unlink(missing_ok=True)


    def lock_keyboard_group(self, group: int) -> None:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
        x11.XkbLockGroup.restype = ctypes.c_int
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        try:
            self.assertNotEqual(x11.XkbLockGroup(connection, 0x0100, group), 0)
            x11.XSync(connection, False)
        finally:
            x11.XCloseDisplay(connection)

    def desktop_source_role(self) -> int:
        if self.real_layout_bridge is not None:
            return self.real_layout_bridge.role
        return self.layout_shortcut.source_index

    def desktop_activation_count(self) -> int:
        if self.real_layout_bridge is not None:
            return self.real_layout_bridge.switches
        return self.layout_shortcut.activations

    def desktop_owner(self):
        return self.real_layout_bridge or self.layout_shortcut

    def enable_desktop_reassertion(self) -> None:
        if self.real_layout_bridge is not None:
            self.real_layout_bridge.start_reasserting(self.keyboard_group)
        else:
            self.layout_shortcut.reassert_source = True

    def set_desktop_layout(self, group: int) -> None:
        if self.real_layout_bridge is not None:
            if self.real_layout_bridge.role != group:
                self.real_layout_bridge.role = group
                self.real_layout_bridge.state_generation += 1
        else:
            self.layout_shortcut.align_source(group)
        self.lock_keyboard_group(group)

    def test_desktop_source_does_not_follow_direct_xkb_write(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(self.desktop_source_role(), 0)
        self.lock_keyboard_group(1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.desktop_source_role(), 0)
        self.send_chord((KEY_LEFTCTRL,), key=KEY_GRAVE)
        self.pump_until(lambda: self.layout_shortcut.activations == 1,
                        "desktop source activation after external XKB write")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)

    def keyboard_locks(self, mask: int | None = None) -> int:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XkbLockModifiers.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
        ]
        x11.XkbLockModifiers.restype = ctypes.c_int
        x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(XkbState)]
        x11.XkbGetState.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        try:
            if mask is not None:
                self.assertNotEqual(x11.XkbLockModifiers(connection, 0x0100, 255, mask), 0)
            state = XkbState()
            self.assertEqual(x11.XkbGetState(connection, 0x0100, ctypes.byref(state)), 0)
            if mask is not None:
                self.assertEqual(state.locked_mods, mask)
            return state.locked_mods
        finally:
            x11.XCloseDisplay(connection)

    def keyboard_group(self) -> int:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                    ctypes.POINTER(XkbState)]
        x11.XkbGetState.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        try:
            state = XkbState()
            self.assertEqual(x11.XkbGetState(connection, 0x0100,
                                             ctypes.byref(state)), 0)
            return state.group
        finally:
            x11.XCloseDisplay(connection)

    def key_is_down(self, code: int) -> bool:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection, "key observation opens only the private Xvfb")
        try:
            keys = (ctypes.c_ubyte * 32)()
            self.assertNotEqual(x11.XQueryKeymap(connection, keys), 0)
            keycode = code + 8
            return bool(keys[keycode // 8] & (1 << (keycode % 8)))
        finally:
            x11.XCloseDisplay(connection)

    def install_word_test_map(self, symbols: str = "", types: str = "") -> None:
        # Compile only into this suite's private Xvfb; no host keymap is touched.
        source = (
            'xkb_keymap { xkb_keycodes { include "evdev+aliases(qwerty)" }; '
            'xkb_types { include "complete" ' + types + ' }; '
            'xkb_compatibility { include "complete" }; '
            'xkb_symbols { include "pc+us+ru:2+inet(evdev)" ' + symbols + ' }; };'
        )
        result = subprocess.run(
            ["xkbcomp", "-w", "0", "-", self.x11.display], input=source,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=3, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.pump_for(0.02)

    def lookup_test_keysym(self, code: int, group: int, modifiers: int) -> str:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XkbLookupKeySym.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_ulong),
        ]
        x11.XkbLookupKeySym.restype = ctypes.c_int
        x11.XKeysymToString.argtypes = [ctypes.c_ulong]
        x11.XKeysymToString.restype = ctypes.c_char_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        connection = x11.XOpenDisplay(self.x11.display.encode("ascii"))
        self.assertTrue(connection)
        try:
            consumed, symbol = ctypes.c_uint(), ctypes.c_ulong()
            self.assertNotEqual(x11.XkbLookupKeySym(
                connection, code + 8, modifiers | (group << 13),
                ctypes.byref(consumed), ctypes.byref(symbol),
            ), 0)
            return x11.XKeysymToString(symbol.value).decode("ascii")
        finally:
            x11.XCloseDisplay(connection)

    def assert_numlock_word_correction(self, lock_mask: int) -> None:
        self.harness.send_key(KEY_NUMLOCK)
        self.pump_until(
            lambda: any(name == "Num_Lock" and kind == "release" for kind, name, _ in self.key_events),
            "NumLock key release",
        )
        self.assertEqual(self.keyboard_locks(), lock_mask)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "NumLock source")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет ", "NumLock correction")
        self.assertEqual(self.keyboard_locks(), lock_mask)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        telemetry = self.stats_fields()[1]
        self.assertEqual(telemetry["word_dispatches"], "1")
        self.assertGreater(int(telemetry["avg_macro_us"]), 0)
        self.assertGreater(int(telemetry["avg_macro_payload_bytes"]), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "привет привет", "target layout retained")
        self.assertEqual(self.keyboard_locks(), lock_mask)

    def test_numlock_allows_word_correction(self) -> None:
        self.prepare_word_editor()
        self.assert_numlock_word_correction(16)

    def test_remapped_numlock_allows_word_correction(self) -> None:
        self.prepare_word_editor()
        subprocess.run(
            ["xmodmap", "-display", self.x11.display, "-e", "clear Mod2",
             "-e", "clear Mod3", "-e", "add Mod3 = Num_Lock"],
            check=True, timeout=3,
        )
        self.assert_numlock_word_correction(32)

    def test_remapped_numlock_preserves_physical_keypad_decimal(self) -> None:
        self.prepare_word_editor()
        subprocess.run(
            ["xmodmap", "-display", self.x11.display, "-e", "clear Mod2",
             "-e", "clear Mod3", "-e", "add Mod3 = Num_Lock"],
            check=True, timeout=3,
        )
        self.keyboard_locks(32)
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPDOT)
        self.pump_until(lambda: self.entry.get_text() == "g.", "remapped NumLock keypad source")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "п,", "physical keypad decimal in Russian group")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.keyboard_locks(), 32)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "п,а", "next Russian glyph with remapped NumLock")
        for key in (KEY_KPDOT, KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_keypad_decimal_comma_in_both_groups_preserves_origin(self) -> None:
        self.prepare_word_editor()
        self.install_word_test_map(
            'replace key <KPDL> { type[Group1]="KEYPAD", '
            'symbols[Group1]=[ KP_Delete, KP_Separator ], '
            'type[Group2]="KEYPAD", symbols[Group2]=[ KP_Delete, KP_Separator ] };')
        self.keyboard_locks(16)
        for group in (0, 1):
            self.assertEqual(self.lookup_test_keysym(KEY_KPDOT, group, 16), "KP_Separator")
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPDOT)
        self.pump_until(lambda: self.entry.get_text() == "g,", "actual comma keypad source in English")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "п,",
                        "actual keypad comma retains its key instead of becoming Russian б")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "п,а", "next Russian glyph after comma keypad conversion")
        for key in (KEY_KPDOT, KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def assert_locked_word_rejected(self, source: str, mask: int,
                                    *, after_native_range: bool = False) -> None:
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == source, "locked source word")
        self.harness.send_key(KEY_PAUSE)
        status = 1 if after_native_range else 0
        self.pump_until(lambda: f"Word edit dispatch status={status}" in self.harness.diagnostic(),
                        "incompatible lock/map refuses before any replacement")
        self.assertEqual(self.entry.get_text(), source)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        if after_native_range:
            self.assertIn("rejection_stage=current_word_text_plan", self.harness.diagnostic())
            self.assertEqual(sum(phase == "press" and name == "Left"
                                 for phase, name, _ in self.key_events), 1)
            self.assertEqual(self.entry.get_position(), len(source))
        else:
            self.assertFalse(any(name == "Left" for _, name, _ in self.key_events))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_locks(), mask)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_numlock_with_caps_corrects_and_preserves_locks(self) -> None:
        self.prepare_word_editor()
        self.keyboard_locks(18)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "GHBDTN", "CapsLock source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "ПРИВЕТ", "CapsLock layout correction")
        self.assertEqual(self.keyboard_locks(), 18)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ПРИВЕТА", "CapsLock and corrected layout remain active")

    def test_capslock_case_correction_preserves_locks(self) -> None:
        self.prepare_word_editor()
        self.keyboard_locks(2)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "HELLO", "CapsLock source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "hello", "case correction under CapsLock")
        self.assertEqual(self.keyboard_locks(), 2)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "helloF", "CapsLock remains active")

    def test_numlock_mixed_alt_row_is_rejected(self) -> None:
        self.prepare_word_editor()
        self.install_word_test_map('modifier_map Mod2 { <LALT> };')
        self.keyboard_locks(16)
        self.assert_locked_word_rejected("ghbdtn", 16)

    def test_numlock_replacement_type_is_rejected_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.install_word_test_map(
            'key <AC05> { type[Group2]="KEYPAD", '
            'symbols[Group2]=[ Cyrillic_pe, Cyrillic_PE ] };',
        )
        self.assertEqual(self.lookup_test_keysym(LETTER_CODES["g"], 0, 16), "g")
        self.assertEqual(self.lookup_test_keysym(LETTER_CODES["g"], 1, 0), "Cyrillic_pe")
        self.assertEqual(self.lookup_test_keysym(LETTER_CODES["g"], 1, 16), "Cyrillic_PE")
        self.keyboard_locks(16)
        self.assert_locked_word_rejected("ghbdtn", 16, after_native_range=True)
        self.install_word_test_map()
        self.keyboard_locks(0)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "compatible map recovery")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_locks(), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_numlock_map_query_failure_is_rejected_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.keyboard_locks(16)
        marker = pathlib.Path("/run/punto-e2e-fail-xkb-map")
        marker.touch(mode=0o600)
        self.addCleanup(marker.unlink, missing_ok=True)
        self.assert_locked_word_rejected("ghbdtn", 16)
        self.assertFalse(marker.exists(), "fault must reach the new XKB map query")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "map query recovery")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def assert_fresh_layout_correction(self, automatic: bool) -> None:
        self.prepare_word_editor()
        generation = self.stats_fields()[1]["config_generation"]
        self.set_desktop_layout(1)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "руддщ", "externally selected Russian source")
        self.harness.send_key(KEY_SPACE if automatic else KEY_PAUSE)
        expected = "hello " if automatic else "hello"
        self.pump_until(lambda: self.entry.get_text() == expected, "fresh-layout correction", timeout=1)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.stats_fields()[1]["config_generation"], generation)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == expected + "f", "corrected English group")
        if self.real_layout_bridge is None:
            self.assertTrue(self.shortcut_grab_focus_events,
                            "legacy stand-in must exercise actual X11 grab notifications")

    def test_unfiltered_shortcut_grab_revokes_editor_authority(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source before grab")
        self.filter_shortcut_grab_focus = False
        self.shortcut_grab_focus_events.clear()
        daemon_pid = self.harness.process.pid
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "unfiltered grab revokes editor authority")
        self.assertTrue(self.shortcut_grab_focus_events)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_immediate_external_layout_manual_correction(self) -> None:
        self.assert_fresh_layout_correction(automatic=False)

    def test_immediate_external_layout_auto_correction(self) -> None:
        self.assert_fresh_layout_correction(automatic=True)

    def test_desktop_source_without_xkb_transition_fails_closed(self) -> None:
        self.prepare_word_editor()
        fault = pathlib.Path("/run/punto-e2e-withhold-post-bridge-focus")
        consumed = pathlib.Path("/run/punto-e2e-post-bridge-focus-reply-withheld")
        for marker in (fault, consumed):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        fault.touch(mode=0o600)
        activations = self.desktop_activation_count()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        clipboard_owner = self.selection_owner("CLIPBOARD")
        self.addCleanup(self.set_desktop_layout, 0)
        if self.real_layout_bridge is not None:
            self.addCleanup(setattr, self.real_layout_bridge, "suppress_xkb_once", False)
            self.real_layout_bridge.suppress_xkb_once = True
        else:
            self.layout_shortcut.arm_source_only_activation()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "GTK source before desktop/XKB mismatch")
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.desktop_activation_count() == activations + 1 and
            self.desktop_source_role() == 1,
            "desktop source changed without XKB state",
        )
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "desktop/XKB mismatch rejected",
        )
        self.assertEqual(self.keyboard_group(), 0)
        self.assertFalse(fault.exists())
        self.assertTrue(consumed.exists(), "genuine focus reply captured before deadline")
        self.assertRegex(
            self.harness.diagnostic(),
            r"selection admission stage=\S+ context_result=3 [^\n]*"
            r"focus_result=1 focus_reply=-1(?:\n|$)",
            "missing focus reply must be distinguishable from a successful NONE reply",
        )
        self.assertIn("Word edit dispatch status=0 rejection_stage=layout_bridge_xkb_timeout",
                      self.harness.diagnostic())
        if self.real_layout_bridge is not None:
            self.assertFalse(self.real_layout_bridge.suppress_xkb_once)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "desktop/XKB mismatch selection cleanup")
        self.assertEqual(self.entry.get_position(), len("ghbdtn"))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

        self.set_desktop_layout(0)
        rights = self.output_count(KEY_RIGHT, 0)
        self.harness.send_key(KEY_RIGHT)
        self.pump_until(lambda: self.output_count(KEY_RIGHT, 0) == rights + 1,
                        "physical navigation retires the rejected word")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ghbdtn",
                        "fresh word after desktop/XKB mismatch")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn привет",
                        "fresh manual correction after desktop/XKB mismatch")
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn привета",
                        "following character uses recovered RU layout")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "manual clipboard restoration")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_equivalent_text_plan_with_changed_xkb_identity_fails_closed(
            self) -> None:
        self.prepare_word_editor()
        switches = self.real_layout_bridge.switches if self.real_layout_bridge else None
        marker = pathlib.Path(
            "/run/punto-e2e-mutate-xkb-identity-after-layout")
        consumed = pathlib.Path("/run/punto-e2e-xkb-map-identity-mutated")
        for path in (marker, consumed):
            path.unlink(missing_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)
        marker.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "GTK source before XKB identity change")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "rejection_stage=layout_bridge_keymap_changed"
            in self.harness.diagnostic(),
            "changed XKB identity rejected",
        )
        self.assertFalse(marker.exists())
        self.assertTrue(consumed.exists(), "actual map reply identity was changed")
        if switches is not None:
            self.assertEqual(self.real_layout_bridge.switches, switches + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_post_bridge_xkb_map_failure_never_polls_closed_connection_and_recovers(
            self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        switches = self.real_layout_bridge.switches if self.real_layout_bridge else None
        fault = pathlib.Path("/run/punto-e2e-fail-post-bridge-xkb-map")
        consumed = pathlib.Path("/run/punto-e2e-xkb-map-error-consumed")
        arm_lineage = pathlib.Path(
            "/run/punto-e2e-arm-cleanup-receipt-retained")
        lineage = pathlib.Path("/run/punto-e2e-cleanup-receipt-retained")
        unsafe_poll = pathlib.Path(
            "/run/punto-e2e-unsafe-raw-event-poll-on-closed-xcb")
        for marker in (fault, consumed, arm_lineage, lineage, unsafe_poll):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        fault.touch(mode=0o600)
        arm_lineage.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "word before post-bridge keymap fault")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "rejection_stage=layout_bridge_keymap_changed"
            in self.harness.diagnostic(),
            "post-bridge keymap failure rejected",
        )
        self.assertFalse(fault.exists())
        self.assertTrue(consumed.exists(), "actual map reply returned protocol failure")
        if switches is not None:
            self.assertEqual(self.real_layout_bridge.switches, switches + 1)
        self.assertTrue(lineage.exists())
        self.assertFalse(unsafe_poll.exists())
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK ENABLED\n")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.pump_for(0.05)
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "startup clipboard baseline",
        )
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

        before_right = len(self.harness.relay.snapshot())
        self.harness.send_key(KEY_RIGHT)
        self.pump_until(
            lambda: self.entry.get_selection_bounds() == (),
            "physical Right reconciles retained selection",
        )
        self.assertGreater(len(self.harness.relay.snapshot()), before_right)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn ",
            "physical delimiter after safe rejection",
        )
        self.harness.type_word("hello")
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn руддщ",
            "fresh physical word after post-bridge keymap failure",
        )
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn hello",
            "same-daemon recovery after post-bridge keymap failure",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn hellof",
                        "next ordinary key uses the recovered English source")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def prepare_failed_primary_lineage(self) -> int:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        names = ("fail-post-bridge-xkb-map", "arm-cleanup-receipt-retained",
                 "cleanup-receipt-retained")
        markers = {name: pathlib.Path("/run", "punto-e2e-" + name) for name in names}
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        markers["fail-post-bridge-xkb-map"].touch(mode=0o600)
        markers["arm-cleanup-receipt-retained"].touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "source before actual post-bridge protocol fault")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "rejection_stage=layout_bridge_keymap_changed"
                        in self.harness.diagnostic(), "post-bridge refusal")
        self.assertFalse(markers["fail-post-bridge-xkb-map"].exists())
        self.assertTrue(markers["cleanup-receipt-retained"].exists())
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.pump_for(.05)
        return daemon_pid

    def assert_lineage_recovery_ends_in_en(self, expected: str, daemon_pid: int) -> None:
        self.pump_until(lambda: self.entry.get_text() == expected,
                        "fresh actual word succeeds after safe failure without restart")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len(expected))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == expected + "f",
                        "next physical character uses EN after recovery")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_failed_primary_stale_pause_does_not_consume_fresh_recovery(self) -> None:
        daemon_pid = self.prepare_failed_primary_lineage()
        lefts = sum(phase == "press" and name == "Left"
                    for phase, name, _ in self.key_events)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "no-fresh Pause refused")
        self.assertIn("rejection_stage=retained_lineage_stale_input",
                      self.harness.diagnostic())
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(sum(phase == "press" and name == "Left"
                             for phase, name, _ in self.key_events), lefts,
                         "no new native selection or replacement before fresh input")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.harness.send_key(KEY_RIGHT)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "Right reconciles failed selection")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn руддщ",
                        "fresh physical word after stale refusal")
        self.harness.send_key(KEY_PAUSE)
        self.assert_lineage_recovery_ends_in_en("ghbdtn hello", daemon_pid)

    def test_failed_primary_none_uses_new_actual_range_without_old_replay(self) -> None:
        daemon_pid = self.prepare_failed_primary_lineage()
        self.entry.set_text("руддщ")
        self.entry.set_position(-1)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(lambda: self.selection_owner() == 0,
                        "actual X server PRIMARY owner is NONE")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.harness.send_key(KEY_PAUSE)
        self.assert_lineage_recovery_ends_in_en("hello", daemon_pid)

    def prepare_failed_primary_with_consumed_input(self) -> int:
        daemon_pid = self.prepare_failed_primary_lineage()
        primary = Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY)

        def primary_identity():
            timestamp = primary.wait_for_contents(Gdk.atom_intern("TIMESTAMP", False))
            self.assertIsNotNone(timestamp)
            self.assertEqual(timestamp.get_format(), 32)
            return self.selection_owner(), bytes(timestamp.get_data())

        identity = primary_identity()
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "ghbdtn")
        intercepted = []

        def consume_character(_editor, event):
            if event.hardware_keycode == LETTER_CODES["f"] + 8:
                intercepted.append(True)
                return True
            return False

        handler = self.entry.connect("key-press-event", consume_character)
        try:
            self.harness.type_word("f")
            self.pump_until(lambda: bool(intercepted), "physical text key consumed by editor")
        finally:
            self.entry.disconnect(handler)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(primary_identity(), identity)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "ghbdtn")
        return daemon_pid

    def test_failed_primary_exact_readable_receipt_admits_new_range_after_fresh_input(self) -> None:
        daemon_pid = self.prepare_failed_primary_with_consumed_input()
        lefts = sum(phase == "press" and name == "Left"
                    for phase, name, _ in self.key_events)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "fresh native-range decision")
        self.assertGreater(sum(phase == "press" and name == "Left"
                               for phase, name, _ in self.key_events), lefts,
                           "exact failed identity admits a new native selection, not old replay")
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh native receipt authorizes one new actual-range conversion")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 6)
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета",
                        "next physical character uses the recovered Russian source")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_failed_primary_renewed_none_refuses_active_range_after_fresh_input(self) -> None:
        import gi._gi

        primary = Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY)
        ownership = []
        owner_handler = primary.connect(
            "owner-change",
            lambda _clipboard, event: ownership.append(
                (event.owner, event.selection_time)),
        )
        self.addCleanup(primary.disconnect, owner_handler)
        daemon_pid = self.prepare_failed_primary_with_consumed_input()
        owner = self.selection_owner()
        self.assertNotEqual(owner, 0)
        self.pump_until(
            lambda: any(window and window.get_xid() == owner
                        for window, _stamp in ownership),
            "retained GTK PRIMARY ownership event",
        )
        owner_window, old_stamp = next(
            (window, stamp) for window, stamp in reversed(ownership)
            if window and window.get_xid() == owner
        )
        self.assertTrue(Gdk.selection_owner_set_for_display(
            Gdk.Display.get_default(), owner_window, Gdk.SELECTION_PRIMARY,
            Gdk.CURRENT_TIME, False))
        Gdk.flush()
        self.pump_until(
            lambda: any(window and window.get_xid() == owner and
                        stamp != old_stamp for window, stamp in ownership),
            "renewed same-owner PRIMARY identity",
        )
        owner_data = owner_window.get_user_data()
        self.assertTrue(owner_data)
        # Gdk.Window.get_user_data returns a borrowed GObject pointer on PyGObject.
        widget = (
            gi._gi.pygobject_new_full(owner_data, False)
            if isinstance(owner_data, int)
            else owner_data
        )
        self.assertIsInstance(widget, Gtk.Widget)
        Gtk.selection_clear_targets(widget, Gdk.SELECTION_PRIMARY)
        self.assertEqual(self.selection_owner(), owner)
        self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        none_rejections = self.harness.diagnostic().count("selection_notify_rejected")
        lefts = sum(phase == "press" and name == "Left"
                    for phase, name, _ in self.key_events)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "renewed unreadable active-range refusal",
        )
        self.assertGreater(
            self.harness.diagnostic().count("selection_notify_rejected"),
            none_rejections,
        )
        self.assertIn("rejection_stage=editor_selection_active",
                      self.harness.diagnostic())
        self.assertEqual(
            sum(phase == "press" and name == "Left"
                for phase, name, _ in self.key_events),
            lefts,
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_post_bridge_failure_lineage_rejects_new_readable_selection(
            self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        fault = pathlib.Path("/run/punto-e2e-fail-post-bridge-xkb-map")
        for marker in (fault,):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        fault.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "word before failure-lineage negative")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "rejection_stage=layout_bridge_keymap_changed"
            in self.harness.diagnostic(),
            "failure lineage established",
        )
        self.harness.send_key(KEY_RIGHT)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "physical Right before new selection")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn руддщ",
                        "fresh word before readable takeover")
        self.entry.select_region(7, 9)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ру",
            "new readable same-client selection",
        )
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "new readable selection rejection",
        )
        self.assertIn("rejection_stage=retained_selection_untrusted",
                      self.harness.diagnostic())
        self.assertEqual(self.entry.get_text(), "ghbdtn руддщ")
        self.assertEqual(self.entry.get_selection_bounds(), (7, 9))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def test_post_bridge_failure_lineage_rejects_primary_transport_failure(
            self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        fault = pathlib.Path("/run/punto-e2e-fail-post-bridge-xkb-map")
        transport = pathlib.Path(
            "/run/punto-e2e-fail-next-primary-transport")
        for marker in (fault, transport):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        fault.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "word before lineage transport negative")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "rejection_stage=layout_bridge_keymap_changed"
            in self.harness.diagnostic(),
            "transport-negative lineage established",
        )
        self.harness.send_key(KEY_RIGHT)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "physical Right before transport failure")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn руддщ",
                        "fresh word before PRIMARY transport failure")
        right_presses = self.output_count(KEY_RIGHT)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        transport.touch(mode=0o600)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "PRIMARY transport failure rejection",
        )
        self.assertIn("rejection_stage=retained_lineage_clipboard_transport",
                      self.harness.diagnostic())
        self.assertFalse(transport.exists())
        self.assertEqual(self.entry.get_text(), "ghbdtn руддщ")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.output_count(KEY_RIGHT), right_presses)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK ENABLED\n")
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def test_transient_resolver_xkb_map_is_rejected_before_selection(
            self) -> None:
        self.prepare_word_editor()
        marker = pathlib.Path(
            "/run/punto-e2e-mutate-resolve-xkb-map")
        marker.unlink(missing_ok=True)
        self.addCleanup(marker.unlink, missing_ok=True)
        marker.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "GTK source before resolver map change")
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=") > attempts,
            "resolver map mismatch rejection")
        self.assertFalse(marker.exists())
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), None)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_layout_timeout_retries_and_recovers_next_manual_word_without_restart(
            self) -> None:
        self.prepare_word_editor()
        activations = self.desktop_activation_count()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        clipboard_owner = self.selection_owner("CLIPBOARD")
        marker = pathlib.Path("/run/punto-e2e-force-layout-bridge-unresolved")
        marker.unlink(missing_ok=True)
        self.addCleanup(marker.unlink, missing_ok=True)
        if self.real_layout_bridge is not None:
            self.real_layout_bridge.operation_queried.clear()
            generation = self.real_layout_bridge.state_generation
        marker.touch(mode=0o600)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "GTK source word")
        rejected = self.harness.diagnostic().count(
            "Word edit dispatch status=0 rejection_stage=layout_bridge_switch_unresolved retry_policy=1")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0 rejection_stage=layout_bridge_switch_unresolved retry_policy=1") > rejected,
            "GTK unresolved bridge operation",
            timeout=4,
        )
        self.assertFalse(marker.exists(), "original unresolved fault consumed")
        if self.real_layout_bridge is not None:
            fixture = self.real_layout_bridge
            self.assertTrue(fixture.operation_queried.is_set(),
                            "matching query observed for the current Unknown operation")
            self.assertTrue(fixture.operation_key)
            self.assertEqual(fixture.operation_result.unpack(),
                             (22, fixture.EXTENSION_ID, fixture.operation_key[4],
                              7, generation, 0))
            self.assertEqual(fixture.state_generation, generation)
            self.assertEqual(fixture.role, 0)
        self.pump_until(
            lambda: self.entry.get_selection_bounds() == (),
            "GTK timeout cleanup collapses prepared selection",
        )
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_activation_count(), activations)
        self.assertEqual((self.entry.get_text(), self.entry.get_position()),
                         ("ghbdtn", 6))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_PAUSE):
            self.assertFalse(self.key_is_down(key))
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "привет ",
            "safe timeout retries the original word after fresh input",
        )
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.entry.get_position(), 7)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "привет руддщ",
                        "GTK next source word follows the recovered RU layout")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.entry.get_text() == "привет hello",
            "GTK reverse correction recovers without manual layout compensation",
        )
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_PAUSE):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())

    def assert_layout_cleanup_automatic_recovery(
            self, renew_primary: bool = False, timeout_primary: bool = False,
            paste_word: bool = False) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        activations = self.desktop_activation_count()
        primary = Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY)
        ownership = []
        if renew_primary:
            handler = primary.connect(
                "owner-change",
                lambda _clipboard, event: ownership.append(
                    (event.owner, event.selection_time)),
            )
            self.addCleanup(primary.disconnect, handler)

        def arm_cleanup_phase(phase: int) -> tuple[pathlib.Path, pathlib.Path]:
            arm = pathlib.Path(f"/run/punto-e2e-arm-layout-cleanup-phase-{phase}")
            reached = pathlib.Path(
                f"/run/punto-e2e-layout-cleanup-phase-{phase}-reached")
            release = pathlib.Path(
                f"/run/punto-e2e-release-layout-cleanup-phase-{phase}")
            for marker in (arm, reached, release):
                marker.unlink(missing_ok=True)
                self.addCleanup(marker.unlink, missing_ok=True)
            arm.touch(mode=0o600)
            return reached, release

        def renew_gtk_primary(expected: str | None) -> None:
            owner = self.selection_owner()
            self.assertNotEqual(owner, 0)
            self.pump_until(
                lambda: any(window and window.get_xid() == owner
                            for window, _stamp in ownership),
                "real PRIMARY ownership event for the GTK window",
            )
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), expected)
            owner_window, old_stamp = next(
                (window, stamp) for window, stamp in reversed(ownership)
                if window and window.get_xid() == owner
            )
            previous_events = len(ownership)
            self.assertTrue(Gdk.selection_owner_set_for_display(
                Gdk.Display.get_default(), owner_window, Gdk.SELECTION_PRIMARY,
                Gdk.CURRENT_TIME, False,
            ))
            Gdk.flush()
            self.pump_until(
                lambda: any(window and window.get_xid() == owner and
                            stamp != old_stamp
                            for window, stamp in ownership[previous_events:]),
                "same GTK connection renews actual server PRIMARY identity",
            )
            self.assertEqual(self.selection_owner(), owner)
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), expected)

        reached, release = arm_cleanup_phase(1)
        receipt_arm = pathlib.Path("/run/punto-e2e-arm-cleanup-receipt-retained")
        receipt_retained = pathlib.Path("/run/punto-e2e-cleanup-receipt-retained")
        if renew_primary:
            for marker in (receipt_arm, receipt_retained):
                marker.unlink(missing_ok=True)
                self.addCleanup(marker.unlink, missing_ok=True)
            receipt_arm.touch(mode=0o600)
        if self.real_layout_bridge is not None:
            self.addCleanup(self.real_layout_bridge.release_result_loss)
            self.real_layout_bridge.arm_result_loss()
        else:
            self.layout_shortcut.arm_blocked_activation()
            self.addCleanup(self.layout_shortcut.permit_activation.set)

        unchanged = "ghbdtn—ghbdtn" if paste_word else "ghbdtn "
        if paste_word:
            self.entry.set_text("ghbdtn—")
            self.entry.set_position(-1)
            self.wait_source_entry("literal prefix ready")
            self.harness.type_word("ghbdtn")
            self.pump_until(
                lambda: self.entry.get_text() == unchanged,
                "complete literal word",
            )
            source_gate = arm_cleanup_phase(4) if renew_primary else None
            self.harness.send_key(KEY_PAUSE)
            if source_gate is not None:
                source_reached, source_release = source_gate
                self.pump_until(source_reached.exists,
                                "first paste source validation reached")
                self.assertEqual(self.entry.get_selection_bounds(),
                                 (0, len(unchanged)))
                renew_gtk_primary(unchanged)
                self.assertEqual(self.entry.get_selection_bounds(),
                                 (0, len(unchanged)))
                source_release.touch(mode=0o600)
        else:
            self.harness.type_word("ghbdtn")
            self.harness.send_key(KEY_SPACE)
        if self.real_layout_bridge is not None:
            fixture = self.real_layout_bridge
            self.pump_until(fixture.switch_committed.is_set,
                            "GTK automatic activation committed before reply loss")
            self.assertGreater(fixture.switch_committed_us, 0)
            self.assertLess(fixture.switch_committed_us, fixture.switch_deadline_us)
            self.assertEqual(self.desktop_activation_count(), activations + 1)
            self.assertEqual(self.desktop_source_role(), 1)
            self.assertEqual(self.keyboard_group(), 1)
            self.pump_until(fixture.operation_queried.is_set,
                            "matching GetOperation also has no available result")
        else:
            self.pump_until(self.layout_shortcut.activation_started.is_set,
                            "GTK automatic activation held past timeout")
        self.pump_until(reached.exists, "GTK automatic cleanup phase reached")
        if self.real_layout_bridge is not None:
            self.real_layout_bridge.release_result_loss()
        else:
            self.layout_shortcut.permit_activation.set()
        self.pump_until(
            lambda: self.desktop_activation_count() == activations + 1 and
            self.keyboard_group() == 1,
            "GTK automatic activation completed during cleanup",
        )
        release.touch(mode=0o600)
        self.pump_until(lambda: self.entry.get_text() == unchanged,
                        "GTK failed automatic text remains collapsed")
        self.pump_until(
            lambda: self.entry.get_selection_bounds() == () and
            self.entry.get_position() == len(unchanged),
            "GTK failed automatic caret restored after source text",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

        if renew_primary:
            self.pump_until(receipt_retained.exists,
                            "service-owned cleanup identity retained")
            renew_gtk_primary(None)
            if paste_word:
                self.harness.send_key(KEY_SPACE)
        if renew_primary and not paste_word:
            lefts = sum(phase == "press" and name == "Left"
                        for phase, name, _time in self.key_events)
            attempts = self.harness.diagnostic().count("Word edit dispatch status=")
            none_reads = self.harness.diagnostic().count(
                "Clipboard read failed selection=primary stage=selection_notify_rejected")
            self.harness.send_key(KEY_PAUSE)
            self.pump_until(
                lambda: self.harness.diagnostic().count(
                    "Word edit dispatch status=") > attempts,
                "stale Pause refuses before another native selection",
            )
            self.assertGreater(self.harness.diagnostic().count(
                "Clipboard read failed selection=primary stage=selection_notify_rejected"),
                none_reads, "the manager received an actual NONE reply, not a timeout")
            self.assertEqual(self.entry.get_text(), "ghbdtn ")
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.assertEqual(self.entry.get_position(), 7)
            self.assertEqual(sum(phase == "press" and name == "Left"
                                 for phase, name, _time in self.key_events), lefts)
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

        fail_read = pathlib.Path("/run/punto-e2e-fail-next-primary-payload-read")
        failed_read = pathlib.Path("/run/punto-e2e-primary-payload-read-failed")
        if timeout_primary:
            for marker in (fail_read, failed_read):
                marker.unlink(missing_ok=True)
                self.addCleanup(marker.unlink, missing_ok=True)
            fail_read.touch(mode=0o600)
            attempts = self.harness.diagnostic().count("Word edit dispatch status=")
            timeouts = self.harness.diagnostic().count(
                "Clipboard read failed selection=primary stage=selection_notify_timeout")
            lefts = sum(phase == "press" and name == "Left"
                        for phase, name, _time in self.key_events)
        self.harness.type_word("hello")
        self.harness.send_key(KEY_SPACE)
        if timeout_primary:
            self.pump_until(
                lambda: self.harness.diagnostic().count(
                    "Word edit dispatch status=") > attempts,
                "unknown payload result refuses fresh recovery",
            )
            self.assertTrue(failed_read.exists())
            self.assertFalse(fail_read.exists())
            self.assertGreater(self.harness.diagnostic().count(
                "Clipboard read failed selection=primary stage=selection_notify_timeout"),
                timeouts)
            self.assertEqual(self.entry.get_text(), "ghbdtn руддщ ")
            self.assertEqual(sum(phase == "press" and name == "Left"
                                 for phase, name, _time in self.key_events), lefts)
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
            self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                             "startup clipboard baseline")
            self.assertEqual(self.harness.process.pid, daemon_pid)
            self.assertIsNone(self.harness.process.poll())
            for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                self.assertFalse(self.key_is_down(key))
            return
        recovered = unchanged + (" hello " if paste_word else "hello ")
        self.pump_until(lambda: self.entry.get_text() == recovered,
                        "GTK automatic recovery needs no manual toggle")
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)

    def test_layout_cleanup_race_recovers_next_automatic_word(self) -> None:
        self.assert_layout_cleanup_automatic_recovery()

    def test_layout_cleanup_same_owner_none_recovers_after_stale_pause(self) -> None:
        self.assert_layout_cleanup_automatic_recovery(renew_primary=True)
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn hello f",
                        "next ordinary key uses the recovered English source")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_layout_cleanup_primary_timeout_cannot_admit_fresh_range(self) -> None:
        self.assert_layout_cleanup_automatic_recovery(
            renew_primary=True, timeout_primary=True)

    def assert_layout_poll_deadline_recovery(self, *, paste_word: bool) -> None:
        marker = pathlib.Path("/run/punto-e2e-expire-layout-poll")
        marker.unlink(missing_ok=True)
        self.addCleanup(marker.unlink, missing_ok=True)
        marker.touch(mode=0o600)
        self.assert_layout_cleanup_automatic_recovery(
            renew_primary=True, paste_word=paste_word)
        self.assertFalse(marker.exists(), "layout poll deadline consumed")

    def test_layout_cleanup_poll_deadline_recovers_next_automatic_word(self) -> None:
        self.assert_layout_poll_deadline_recovery(paste_word=False)

    def test_layout_cleanup_paste_deadline_recovers_next_automatic_word(self) -> None:
        self.assert_layout_poll_deadline_recovery(paste_word=True)

    def arm_keyboard_observation(self, hold: bool = False) -> tuple[pathlib.Path, pathlib.Path]:
        for name in ("arm-keyboard-observation", "hold-keyboard-observation",
                     "keyboard-observed", "release-keyboard-observation"):
            pathlib.Path("/run", "punto-e2e-" + name).unlink(missing_ok=True)
        pathlib.Path("/run/punto-e2e-arm-keyboard-observation").touch(mode=0o600)
        if hold:
            pathlib.Path("/run/punto-e2e-hold-keyboard-observation").touch(mode=0o600)
        ready = pathlib.Path("/run/punto-e2e-keyboard-observed")
        release = pathlib.Path("/run/punto-e2e-release-keyboard-observation")
        self.addCleanup(release.touch, mode=0o600, exist_ok=True)
        return ready, release

    def assert_no_word_mutation(self, expected: str) -> None:
        self.assertEqual(self.entry.get_text(), expected)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertFalse(any(name == "Left" for _, name, _ in self.key_events))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_layout_changes_after_observation_reject_before_selection(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "source word")
        ready, _ = self.arm_keyboard_observation()
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(ready.exists, "exact keyboard state reply captured")
        self.assertFalse(pathlib.Path("/run/punto-e2e-arm-keyboard-observation").exists())
        self.lock_keyboard_group(1)
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(
            lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
            "changed source group rejected",
        )
        self.assertIn("Word edit dispatch status=0 rejection_stage=context",
                      self.harness.diagnostic())
        self.assert_no_word_mutation("hello")
        self.set_desktop_layout(0)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "руддщ", "fresh request recovery")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.pump_until(
            lambda: "[punto] Word edit dispatch status=2\n"
            in self.harness.diagnostic(),
            "prepared recovery outcome is published",
        )
        diagnostic = self.harness.stderr.decode("utf-8", errors="replace")
        self.assertIn("[punto] Word edit dispatch status=2\n", diagnostic)
        self.assertNotIn("status=2 rejection_stage=", diagnostic)
        for private_text in ("hello", "руддщ", "startup clipboard baseline"):
            self.assertNotIn(private_text, diagnostic)

    def test_new_input_invalidates_delayed_keyboard_observation(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "source word")
        ready, release = self.arm_keyboard_observation(hold=True)
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(ready.exists, "keyboard reply held in test driver")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "hellof", "new input during observation", timeout=0.2)
        self.assert_no_word_mutation("hellof")
        release.touch(mode=0o600)
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: not release.exists(), "old reply delivered")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "руддща", "fresh candidate after cancelled reply")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def assert_control_invalidates_observation(self, command: bytes) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        ready, release = self.arm_keyboard_observation(hold=True)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(ready.exists, "automatic keyboard reply held")
        generation_before = int(self.stats_fields()[1]["config_generation"])
        expected_reply = b"OK Scheduled\n" if command == b"RELOAD\n" else b"OK DISABLED\n"
        self.assertEqual(ipc_request(command), expected_reply)
        self.pump_until(lambda: self.stats_fields()[1]["config_pending"] == "0", "control commit")
        committed = self.stats_fields()[1]
        self.assertEqual(committed["config_result"], "ok")
        if command == b"RELOAD\n":
            self.assertGreater(int(committed["config_generation"]), generation_before)
        else:
            self.assertEqual(int(committed["config_generation"]), generation_before)
        self.assert_no_word_mutation("ghbdtn ")
        release.touch(mode=0o600)
        self.pump_until(lambda: not release.exists(), "obsolete automatic reply delivered")
        self.pump_until(lambda: int(self.stats_fields()[1]["analyzed"]) == 1, "cancelled candidate retains diagnostic analysis")
        self.assert_no_word_mutation("ghbdtn ")
        expected = "привет "
        if command == b"RELOAD\n":
            # A committed reload deliberately discards the old physical buffer.
            self.harness.type_word("ghbdtn")
            self.pump_until(lambda: self.entry.get_text() == "ghbdtn ghbdtn", "fresh word after reload")
            expected = "ghbdtn привет"
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == expected, "new manual request after control command")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_status_change_invalidates_delayed_keyboard_observation(self) -> None:
        self.assert_control_invalidates_observation(b"SET_STATUS 0\n")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")

    def test_reload_invalidates_delayed_keyboard_observation(self) -> None:
        self.assert_control_invalidates_observation(b"RELOAD\n")

    def assert_queued_ipc_during_macro(self, command: bytes, changes_context: bool) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "native source word")
        paths = {name: pathlib.Path("/run", name) for name in (
            "punto-e2e-hold-macro-ipc", "punto-e2e-macro-ipc-held",
            "punto-e2e-macro-ipc-admitted", "punto-e2e-macro-ipc-expired",
        )}
        for path in paths.values():
            path.unlink(missing_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(EVENT_TIMEOUT)
            client.connect("/run/punto.sock")
            paths["punto-e2e-hold-macro-ipc"].touch(mode=0o600)
            self.harness.send_key(KEY_PAUSE)
            self.pump_until(paths["punto-e2e-macro-ipc-held"].exists,
                            "macro held before context check")
            sent_at = time.monotonic()
            client.sendall(command)
            client.setblocking(False)
            response = bytearray()

            def receive_reply():
                try:
                    chunk = client.recv(8192)
                except BlockingIOError:
                    return False
                self.assertTrue(chunk, "IPC connection closed before response")
                response.extend(chunk)
                return b"\n" in response

            self.pump_until(receive_reply, "queued command completed after macro")
            self.assertLess(time.monotonic() - sent_at, 3.0,
                            "queued IPC response remains bounded through macro execution")
        self.assertTrue(paths["punto-e2e-macro-ipc-admitted"].exists(),
                        "IPC request was published into the mailbox while macro was held")
        self.assertFalse(paths["punto-e2e-macro-ipc-expired"].exists(),
                         "macro resumed on admitted request, not hold timeout")
        self.assertFalse(paths["punto-e2e-hold-macro-ipc"].exists())
        if command == b"STATS\n":
            self.assertTrue(response.startswith(b"OK "), bytes(response))
            self.assertIn(b"word_dispatches=1", response)
        else:
            self.assertEqual(bytes(response), {
                b"GET_STATUS\n": b"OK ENABLED\n",
                b"SET_STATUS 0\n": b"OK DISABLED\n",
                b"RELOAD\n": b"OK Scheduled\n",
                b"SHUTDOWN\n": b"ERROR Shutdown not allowed via IPC\n",
            }[command])
        if changes_context:
            self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
                            "queued write cancels macro before mutation")
            self.assert_no_word_mutation("ghbdtn")
        else:
            self.pump_until(lambda: self.entry.get_text() == "привет",
                            "read-only IPC preserves exact GTK correction")
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertIsNone(self.harness.process.poll(), "IPC command did not terminate daemon")

    def test_queued_get_status_does_not_cancel_macro(self) -> None:
        self.assert_queued_ipc_during_macro(b"GET_STATUS\n", False)

    def test_queued_stats_does_not_cancel_macro(self) -> None:
        self.assert_queued_ipc_during_macro(b"STATS\n", False)

    def test_queued_status_change_cancels_macro(self) -> None:
        self.assert_queued_ipc_during_macro(b"SET_STATUS 0\n", True)

    def test_queued_reload_cancels_macro(self) -> None:
        self.assert_queued_ipc_during_macro(b"RELOAD\n", True)

    def test_queued_shutdown_cancels_macro_without_shutdown_authority(self) -> None:
        self.assert_queued_ipc_during_macro(b"SHUTDOWN\n", True)

    def test_keyboard_observation_stall_keeps_input_live_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: bool(self.blackhole.connections), "observation connection accepted by blackhole")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtnf", "passthrough behind stalled observation", timeout=0.2)
        self.assertEqual(ipc_request(b"GET_STATUS\n", timeout=0.2), b"OK ENABLED\n")
        self.assert_no_word_mutation("ghbdtnf")

        def observation_connection_closed() -> bool:
            try:
                return self.blackhole.connections[0].recv(4096, socket.MSG_DONTWAIT) == b""
            except BlockingIOError:
                return False

        self.pump_until(observation_connection_closed, "bounded observation transport shutdown", timeout=1)
        path = self.blackhole.path
        assert path is not None
        self.blackhole.stop()
        # The production connector rejects symlinks. Alias the actual private
        # socket inode so recovery retains that socket-type security check.
        path.hardlink_to(pathlib.Path("/tmp/.X11-unix/X" + self.x11.display[1:]))
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привета", "healthy observation transport recovery")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.entry.get_selection_bounds(), ())

    def test_word_case_hotkey_changes_real_editor_text(self) -> None:
        self.prepare_word_editor()
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "clipboard remains unchanged")
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "original word")
        self.harness.hotkey(KEY_LEFTCTRL, repeat=True)
        self.pump_until(lambda: self.entry.get_text() == "HellO", "case correction")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "HellO")
        self.assertEqual(self.entry.get_position(), 5)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "clipboard remains unchanged",
        )
        self.assertFalse(any(name == "Pause" for _, name, _ in self.key_events))

    def test_empty_word_manual_hotkey_is_observed_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "empty-word sentinel")
        self.assertEqual(self.entry.get_text(), "")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_group(), 0)
        daemon_pid = self.harness.process.pid
        dispatch = "Word edit dispatch status="
        before = self.harness.diagnostic().count(dispatch)

        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(dispatch) > before,
            "handled empty-word manual hotkey",
        )
        self.assertEqual(self.harness.diagnostic().count(dispatch), before + 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.entry.get_text(), "")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD), "empty-word sentinel"
        )

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "fresh word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.entry.get_text() == "привет", "fresh manual correction"
        )
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        self.pump_until(
            lambda: self.entry.get_text() == "привета", "next key after recovery"
        )
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.entry.get_position(), 7)
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD), "empty-word sentinel"
        )

    def test_contextual_single_letter_uses_both_neighbors(self) -> None:
        self.assert_contextual_single_letter(1)

    def test_contextual_single_letter_and_following_word_correct_serially(self) -> None:
        self.assert_contextual_single_letter(0)

    def test_contextual_single_letter_after_corrected_right_keeps_ru_layout(self) -> None:
        self.prepare_word_editor()
        daemon = self.harness.process.pid
        daemon_start = process_start_time(daemon)
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет ', 'left RU neighbor')
        self.wait_word_dispatches(1, 'left correction complete')
        self.set_desktop_layout(0)
        self.harness.type_word('d')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d ', 'unresolved one-letter word')
        self.wait_event_loop_idle('one letter waits for right neighbor')
        hold = pathlib.Path('/run/punto-e2e-hold-contextual-result')
        reached = pathlib.Path('/run/punto-e2e-contextual-result-held')
        for marker in (hold, reached):
            self.addCleanup(marker.unlink, missing_ok=True)
        hold.touch(mode=0o600)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(reached.exists, 'context result ready but not queued')
        self.pump_until(lambda: self.entry.get_text() == 'привет d привет ',
                        'right correction completes before contextual correction')
        self.wait_word_dispatches(2, 'right correction dispatched while context is held')
        self.assertTrue(hold.exists())
        self.assertEqual(self.keyboard_group(), 1)
        hold.unlink()
        self.pump_until(lambda: self.entry.get_text() == 'привет в привет ',
                        'context correction after already corrected right word')
        self.wait_word_dispatches(3, 'context correction dispatched')
        self.assertEqual(self.keyboard_group(), 1, 'context suffix must preserve current RU layout')
        self.assertEqual(self.desktop_source_role(), 1)
        self.harness.type_word('f')
        self.pump_until(lambda: self.entry.get_text() == 'привет в привет а', 'next RU glyph')
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.harness.process.pid, daemon)
        self.assertEqual(process_start_time(daemon), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_contextual_single_letter_ignores_ordinary_minimum(self) -> None:
        self.assert_contextual_single_letter(1, left_group=1)

    def test_contextual_single_letter_after_backspace(self) -> None:
        self.assert_contextual_single_letter(1, edit=True)

    def test_undo_keeps_right_neighbor_after_contextual_edit(self) -> None:
        self.assert_contextual_single_letter(1, left_group=1, undo=True)

    def assert_contextual_single_letter(self, right_group: int, left_group: int = 0,
                                        edit: bool = False, undo: bool = False) -> None:
        self.prepare_word_editor()
        daemon = self.harness.process.pid
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        self.set_desktop_layout(left_group)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет ', 'left RU context')
        initial_corrections = int(left_group == 0)
        self.wait_word_dispatches(initial_corrections, 'left context correction complete')
        self.set_desktop_layout(0)
        self.harness.type_word('d')
        if edit:
            self.harness.type_word('z')
            self.harness.send_key(KEY_BACKSPACE)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d ', 'one letter not guessed')
        self.wait_event_loop_idle('one letter awaits its right neighbor')
        self.assertEqual(int(self.stats_fields()[1]['word_dispatches']), initial_corrections)
        self.set_desktop_layout(right_group)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет в привет ',
                        'one letter corrected only after agreeing right context')
        self.wait_word_dispatches(initial_corrections + 1 + (right_group == 0),
                                 'context correction dispatched')
        self.assertLessEqual(int(self.stats_fields()[1]['history_max_words']), 2)
        self.assertEqual(self.keyboard_group(), 1)
        if undo:
            self.send_chord((KEY_LEFTCTRL,), KEY_Z)
            self.wait_word_dispatches(2, "undo earlier word with committed neighbor")
            self.assertEqual(self.entry.get_text(), "привет d привет ")
            self.harness.send_key(KEY_BACKSPACE)
            self.harness.send_key(KEY_SPACE)
            self.wait_event_loop_idle("right neighbor reopened and recommitted")
            self.assertEqual(self.entry.get_text(), "привет d привет ")
            self.assertEqual(self.stats_fields()[1]["history_words"], "1")
            return
        self.harness.type_word('f')
        self.pump_until(lambda: self.entry.get_text() == 'привет в привет а', 'next RU glyph')
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.harness.process.pid, daemon)
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_contextual_single_letter_switches_to_english(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word('hello')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'hello ', 'left EN context')
        self.set_desktop_layout(1)
        self.harness.type_word('a')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'hello ф ', 'original RU glyph')
        self.wait_event_loop_idle('one letter not changed without right context')
        self.set_desktop_layout(0)
        self.harness.type_word('world')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'hello a world ', 'EN context correction')
        self.wait_word_dispatches(1, 'EN context dispatched')
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), 'startup clipboard baseline')

    def test_contextual_single_letter_requires_history_capacity(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет ', 'capacity left word')
        self.wait_word_dispatches(1, 'capacity left correction')
        self.set_desktop_layout(0)
        self.harness.type_word('d')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d ', 'capacity single letter')
        self.wait_event_loop_idle('capacity single boundary')
        self.set_desktop_layout(1)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d привет ', 'evicted short word remains untouched')
        self.harness.type_word('hello')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d привет hello ', 'ordinary analysis recovers after eviction')
        self.wait_word_dispatches(2, 'capacity recovery correction')
        self.assertEqual(int(self.stats_fields()[1]['history_max_words']), 1)

    def test_contextual_single_letter_clears_after_cursor_move(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет ', 'navigation left word')
        self.wait_word_dispatches(1, 'navigation left correction')
        self.set_desktop_layout(0)
        self.harness.type_word('d')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d ', 'navigation single letter')
        self.harness.send_key(KEY_LEFT)
        self.harness.send_key(KEY_RIGHT)
        self.set_desktop_layout(1)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d привет ', 'cursor movement invalidates context')
        self.harness.type_word('hello')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет d привет hello ', 'navigation recovery')
        self.wait_word_dispatches(2, 'no stale single-letter correction after navigation')

    def test_contextual_single_letter_rejects_conflicting_neighbors(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word('hello')
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word('d')
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'hello d привет ', 'conflicting context')
        self.wait_word_dispatches(1, 'only right word corrected')
        self.pump_until(lambda: self.stats_fields()[1]['analysis_outstanding'] == '0',
                        'context analysis drained')
        self.assertEqual(self.entry.get_text(), 'hello d привет ')
        self.assertEqual(self.stats_fields()[1]['word_dispatches'], '1')

    def test_unknown_ngram_explicit_undo_learns_exclusion(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word('ghbdtnn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'приветт ', 'unknown strong N-gram word')
        self.wait_word_dispatches(1, 'unknown correction dispatched')
        self.send_explicit_learning_gesture()
        self.pump_until(lambda: self.entry.get_text() == 'ghbdtnn ', 'unknown correction undo')
        self.wait_word_dispatches(2, 'unknown correction inverse dispatched')
        self.pump_until(lambda: int(self.stats_fields()[1]['exclusions']) >= 1, 'undo exclusion committed')
        self.harness.type_word('ghbdtnn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'ghbdtnn ghbdtnn ', 'learned unknown token preserved')
        self.pump_until(lambda: self.stats_fields()[1]['analysis_outstanding'] == '0', 'unknown analysis drained')
        self.assertEqual(self.stats_fields()[1]['word_dispatches'], '2')
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), 'startup clipboard baseline')

    def assert_auto_waits_for_caret_after_preceding_word(self, lag_limit: int) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_delayed_caret_entry"):
            class DelayedCaret(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoDelayedCaretAccessible"

                def do_get_caret_offset(self):
                    widget = self.get_widget()
                    if widget is None:
                        return -1
                    if (widget.get_text() == "left ghbdtn " and widget.get_position() == 12
                            and not widget.get_selection_bounds()
                            and widget.lag_reads < widget.lag_limit):
                        # Lagged AT-SPI reads report the position before Space.
                        widget.lag_reads += 1
                        return 11
                    return widget.get_position()

            class DelayedEntry(Gtk.Entry):
                __gtype_name__ = "PuntoDelayedCaretEntry"

            DelayedEntry.set_accessible_type(DelayedCaret)
            type(self)._delayed_caret_entry = DelayedEntry
        self.window.remove(self.entry)
        self.entry = type(self)._delayed_caret_entry()
        self.entry.lag_reads = 0
        self.entry.lag_limit = lag_limit
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "delayed caret editor focus")
        self.prepare_word_editor()
        self.entry.set_text("left ")
        self.entry.set_position(-1)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "left ghbdtn", "second word")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "settled second word correction")
        self.assertEqual(self.entry.lag_reads, lag_limit)
        self.assertEqual(self.entry.get_text(), "left привет ")
        self.assertEqual(self.entry.get_position(), 12)

    def test_auto_waits_for_caret_after_a_preceding_word(self) -> None:
        self.assert_auto_waits_for_caret_after_preceding_word(2)

    def test_auto_waits_for_single_read_caret_after_a_preceding_word(self) -> None:
        self.assert_auto_waits_for_caret_after_preceding_word(1)

    def test_first_undo_after_second_refused(self) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_second_refused_entry"):
            class SecondRefusedAccessible(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoSecondRefusedAccessible"

                def do_get_caret_offset(self):
                    widget = self.get_widget()
                    if widget is None:
                        return -1
                    if (not widget.failed and
                            widget.get_text() == "привет ghbdtn " and
                            not widget.get_selection_bounds() and
                            bytes(widget.harness.stderr).count(
                                b"Word edit dispatch status=2") > widget.success_baseline):
                        widget.failed = True
                        return -1
                    return widget.get_position()

            class SecondRefusedEntry(Gtk.Entry):
                __gtype_name__ = "PuntoSecondRefusedEntry"

            SecondRefusedEntry.set_accessible_type(SecondRefusedAccessible)
            type(self)._second_refused_entry = SecondRefusedEntry

        self.window.remove(self.entry)
        self.entry = type(self)._second_refused_entry()
        self.entry.failed = False
        self.entry.success_baseline = 0
        self.entry.harness = self.harness
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "second-refused editor focus")
        self.prepare_word_editor()

        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        stderr_start = len(self.harness.stderr)
        self.entry.success_baseline = bytes(self.harness.stderr).count(
            b"Word edit dispatch status=2")
        self.send_text_batch("ghbdtn ghbdtn ")
        self.pump_until(
            lambda: bytes(self.harness.stderr)[stderr_start:].count(
                b"Word edit dispatch status=") >= 2
            and self.stats_fields()[1]["analysis_outstanding"] == "0"
            and self.stats_fields()[1]["pending_words"] == "0",
            "first word dispatched and second word refused",
        )
        self.assertTrue(self.entry.failed)
        self.assertIn(
            b"Word edit dispatch status=0 rejection_stage=editor_context retry_policy=0",
            bytes(self.harness.stderr)[stderr_start:],
        )
        self.assertEqual(self.entry.get_text(), "привет ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.keyboard_group(), 0)

        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn ghbdtn ",
            "first edit inverse restored after second refusal",
        )
        self.wait_word_dispatches(2, "normal undo dispatched after second refusal")
        self.assertEqual(self.entry.get_position(), len("ghbdtn ghbdtn "))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.output_count(KEY_Z, 1), 0)
        self.assertEqual(self.output_count(KEY_Z, 0), 0)
        self.wait_event_loop_idle("normal undo processed without implicit exclusion")
        self.assertEqual(self.stats_fields()[1]["exclusions"], "0")
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text())

        # Verify explicit learning also survives a second-word refusal, and
        # that the preceding normal undo did not implicitly exclude the word.
        self.harness.send_key(KEY_LEFT)
        self.pump_until(
            lambda: self.output_count(KEY_LEFT, 0) == 1,
            "navigation resets tracking before explicit learning check",
        )
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
            "primary cleared before explicit learning check",
        )

        stderr_start = len(self.harness.stderr)
        self.entry.success_baseline = bytes(self.harness.stderr).count(
            b"Word edit dispatch status=2")
        self.entry.failed = False
        self.send_text_batch("ghbdtn ghbdtn ")
        self.pump_until(
            lambda: bytes(self.harness.stderr)[stderr_start:].count(
                b"Word edit dispatch status=") >= 2
            and self.stats_fields()[1]["analysis_outstanding"] == "0"
            and self.stats_fields()[1]["pending_words"] == "0",
            "second phase first word dispatched and second word refused",
        )
        self.assertTrue(self.entry.failed)
        self.assertIn(
            b"Word edit dispatch status=0 rejection_stage=editor_context retry_policy=0",
            bytes(self.harness.stderr)[stderr_start:],
        )
        self.assertEqual(self.entry.get_text(), "привет ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "3")

        learning_generation = int(self.stats_fields()[1]["learning_generation"])
        self.send_explicit_learning_gesture()
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn ghbdtn ",
            "explicit learning inverse restored after second refusal",
        )
        self.wait_word_dispatches(4, "explicit learning inverse dispatched")
        self.pump_until(
            lambda: exclusions.exists() and exclusions.read_text() == "ghbdtn\n",
            "explicit learning persisted after second refusal",
        )
        learned = self.stats_fields()[1]
        self.assertGreater(int(learned["learning_generation"]), learning_generation)
        self.assertEqual(learned["exclusions"], "1")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 0)
        self.assertEqual(self.entry.get_position(), len("ghbdtn ghbdtn "))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_Z, KEY_BACKSPACE, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

        analyzed = int(learned["analyzed"])
        self.send_text_batch("ghbdtn ")
        self.pump_until(
            lambda: int(self.stats_fields()[1]["analyzed"]) > analyzed
            and self.stats_fields()[1]["analysis_outstanding"] == "0"
            and self.stats_fields()[1]["pending_words"] == "0",
            "learned exclusion suppresses subsequent automatic correction",
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn ghbdtn ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "4")

    def test_auto_refuses_flat_typing_position_retry_caret_move(self) -> None:
        self.assert_auto_refuses_moved_duplicate(1)

    def test_auto_retires_entire_burst_on_stale_position(self) -> None:
        self.assert_auto_refuses_moved_duplicate(2)

    def assert_auto_refuses_moved_duplicate(self, count: int) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_moving_typing_position_entry"):
            class MovingAccessible(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoMovingTypingPositionAccessible"

                def do_get_caret_offset(self):
                    widget = self.get_widget()
                    if widget is None:
                        return -1
                    expected_text = "before " + "ghbdtn " * (widget.count + 1)
                    expected_position = 7 * (widget.count + 1)
                    if (widget.get_text() == expected_text and
                            widget.get_position() == expected_position and
                            not widget.get_selection_bounds() and
                            not widget.moved):
                        widget.moved = True
                        widget.set_position(-1)
                        return expected_position
                    return widget.get_position()

            class MovingEntry(Gtk.Entry):
                __gtype_name__ = "PuntoMovingTypingPositionEntry"

            MovingEntry.set_accessible_type(MovingAccessible)
            type(self)._moving_typing_position_entry = MovingEntry

        self.window.remove(self.entry)
        self.entry = type(self)._moving_typing_position_entry()
        self.entry.moved = False
        self.entry.count = count
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "moving caret editor focus")
        self.prepare_word_editor()
        self.entry.set_text("before ghbdtn ")
        self.entry.set_position(7)
        expected_text = "before " + "ghbdtn " * (count + 1)
        if count == 1:
            self.harness.type_word("ghbdtn")
            self.pump_until(lambda: self.entry.get_text() == "before ghbdtnghbdtn ",
                            "typed word before existing duplicate")
            self.harness.send_key(KEY_SPACE)
        else:
            self.send_text_batch("ghbdtn " * count)
        self.pump_until(
            lambda: int(self.stats_fields()[1]["word_dispatches"]) > 0
            or "Word edit dispatch status=0" in self.harness.diagnostic(),
            "flat TypingPosition retry refusal",
        )
        self.pump_until(
            lambda: self.stats_fields()[1]["analysis_outstanding"] == "0"
            and self.stats_fields()[1]["pending_words"] == "0",
            "stale burst retired after refusal",
        )
        self.pump_for(0.2)
        self.assertTrue(self.entry.moved)
        self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 0)
        self.assertEqual(self.entry.get_text(), expected_text)
        self.assertEqual(self.entry.get_position(), len(expected_text))
        self.assertEqual(self.keyboard_group(), 0)
        self.assertIn("retry_policy=0", self.harness.diagnostic())
        self.assertEqual(
            self.harness.diagnostic().count("Word edit dispatch status="), 1
        )
        self.harness.type_word("test")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text().endswith("test "),
                        "fresh input accepted after the stale request")
        self.pump_until(
            lambda: self.stats_fields()[1]["analysis_outstanding"] == "0",
            "analysis drained after stale refusal",
        )
        self.pump_for(0.15)
        self.assertEqual(self.entry.get_text(), expected_text + "test ")
        self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 0)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertIn("retry_policy=0", self.harness.diagnostic())
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "subsequent fresh valid AUTO succeeds")
        self.assertEqual(self.entry.get_text(), expected_text + "test привет ")
        self.assertEqual(
            self.entry.get_position(), len(expected_text) + len("test привет ")
        )
        self.assertEqual(self.keyboard_group(), 1)

    def assert_refuses_range_or_selection_move_during_read(self, explicit: bool) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_moving_range_entry"):
            class MovingRangeAccessible(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoMovingRangeAccessible"

                def do_get_text(self, start, end):
                    widget = self.get_widget()
                    if widget is None:
                        return ""
                    text = widget.get_text()
                    if (text == "ghbdtn ghbdtn" and widget.get_position() == 6 and
                            widget.armed and not widget.moved):
                        widget.moved = True
                        if widget.explicit:
                            widget.select_region(7, 13)
                        else:
                            widget.set_position(-1)
                    return text[start:end] if end >= 0 else text[start:]

            class MovingRangeEntry(Gtk.Entry):
                __gtype_name__ = "PuntoMovingRangeEntry"

            MovingRangeEntry.set_accessible_type(MovingRangeAccessible)
            type(self)._moving_range_entry = MovingRangeEntry

        self.window.remove(self.entry)
        self.entry = type(self)._moving_range_entry()
        self.entry.moved = False
        self.entry.armed = False
        self.entry.explicit = explicit
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "moving range editor focus")
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn ghbdtn")
        if explicit:
            self.entry.select_region(0, 6)
            self.pump_until(
                lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                "first selection ready",
            )
        else:
            self.entry.set_position(6)
        self.pump_for(0.04)
        self.entry.armed = True
        self.send_chord((KEY_LEFTSHIFT,) if explicit else ())
        self.pump_until(
            lambda: int(self.stats_fields()[1]["word_dispatches"]) > 0
            or "Word edit dispatch status=0" in self.harness.diagnostic(),
            "range/selection move during read refused",
        )
        self.assertTrue(self.entry.moved)
        self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 0)
        self.assertEqual(self.entry.get_text(), "ghbdtn ghbdtn")
        self.assertEqual(self.keyboard_group(), 0)
        if explicit:
            self.assertEqual(self.entry.get_selection_bounds(), (7, 13))
        else:
            self.assertEqual(self.entry.get_position(), 13)

    def test_manual_refuses_flat_range_move_during_read(self) -> None:
        self.assert_refuses_range_or_selection_move_during_read(False)

    def test_explicit_selection_refuses_move_during_read(self) -> None:
        self.assert_refuses_range_or_selection_move_during_read(True)

    def assert_auto_allows_flat_typing_position_retry_with_unchanged_position(
        self, obsolete_reply: str | None = None
    ) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_unchanged_retry_entry"):
            class UnchangedRetryAccessible(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoUnchangedRetryAccessible"

                def do_get_text(self, start, end):
                    widget = self.get_widget()
                    if widget is None:
                        return ""
                    text = widget.get_text()
                    result = text[start:] if end < 0 else text[start:end]
                    if (text == "before ghbdtn " and widget.get_position() == 14 and
                            not widget.get_selection_bounds()):
                        widget.retry_reads += 1
                        if not widget.nudged:
                            widget.nudged = True
                            widget.set_position(13)
                            widget.set_position(14)
                            if widget.obsolete_reply is not None:
                                # This reply describes the range before the caret moved.
                                return widget.obsolete_reply
                    return result

            class UnchangedRetryEntry(Gtk.Entry):
                __gtype_name__ = "PuntoUnchangedRetryEntry"

            UnchangedRetryEntry.set_accessible_type(UnchangedRetryAccessible)
            type(self)._unchanged_retry_entry = UnchangedRetryEntry

        self.window.remove(self.entry)
        self.entry = type(self)._unchanged_retry_entry()
        self.entry.nudged = False
        self.entry.retry_reads = 0
        self.entry.obsolete_reply = obsolete_reply
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "unchanged retry editor focus")
        self.prepare_word_editor()
        self.entry.set_text("before ")
        self.entry.set_position(-1)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "before ghbdtn",
                        "typed word before unchanged retry")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "flat TypingPosition unchanged retry succeeds")
        self.assertTrue(self.entry.nudged)
        self.assertGreaterEqual(self.entry.retry_reads, 3)
        self.assertEqual(self.entry.get_text(), "before привет ")
        self.assertEqual(self.entry.get_position(), 14)
        self.assertEqual(self.keyboard_group(), 1)

    def test_auto_allows_flat_typing_position_retry_with_unchanged_position(self) -> None:
        self.assert_auto_allows_flat_typing_position_retry_with_unchanged_position()

    def test_auto_allows_flat_typing_position_retry_with_obsolete_get_text(self) -> None:
        self.assert_auto_allows_flat_typing_position_retry_with_unchanged_position("x")

    def assert_in_job_typing_span_transition(
        self,
        *,
        prefix: str,
        typed_word: str,
        trigger: str,
        stale_caret: int | None = None,
        stale_count: int | None = None,
        stale_samples: tuple[tuple[int, int], ...] | list[tuple[int, int]] | None = None,
        expect_text: str | None,
        expect_stage: bytes | None = None,
    ) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if stale_samples is not None:
            samples = tuple((int(caret), int(count)) for caret, count in stale_samples)
        else:
            assert stale_caret is not None and stale_count is not None
            samples = ((stale_caret, stale_count),)

        if not hasattr(type(self), "_typing_span_entry"):
            class TypingSpanAccessible(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoTypingSpanAccessible"

                def do_get_caret_offset(self):
                    widget = self.get_widget()
                    if widget is None:
                        return -1
                    if (widget.armed and widget.get_text() == widget.expected_text
                            and widget.get_position() == widget.final_position
                            and not widget.get_selection_bounds()
                            and widget.stale_caret_reads < len(widget.stale_samples)):
                        value = widget.stale_samples[widget.stale_caret_reads][0]
                        widget.stale_caret_reads += 1
                        if value > widget.stale_samples[widget.stale_caret_reads - 1][1]:
                            self.emit("text-caret-moved", value)
                        return value
                    return widget.get_position()

                def do_get_character_count(self):
                    widget = self.get_widget()
                    if widget is None:
                        return -1
                    if (widget.armed and widget.get_text() == widget.expected_text
                            and widget.get_position() == widget.final_position
                            and not widget.get_selection_bounds()
                            and widget.stale_count_reads < len(widget.stale_samples)):
                        value = widget.stale_samples[widget.stale_count_reads][1]
                        widget.stale_count_reads += 1
                        return value
                    return len(widget.get_text())

            class TypingSpanEntry(Gtk.Entry):
                __gtype_name__ = "PuntoTypingSpanEntry"

            TypingSpanEntry.set_accessible_type(TypingSpanAccessible)
            type(self)._typing_span_entry = TypingSpanEntry

        expected_text = prefix + typed_word + (" " if trigger == "auto" else "")
        final_position = len(expected_text)
        self.window.remove(self.entry)
        self.entry = type(self)._typing_span_entry()
        self.entry.armed = False
        self.entry.expected_text = expected_text
        self.entry.final_position = final_position
        self.entry.stale_samples = samples
        self.entry.stale_caret_reads = 0
        self.entry.stale_count_reads = 0
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "typing span editor focus")
        self.prepare_word_editor()
        if prefix:
            self.entry.set_text(prefix)
            self.entry.set_position(-1)
        self.harness.type_word(typed_word)
        self.pump_until(
            lambda: self.entry.get_text() == prefix + typed_word,
            "typed physical word before typing span transition",
        )
        self.pump_for(0.04)
        stderr_start = len(self.harness.stderr)
        self.entry.armed = True
        if trigger == "auto":
            self.harness.send_key(KEY_SPACE)
        else:
            self.harness.send_key(KEY_PAUSE)
        if expect_text is not None:
            self.wait_word_dispatches(1, "in-job typing span transition succeeds")
            self.assertEqual(self.entry.stale_caret_reads, len(samples))
            self.assertEqual(self.entry.stale_count_reads, len(samples))
            self.assertEqual(self.entry.get_text(), expect_text)
            self.assertEqual(self.entry.get_position(), len(expect_text))
            self.assertEqual(self.keyboard_group(), 1)
        else:
            self.pump_until(
                lambda: int(self.stats_fields()[1]["word_dispatches"]) > 0
                or b"Word edit dispatch status=0"
                in bytes(self.harness.stderr)[stderr_start:],
                "in-job typing span transition refused",
            )
            self.pump_until(
                lambda: self.stats_fields()[1]["analysis_outstanding"] == "0"
                and self.stats_fields()[1]["pending_words"] == "0",
                "analysis drained after typing span refusal",
            )
            self.assertEqual(self.entry.stale_caret_reads, len(samples))
            self.assertEqual(self.entry.stale_count_reads, len(samples))
            self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 0)
            self.assertEqual(self.entry.get_text(), expected_text)
            self.assertEqual(self.entry.get_position(), final_position)
            self.assertEqual(self.keyboard_group(), 0)
            diagnostic = bytes(self.harness.stderr)[stderr_start:]
            if expect_stage is not None:
                self.assertIn(
                    b"Word edit dispatch status=0 rejection_stage="
                    + expect_stage
                    + b" retry_policy=0",
                    diagnostic,
                )

    def test_pause_confirms_count_changed_during_position_read(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="", typed_word="ghbdtn", trigger="pause",
            stale_samples=((4, 4), (6, 5)), expect_text="привет",
        )

    def test_pause_rejects_unconfirmed_split_position(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="", typed_word="ghbdtn", trigger="pause",
            stale_samples=((4, 4), (7, 5)), expect_text=None,
            expect_stage=b"editor_context",
        )

    def test_pause_allows_in_job_typing_span_burst(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="pause",
            stale_caret=0,
            stale_count=0,
            expect_text="привет",
        )

    def test_pause_allows_in_job_typing_span_single_char_append(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="pause",
            stale_caret=5,
            stale_count=5,
            expect_text="привет",
        )

    def test_pause_refuses_in_job_count_neutral_caret_move(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="pause",
            stale_caret=5,
            stale_count=6,
            expect_text=None,
            expect_stage=b"current_word_caret_not_ready",
        )

    def test_pause_refuses_in_job_typing_span_over_typed_bound(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="pause",
            stale_caret=6,
            stale_count=6,
            expect_text=None,
            expect_stage=b"current_word_caret_not_ready",
        )

    def test_auto_allows_in_job_typing_span_burst(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_caret=0,
            stale_count=0,
            expect_text="привет ",
        )

    def test_auto_refuses_in_job_typing_span_over_typed_bound(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="auto",
            stale_caret=6,
            stale_count=6,
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_allows_delayed_space_lone_settle_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 7),),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_lone_settle_across_observations(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 7), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_lone_settle_in_second_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 7), (6, 7), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_opening_and_settle_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_opening_and_settle_in_second_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 6), (6, 6), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_split_across_observations(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 6), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_opened_in_first_settled_across_join(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 7), (6, 7), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_delayed_space_opened_in_first_settled_in_second(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 7), (6, 7), (6, 7), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_growth_before_delayed_space_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((4, 4), (6, 6), (6, 6), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_allows_growth_before_delayed_space_across_observations(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((4, 4), (5, 5), (5, 5), (5, 5), (6, 6), (6, 7)),
            expect_text="привет ",
        )

    def test_auto_refuses_preexisting_gap_growth_then_settle_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((5, 6), (6, 7)),
            expect_text=None,
            expect_stage=b"editor_context",
        )

    def test_auto_refuses_preexisting_gap_growth_then_settle_across_join(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((5, 6), (6, 7), (6, 7), (6, 7)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_refuses_preexisting_gap_growth_in_join_then_settle_in_second(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((5, 6), (5, 6), (6, 7)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_refuses_preexisting_gap_growth_in_first_then_settle_in_second(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((5, 6), (6, 7), (6, 7), (6, 7), (6, 7)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_refuses_unresolved_delayed_space_gap_opened_in_first(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 7), (6, 7), (6, 7), (6, 7), (6, 7)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_refuses_unresolved_delayed_space_gap_opened_in_second(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (6, 6), (6, 6), (6, 7), (6, 7), (6, 7)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_pause_refuses_delayed_space_opening_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="pause",
            stale_samples=((5, 5), (5, 6)),
            expect_text=None,
            expect_stage=b"current_word_caret_not_ready",
        )

    def test_pause_refuses_delayed_space_split_across_observations(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="",
            typed_word="ghbdtn",
            trigger="pause",
            stale_samples=((5, 5), (5, 5), (5, 6)),
            expect_text=None,
            expect_stage=b"current_word_caret_not_ready",
        )

    def test_auto_refuses_growth_after_delayed_space_settle_in_first_observation(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((12, 12), (12, 13), (13, 13)),
            expect_text=None,
            expect_stage=b"editor_context",
        )

    def test_auto_refuses_growth_after_delayed_space_settle_across_observations(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((12, 12), (12, 13), (13, 13), (13, 13)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_auto_refuses_delayed_space_over_typed_bound(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="auto",
            stale_samples=((6, 6), (13, 13), (13, 13), (13, 14)),
            expect_text=None,
            expect_stage=b"auto_caret_not_ready",
        )

    def test_pause_refuses_cumulative_typing_span_over_typed_bound(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="pause",
            stale_samples=((6, 6), (9, 9), (9, 9), (9, 9), (9, 9)),
            expect_text=None,
            expect_stage=b"current_word_caret_not_ready",
        )

    def test_pause_allows_cumulative_typing_span_within_typed_bound(self) -> None:
        self.assert_in_job_typing_span_transition(
            prefix="before ",
            typed_word="ghbdtn",
            trigger="pause",
            stale_samples=((7, 7), (9, 9), (9, 9), (9, 9), (9, 9)),
            expect_text="before привет",
        )

    def test_auto_preserves_editor_initial_capital_and_inverse(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "typed word")
        # Writer capitalizes the first word of a paragraph before selection.
        self.entry.set_text("Ghbdtn")
        self.entry.set_position(-1)
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "capitalized auto correction")
        self.assertEqual(self.entry.get_text(), "Привет ")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "Ghbdtn ", "exact capitalized undo")
        self.assertEqual(self.keyboard_group(), 0)

    def test_pause_accepts_native_initial_capital(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "physical word")
        self.entry.set_text("Ghbdtn")
        self.entry.set_position(-1)
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "manual layout follows visible capitalization")
        self.assertEqual(self.entry.get_text(), "Привет")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "Ghbdtn", "exact native undo")

    def test_auto_rejects_other_editor_case_changes(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "typed word")
        self.entry.set_text("GhbdTn")
        self.entry.set_position(-1)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: b"Word edit dispatch status=" in self.harness.stderr,
                        "changed word evaluated")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.entry.get_text(), "GhbdTn ")
        self.assertEqual(self.keyboard_group(), 0)

    def test_auto_after_deleting_separator_and_retyping_ending(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("g")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "g ", "committed prefix")
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("hbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "rejoined word")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "rejoined word analyzed once")
        self.assertEqual(self.entry.get_text(), "привет ")
        self.assertEqual(self.entry.get_position(), 7)
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "whole-word inverse")
        self.assertEqual(self.keyboard_group(), 0)

    def test_auto_rejoins_prefix_after_erasing_the_next_word(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("g")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("zz")
        self.pump_until(lambda: self.entry.get_text() == "g zz", "two words")
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("hbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "rejoined word")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "rejoined prefix after erasing next word")
        self.assertEqual(self.entry.get_text(), "привет ")

    def test_manual_after_space_reopen(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("test")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "test ", "first boundary")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "manual after space")
        self.assertEqual(self.entry.get_text(), "еуые ")
        self.check_reopened_override("еуые", "яя", 1)

    def test_undo_after_space_reopen(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "initial auto")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_word_dispatches(2, "manual inverse")
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.check_reopened_override("ghbdtn", "zz", 2)

    def test_gtk_reopen_after_multiword_inverse(self) -> None:
        self.prepare_word_editor()
        hold = self.type_before_delayed_correction("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn zz", "live tail")
        hold.unlink()
        self.wait_word_dispatches(1, "automatic correction before tail")
        self.assertEqual(self.entry.get_text(), "привет zz")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_word_dispatches(2, "exact inverse with tail")
        self.assertEqual(self.entry.get_text(), "ghbdtn zz")
        self.erase_tail_and_recommit("ghbdtn", 2)
        self.assertEqual(self.stats_fields()[1]["history_words"], "1")

    def check_reopened_override(self, word: str, tail: str, count: int) -> None:
        self.harness.type_word("zz")
        self.pump_until(lambda: self.entry.get_text() == word + " " + tail, "next word")
        self.erase_tail_and_recommit(word, count)

    def erase_tail_and_recommit(self, word: str, count: int) -> None:
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == word, "reopened override")
        self.harness.send_key(KEY_SPACE)
        self.wait_event_loop_idle("manual override retained across the boundary")
        self.pump_for(.2)
        self.assertEqual(self.entry.get_text(), word + " ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], str(count))

    def test_erasing_next_word_preserves_manual_override(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        for count, word in enumerate(("привет", "ghbdtn"), 1):
            self.harness.send_key(KEY_PAUSE)
            self.wait_word_dispatches(count, "manual layout override")
            self.assertEqual(self.entry.get_text(), word)
        self.harness.send_key(KEY_SPACE)
        self.harness.send_key(KEY_SPACE)
        for word in ("zz", "x"):
            self.harness.type_word(word)
            self.pump_until(lambda: self.entry.get_text() == "ghbdtn  " + word, "next word")
            for _ in word:
                self.harness.send_key(KEY_BACKSPACE)
            self.pump_until(lambda: self.entry.get_text() == "ghbdtn  ", "return to two spaces")
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("z")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn z", "one space remains")
        for _ in range(2):
            self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "reopened word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: int(self.stats_fields()[1]["analyzed"]) >= 2,
                        "both boundaries analyzed")
        self.pump_for(.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")

    def test_pause_recovers_after_unavailable_retained_origin(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "first correction")
        helper = self.session_bridge_process
        self.assertIsNone(helper.poll())
        self.assertEqual(os.readlink(f"/proc/{helper.pid}/ns/pid"),
                         os.readlink("/proc/self/ns/pid"))
        self.assertNotEqual(os.readlink("/proc/self/ns/pid"),
                            os.environ["PUNTO_E2E_OUTER_PID_NAMESPACE"])
        os.kill(helper.pid, signal.SIGSTOP)
        try:
            self.harness.type_word("f")
            self.pump_until(lambda: self.entry.get_text() == "привета",
                            "typing through an unavailable editor probe")
        finally:
            os.kill(helper.pid, signal.SIGCONT)
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(2, "fresh verification after recovery")
        self.assertEqual(self.entry.get_text(), "ghbdtnf")

    def test_auto_new_word_after_removing_one_of_two_spaces(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("left")
        self.harness.send_key(KEY_SPACE)
        self.harness.send_key(KEY_SPACE)
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "left ghbdtn", "one separator remains")
        self.harness.send_key(KEY_SPACE)
        self.wait_word_dispatches(1, "only the new word is corrected")
        self.assertEqual(self.entry.get_text(), "left привет ")
        self.assertEqual(self.entry.get_selection_bounds(), ())

    def test_auto_refuses_untracked_prefix_and_pause_recovers(self) -> None:
        self.prepare_word_editor()
        self.entry.set_text("left ghbdtn")
        self.entry.set_position(-1)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "left ghbdtnghbdtn", "typed ending")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: b"Word edit dispatch status=" in self.harness.stderr,
                        "AUTO candidate evaluated")
        self.assertEqual(self.entry.get_text(), "left ghbdtnghbdtn ")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "left приветпривет ",
                        "Pause obtains the entire native word including untracked prefix")
        self.wait_word_dispatches(1, "manual recovery")
        self.assertEqual(self.entry.get_position(), len("left приветпривет "))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_auto_layout_changes_real_editor_text(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "original word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет ", "auto correction")
        self.assertEqual(self.entry.get_position(), 7)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "startup clipboard baseline",
        )
        self.harness.type_word("f")
        self.pump_until(
            lambda: self.entry.get_text() == "привет а", "corrected keyboard layout"
        )

    def test_word_layout_corrects_left_adjacent_duplicate_without_moving_caret(self) -> None:
        self.prepare_word_editor()
        self.entry.set_text("a suffix")
        self.entry.set_position(0)
        self.harness.type_word("a")
        self.pump_until(
            lambda: self.entry.get_text() == "aa suffix"
            and self.entry.get_position() == 1,
            "adjacent duplicate source before correction",
        )
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.entry.get_text() == "фa suffix",
            "only the newly typed left duplicate corrected",
        )
        self.assertEqual(self.entry.get_position(), 1)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_word_layout_rejects_desktop_disturbance_without_retargeting(self) -> None:
        self.prepare_word_editor()
        self.entry.set_text("a suffix")
        self.entry.set_position(0)
        self.harness.type_word("a")
        self.pump_until(
            lambda: self.entry.get_text() == "aa suffix"
            and self.entry.get_position() == 1,
            "adjacent duplicate before disturbed desktop transition",
        )
        self.layout_shortcut.selection_disturbance = True
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.layout_shortcut.selection_disturbances == 1,
            "disturbed duplicate desktop transition",
        )
        self.pump_until(
            lambda: "rejection_stage=layout_cleanup_foreign_raw_key"
            in self.harness.diagnostic(),
            "raw-key rejection after desktop disturbance",
        )
        self.assertEqual(self.entry.get_text(), "aa suffix")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.layout_shortcut.selection_disturbances, 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def assert_initial_xinput_failure_is_safe(self, stage: str, *, case: bool = False) -> None:
        self.prepare_word_editor()
        activations = self.desktop_activation_count()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "xinput clipboard sentinel")
        arm = pathlib.Path("/run", f"punto-e2e-fail-initial-xinput-{stage}")
        consumed = pathlib.Path(
            "/run", f"punto-e2e-initial-xinput-{stage}-fault-consumed"
        )
        unsafe = pathlib.Path(
            "/run/punto-e2e-unsafe-xcb-get-setup-after-xinput-failure"
        )
        for marker in (arm, consumed, unsafe):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        arm.touch(mode=0o600)
        started = time.monotonic()
        modifiers = (KEY_LEFTCTRL,) if case else ()
        rejection = ("Word edit dispatch status=0" if case
                     else "Word edit dispatch status=0 rejection_stage=xinput")
        self.send_chord(modifiers)
        self.pump_until(consumed.exists, f"initial XInput {stage} fault consumed")
        self.pump_until(
            lambda: rejection in self.harness.diagnostic(),
            f"initial XInput {stage} rejection",
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(arm.exists())
        self.assertFalse(unsafe.exists())
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_position(), 6)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "xinput clipboard sentinel",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_source_role(), 0)
        self.assertEqual(self.desktop_activation_count(), activations)
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK ENABLED\n")
        source = "ghbdtn"
        if case:
            self.harness.type_word("a")
            source += "a"
            self.pump_until(lambda: self.entry.get_text() == source,
                            "ordinary key appends after refused case edit")
        expected = source.upper() if case else "привет"
        self.send_chord(modifiers)
        self.pump_until(
            lambda: self.entry.get_text() == expected,
            f"healthy correction after initial XInput {stage} fault",
        )
        self.assertEqual(self.entry.get_position(), len(expected))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.desktop_activation_count(), activations if case else activations + 1)
        self.assertEqual(self.keyboard_group(), 0 if case else 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == expected + ("f" if case else "а"),
                        "next ordinary key follows the recovered source")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "xinput clipboard sentinel")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_word_layout_rejects_initial_xinput_barrier_failure(self) -> None:
        self.assert_initial_xinput_failure_is_safe("barrier")

    def test_word_layout_rejects_initial_xinput_version_failure(self) -> None:
        self.assert_initial_xinput_failure_is_safe("version")

    def test_word_case_rejects_initial_xinput_barrier_failure(self) -> None:
        self.assert_initial_xinput_failure_is_safe("barrier", case=True)

    def test_word_case_rejects_initial_xinput_version_failure(self) -> None:
        self.assert_initial_xinput_failure_is_safe("version", case=True)

    def prepare_russian_textview_word(self):
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.set_desktop_layout(1)
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("Russian TextView focus", widget=editor)
        document = editor.get_buffer()
        self.harness.type_word("hello")
        self.harness.send_key(KEY_TAB)
        self.pump_until(
            lambda: document.get_text(*document.get_bounds(), True) == "руддщ\t",
            "actual Russian word and literal Tab require manual plaintext paste",
        )
        return document





    def assert_word_layout_rejects_incomplete_raw_key_history(
        self, arm_marker: str
    ) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        markers = {
            name: pathlib.Path("/run", "punto-e2e-" + name)
            for name in (
                arm_marker,
                "overflow-raw-events-drained",
                "raw-observation-returned-before-drain",
            )
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        markers[arm_marker].touch(mode=0o600)
        started = time.monotonic()
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: any(
                stage in self.harness.diagnostic()
                for stage in (
                    "rejection_stage=layout_bridge_raw_key_preflight",
                    "rejection_stage=layout_transition_raw_key_incomplete",
                    "rejection_stage=layout_cleanup_foreign_raw_key",
                    "rejection_stage=layout_cleanup_raw_key_incomplete",
                )
            ),
            "bounded rejection of incomplete raw-key history",
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(
            markers["raw-observation-returned-before-drain"].exists()
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_word_layout_rejects_raw_key_count_overflow_boundedly(self) -> None:
        self.assert_word_layout_rejects_incomplete_raw_key_history(
            "arm-overflow-raw-events"
        )

    def test_word_layout_rejects_raw_key_time_overflow_boundedly(self) -> None:
        self.assert_word_layout_rejects_incomplete_raw_key_history(
            "arm-slow-raw-events"
        )

    def test_word_layout_rejects_raw_key_observation_failure(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        marker = pathlib.Path(
            "/run/punto-e2e-arm-fail-raw-event-observation"
        )
        marker.unlink(missing_ok=True)
        marker.touch(mode=0o600)
        self.addCleanup(marker.unlink, missing_ok=True)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: any(
                stage in self.harness.diagnostic()
                for stage in (
                    "rejection_stage=layout_transition_raw_key_observation",
                    "rejection_stage=layout_cleanup_foreign_raw_key",
                )
            ),
            "raw-key observation failure rejects before replay",
        )
        self.assertFalse(marker.exists(), "raw-key fault injection was reached")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_word_hotkey_waits_for_modifier_release(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "original word")
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "hELLo")
        self.harness.send_events([
            (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "hELLo")
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "HellO", "released hotkey")

    def prepare_slow_accessible_origin(self) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_slow_origin_entry_type"):
            class SlowOrigin(Gtk.EntryAccessible):
                __gtype_name__ = "PuntoE2ESlowOriginAccessible"

                def do_ref_state_set(self):
                    widget = self.get_widget()
                    if widget is not None and widget.origin_delay:
                        delay, widget.origin_delay = widget.origin_delay, 0
                        widget.origin_delays += 1
                        time.sleep(delay)
                    return Gtk.EntryAccessible.do_ref_state_set(self)

            class SlowEntry(Gtk.Entry):
                __gtype_name__ = "PuntoE2ESlowOriginEntry"

            SlowEntry.set_accessible_type(SlowOrigin)
            type(self)._slow_origin_entry_type = SlowEntry
        self.window.remove(self.entry)
        self.entry = type(self)._slow_origin_entry_type()
        self.entry.origin_delay = 0
        self.entry.origin_delays = 0
        self.entry.connect("key-press-event", self._record_key, "press")
        self.entry.connect("key-release-event", self._record_key, "release")
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "slow editor focus")
        self.prepare_word_editor()
        self.pump_until(lambda: "editor_warmed" in self.harness.diagnostic(),
                        "native editor origin warmup")

    def test_auto_layout_slow_accessible_origin(self) -> None:
        self.prepare_slow_accessible_origin()
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        # Hold Shift so an idle warmup cannot consume the one-shot provider delay.
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.key_is_down(KEY_LEFTSHIFT), "held physical Shift")
        self.pump_for(.15)
        self.entry.origin_delay = .04
        started = time.monotonic()
        self.harness.send_key(LETTER_CODES["g"])
        self.pump_until(lambda: self.entry.get_text() == "G", "bounded first physical key")
        self.assertLess(time.monotonic() - started, .2)
        self.assertEqual(self.entry.origin_delays, 1)
        self.assertIn("origin_capture_result sequence=1 present=1",
                      self.harness.diagnostic())
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)])
        self.harness.type_word("hbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "Привет ",
                        "slow native provider still authorizes automatic correction")
        self.wait_word_dispatches(1, "slow-origin correction dispatched")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertFalse(self.key_is_down(KEY_LEFTSHIFT))
        self.assertIsNone(self.harness.process.poll())

    def test_selection_layout_during_slow_accessible_origin(self) -> None:
        self.prepare_slow_accessible_origin()
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.key_is_down(KEY_LEFTSHIFT), "held physical Shift")
        self.pump_for(.15)
        self.entry.origin_delay = .04
        # Queue the selection and command before pumping the provider's reply to G.
        self.harness.send_key(LETTER_CODES["g"])
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)])
        self.send_chord((KEY_LEFTCTRL,), LETTER_CODES["a"])
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "П", "Shift+Pause converts selected G")
        self.wait_word_dispatches(1, "selection dispatched after the slow origin capture")
        self.assertEqual(self.entry.origin_delays, 1)
        self.assertIn(b"origin_capture_result sequence=1 present=1", self.harness.stderr)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)

    def test_auto_layout_expired_accessible_origin_recovers(self) -> None:
        self.prepare_slow_accessible_origin()
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        daemon_pid = self.harness.process.pid
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.key_is_down(KEY_LEFTSHIFT), "held physical Shift")
        self.pump_for(.15)
        self.entry.origin_delay = .25
        started = time.monotonic()
        self.harness.send_key(LETTER_CODES["g"])
        self.pump_until(lambda: self.entry.get_text() == "G", "first physical key remains deliverable")
        forwarded = [stamp for stamp, event_type, code, value in self.harness.relay.snapshot()
                     if event_type == EV_KEY and code == LETTER_CODES["g"] and value == 1]
        self.assertEqual(len(forwarded), 1)
        # The provider blocks GTK; the relay independently timestamps daemon output.
        self.assertLess(forwarded[0] - started, .2)
        self.assertEqual(self.entry.origin_delays, 1)
        self.assertIn("origin_capture_result sequence=1 present=0", self.harness.diagnostic())
        self.harness.send_events([(EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)])
        self.harness.type_word("hbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: int(self.stats_fields()[1].get("need_switch", "0")) >= 1,
                        "unconfirmed automatic candidate was classified")
        self.wait_event_loop_idle("expired-origin candidate finished without a GUI edit")
        self.assertEqual(self.entry.get_text(), "Ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "Ghbdtn привет ",
                        "next confirmed word corrects after provider timeout")
        self.wait_word_dispatches(1, "automatic correction recovered without restart")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTSHIFT, KEY_LEFTCTRL, KEY_LEFTALT, KEY_PAUSE):
            self.assertFalse(self.key_is_down(key))

    def test_auto_layout_preserves_russian_letter_endings(self) -> None:
        self.prepare_word_editor()
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        self.harness.type_word("rke")
        self.harness.send_key(KEY_COMMA)
        self.pump_until(lambda: self.entry.get_text() == "rke,",
                        "wrong-layout word ending in Russian letter б")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "клуб ",
                        "autocorrection includes final Russian letter")
        self.wait_word_dispatches(1, "whole Russian word dispatched")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_auto_layout_converts_trailing_key_levels(self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        activations = self.desktop_activation_count()
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        clipboard_owner = self.selection_owner("CLIPBOARD")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_DOT)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn.", "punctuated word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "приветю ", "trailing main-keyboard level is converted physically"
        )
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual((self.entry.get_position(), self.entry.get_selection_bounds()),
                         (8, ()))
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.wait_word_dispatches(1, "punctuation correction completed")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "приветю а",
                        "next physical input after punctuation uses RU")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_PAUSE):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())

    def test_auto_layout_ending_key_levels_match_native_xkb(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        daemon = (self.harness.process.pid, process_start_time(self.harness.process.pid))
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        endings = ((KEY_DOT, False), (KEY_KPDOT, False),
                   (3, True), (4, True), (5, True), (7, True), (8, True),
                   (55, False), (74, False), (78, False), (KEY_KPSLASH, False))
        cases = [(group, 16, "pyftim" if group == 0 and ending == (8, True)
                  else "ghbdtn" if group == 0 else "after", (ending,))
                 for group in (0, 1) for ending in endings]
        cases.extend(((1, 16, "after", ((KEY_SLASH, True),)),
                      (1, 18, "after", ((KEY_COMMA, False),)),
                      (0, 16, "ghbdtn", ((KEY_KPSLASH, True), (3, True)))))

        def visible(code, group, shifted, locks):
            symbol = self.lookup_test_keysym(code, group, locks | int(shifted))
            value = Gdk.keyval_to_unicode(Gdk.keyval_from_name(symbol))
            self.assertGreater(value, 0, "AUTO source and target use actual native XKB glyphs")
            return chr(value)

        for group, locks, core, tail in cases:
            with self.subTest(group=group, locks=locks, core=core, tail=tail):
                self.set_desktop_layout(group)
                self.keyboard_locks(locks)
                self.entry.set_text("")
                self.harness.send_key(KEY_RIGHT)
                keys = tuple((LETTER_CODES[character], False) for character in core) + tail
                source = "".join(visible(code, group, shifted, locks) for code, shifted in keys)
                target = "".join(visible(code, 1 - group, shifted, locks) for code, shifted in keys)
                dispatches = int(self.stats_fields()[1]["word_dispatches"])
                for code, shifted in keys:
                    self.harness.send_key(code, shifted)
                self.pump_until(lambda: self.entry.get_text() == source, "physical word and ending before AUTO boundary")
                self.harness.send_key(KEY_SPACE)
                self.pump_until(lambda: self.entry.get_text() == target + " ",
                                "AUTO converts every ending key through its target layout level")
                self.wait_word_dispatches(dispatches + 1, "whole token including ending dispatched automatically")
                self.assertEqual(self.entry.get_selection_bounds(), ())
                self.assertEqual(self.entry.get_position(), len(target) + 1)
                self.assertEqual(self.keyboard_group(), 1 - group)
                self.assertEqual(self.desktop_source_role(), 1 - group)
                self.assertEqual(self.keyboard_locks(), locks)
                self.harness.type_word("f")
                following = target + " " + visible(LETTER_CODES["f"], 1 - group, False, locks)
                self.pump_until(lambda: self.entry.get_text() == following,
                                "next physical glyph follows the AUTO target group and locks")
                self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
                self.assertEqual(self.output_count(KEY_PAUSE), 0, "ending conversion requires no manual hotkey")
                self.assertEqual((self.harness.process.pid, process_start_time(daemon[0])), daemon)
                self.assertIsNone(self.harness.process.poll())
                for code in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                    self.assertFalse(self.key_is_down(code))

    def test_manual_word_case_uses_actual_content_not_stale_history(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "original word")
        self.entry.set_text("other")
        self.entry.set_position(5)
        self.harness.hotkey(KEY_LEFTCTRL, repeat=False)
        self.pump_until(
            lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
            "actual current-range edit decision",
        )
        self.assertEqual(self.entry.get_text(), "OTHER")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 5)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "OTHERf", "next input follows the actual corrected word")

    def send_chord(self, modifiers: tuple[int, ...], key: int = KEY_PAUSE) -> None:
        events = []
        for modifier in modifiers:
            events.extend([(EV_KEY, modifier, 1), (EV_SYN, SYN_REPORT, 0)])
        events.extend([(EV_KEY, key, 1), (EV_SYN, SYN_REPORT, 0),
                       (EV_KEY, key, 0), (EV_SYN, SYN_REPORT, 0)])
        for modifier in reversed(modifiers):
            events.extend([(EV_KEY, modifier, 0), (EV_SYN, SYN_REPORT, 0)])
        self.harness.send_events(events)

    def send_explicit_learning_gesture(self, ctrl=KEY_LEFTCTRL, shift=KEY_LEFTSHIFT) -> None:
        events = []
        for code, value in ((ctrl, 1), (shift, 1),
                            (KEY_BACKSPACE, 1), (KEY_BACKSPACE, 0),
                            (KEY_BACKSPACE, 1), (KEY_BACKSPACE, 0),
                            (shift, 0), (ctrl, 0)):
            events.extend(((EV_KEY, code, value), (EV_SYN, SYN_REPORT, 0)))
        self.harness.send_events(events)

    def assert_rejected_word_edit_preserves_newer_same_client_selection(
            self, stale_text: str, position: int,
            selection: tuple[int, int]) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "tracked source word")
        self.entry.set_text(stale_text)
        self.entry.set_position(position)

        class SelectionRequest(ctypes.Structure):
            _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong),
                        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
                        ("owner", ctypes.c_ulong), ("requestor", ctypes.c_ulong),
                        ("selection", ctypes.c_ulong), ("target", ctypes.c_ulong),
                        ("property", ctypes.c_ulong), ("time", ctypes.c_ulong)]

        gdk = ctypes.CDLL(ctypes.util.find_library("gdk-3"))
        xlib = ctypes.CDLL(ctypes.util.find_library("X11"))
        xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        xlib.XInternAtom.restype = ctypes.c_ulong
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p)
        requests = []

        @callback_type
        def observe_selection(raw_event, _event, _data):
            request = ctypes.cast(raw_event, ctypes.POINTER(SelectionRequest)).contents
            if request.type == 30 and request.selection == 1:
                utf8 = xlib.XInternAtom(request.display, b"UTF8_STRING", 0)
                if request.target == utf8:
                    requests.append(request.serial)
                    if len(requests) == 2:
                        self.entry.select_region(*selection)
            return 0

        for name in ("gdk_window_add_filter", "gdk_window_remove_filter"):
            getattr(gdk, name).argtypes = [ctypes.c_void_p, callback_type, ctypes.c_void_p]
        gdk.gdk_window_add_filter(None, observe_selection, None)
        self.addCleanup(gdk.gdk_window_remove_filter, None, observe_selection, None)
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: len(requests) >= 2, "selection changed at second real request")
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "stale correction rejected after selection change")
        self.pump_for(0.02)
        self.assertEqual(self.entry.get_text(), stale_text)
        self.assertEqual(self.entry.get_selection_bounds(), selection)
        self.assertFalse(any(name == "Right" for _, name, _ in self.key_events))

    def test_rejected_word_edit_preserves_newer_same_client_selection(self) -> None:
        self.assert_rejected_word_edit_preserves_newer_same_client_selection(
            "other", 5, (0, 2)
        )

    def test_rejected_word_edit_preserves_newer_same_extent_selection(self) -> None:
        self.assert_rejected_word_edit_preserves_newer_same_client_selection(
            "otherx", 6, (0, 5)
        )

    def assert_queued_selection_failure_collapses_and_recovers(
            self, marker_name: str) -> None:
        self.prepare_word_editor()
        marker = pathlib.Path("/run", marker_name)
        marker.unlink(missing_ok=True)
        marker.touch(mode=0o600)
        self.addCleanup(marker.unlink, missing_ok=True)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "source before queued selection failure")
        diagnostic_before = self.harness.diagnostic()
        diagnostic_start = len(diagnostic_before)
        statuses = diagnostic_before.count("Word edit dispatch status=1")
        self.send_chord(())
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=1") > statuses,
            "queued selection failure completed",
        )
        diagnostic = self.harness.diagnostic()[diagnostic_start:]
        refusals = [line for line in diagnostic.splitlines()
                    if line.startswith("[punto] Selection preparation refused ")]
        self.assertEqual(len(refusals), 1, "one fresh selection preparation refusal")
        self.assertRegex(
            refusals[0],
            r"^\[punto\] Selection preparation refused phase=tap stroke=[0-9]+ "
            r"context_failure=[0-9]+ prepared=1 cancelled=[01] connection_open=[01] "
            r"elapsed_us=[0-9]+ remaining_us=-?[0-9]+$",
        )
        self.assertLess(diagnostic.index(refusals[0]),
                        diagnostic.index("Word edit dispatch status=1"))
        self.assertNotIn("ghbdtn", diagnostic, "diagnostics do not expose source text")
        self.pump_until(lambda: self.entry.get_selection_bounds() == (),
                        "queued partial selection collapsed")
        self.assertFalse(marker.exists(), "fault was consumed in the actual selection phase")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn hello",
                        "fresh input appends after queued selection failure")
        self.send_chord(())
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn руддщ",
                        "correction recovers after queued selection failure")

    def test_first_queued_selection_failure_collapses_and_recovers(self) -> None:
        self.assert_queued_selection_failure_collapses_and_recovers(
            "punto-e2e-fail-first-selection-stroke-request"
        )

    def test_middle_queued_selection_failure_collapses_and_recovers(self) -> None:
        self.assert_queued_selection_failure_collapses_and_recovers(
            "punto-e2e-fail-middle-selection-stroke-request"
        )

    def test_preexisting_same_client_selection_is_not_cleanup_authority(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello",
                        "tracked word before selection baseline")
        self.entry.select_region(0, 2)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (0, 2),
                        "preexisting same-client selection")
        statuses = self.harness.diagnostic().count(
            "Word edit dispatch status=0"
        )
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0") > statuses,
            "baseline-only correction rejected",
        )
        self.assertEqual(self.entry.get_text(), "hello")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 2))
        self.assertFalse(any(name == "Right" for _, name, _ in self.key_events))

    def assert_selection_correction(self, source: str, replacement: str,
                                    modifiers: tuple[int, ...], *,
                                    paste: bool = False) -> None:
        self.prepare_entry_selection()
        clipboard_owner = self.selection_owner("CLIPBOARD")
        pastes = []
        handler = self.entry.connect("paste-clipboard", lambda _editor: pastes.append(True))
        self.addCleanup(self.entry.disconnect, handler)
        original = "before " + source + " after"
        self.entry.set_text(original)
        self.entry.select_region(7, 7 + len(source))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                        "selected source text")
        self.send_chord(modifiers)
        self.pump_until(lambda: self.entry.get_text() == "before " + replacement + " after",
                        "selection transformation changes only selected range")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 7 + len(replacement))
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        if paste:
            self.wait_word_dispatches(1, "paste selection dispatched")
            self.assertEqual(len(pastes), 1, "unrepresentable selection uses guarded paste")
        else:
            self.assertFalse(pastes, "representable selection uses no paste chord")
            self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "clipboard preserved by selection replacement")

    def test_selection_layout_hotkey_changes_real_editor_text(self) -> None:
        paste_presses = sum(
            phase == "press" and name in {"v", "V"}
            for phase, name, _ in self.key_events
        )
        self.assert_selection_correction("ghbdtn", "привет", (KEY_LEFTSHIFT,))
        self.assertEqual(
            sum(
                phase == "press" and name in {"v", "V"}
                for phase, name, _ in self.key_events
            ),
            paste_presses,
        )
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before привета after",
                        "next typed symbol uses the selected target layout")

    def test_shift_release_and_pause_in_one_frame_change_word(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "word ready")
        self.harness.send_events([
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_KEY, KEY_PAUSE, 1),
            (EV_SYN, SYN_REPORT, 0), (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "привет", "whole word")
        self.assertFalse(self.key_is_down(KEY_LEFTSHIFT))

    def test_shift_press_and_pause_in_one_frame_change_selection(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("first ghbdtn")
        self.entry.select_region(6, 12)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "selected range ready")
        self.harness.send_events([
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_KEY, KEY_PAUSE, 1),
            (EV_SYN, SYN_REPORT, 0), (EV_KEY, KEY_PAUSE, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "first привет", "selection only")
        self.assertFalse(self.key_is_down(KEY_LEFTSHIFT))

    def test_selection_change_while_pause_held_requires_fresh_press(self) -> None:
        self.check_selection_at_press(buffered=False)

    def test_selection_change_before_pause_frame_end(self) -> None:
        self.check_selection_at_press(buffered=True)

    def test_empty_selection_cannot_adopt_later_range(self) -> None:
        self.check_selection_at_press(buffered=True, empty=True)

    def test_native_select_all_and_pause_after_primary_release(self) -> None:
        self.prepare_released_primary()
        self.send_chord((KEY_LEFTCTRL,), LETTER_CODES["a"])
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "native Ctrl+A publishes PRIMARY")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "immediate Shift+Pause corrects the native selection")

    def test_buffered_select_all_refuses_late_primary(self) -> None:
        self.check_pending_select_all_publication("first ghbdtn", (6, 12), 0.150,
                                                  accepted=False, buffered=True)

    def test_pending_select_all_accepts_delayed_full_primary(self) -> None:
        self.check_pending_select_all_publication("ghbdtn", (0, 6), 0.040, accepted=True)

    def test_pending_select_all_refuses_late_full_primary(self) -> None:
        self.check_pending_select_all_publication("ghbdtn", (0, 6), 0.150, accepted=False)

    def test_pending_select_all_refuses_leading_partial_primary(self) -> None:
        self.check_pending_select_all_publication("ghbdtn after", (0, 6), 0.020, accepted=False)

    def test_delayed_select_all_refuses_renewal_of_previous_primary(self) -> None:
        self.check_pending_select_all_publication("ghbdtn", (0, 6), 0.040,
                                                  accepted=False, previous_selection=True)

    def check_pending_select_all_publication(self, original: str, bounds: tuple[int, int],
                                             delay: float, *, accepted: bool,
                                             buffered: bool = False,
                                             previous_selection: bool = False) -> None:
        if previous_selection:
            self.prepare_released_primary()
        else:
            self.prepare_word_editor()
            self.entry.set_text(original)
            self.entry.set_position(-1)
        self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
        forwarded = []

        def delay_select_all(_entry, event):
            if (Gdk.keyval_name(event.keyval) in ("a", "A") and
                    event.state & Gdk.ModifierType.CONTROL_MASK):
                forwarded.append(True)
                return True
            return False

        self.entry.connect("key-press-event", delay_select_all)
        self.send_chord((KEY_LEFTCTRL,), LETTER_CODES["a"])
        self.pump_until(lambda: forwarded == [True], "forwarded Ctrl+A received")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_owner() != 0, previous_selection,
                         "X11 PRIMARY owner before Pause")
        def publish():
            self.pump_for(delay)
            self.entry.select_region(*bounds)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                            "first PRIMARY published")

        if buffered:
            with self.pending_pause(KEY_LEFTSHIFT, buffered=True, stop_daemon=False):
                publish()
            self.harness.send_events([
                (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
            ])
            self.pump_until(lambda: self.output_count(KEY_LEFTSHIFT, 0) > 0, "Shift released")
        else:
            self.send_chord((KEY_LEFTSHIFT,))
            publish()
        if accepted:
            self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                            "pending Pause completes admission")
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1",
                             self.harness.diagnostic())
            self.pump_until(lambda: self.entry.get_text() == "привет",
                            "pending Pause corrects the first full select-all publication")
            return
        if not buffered and not previous_selection and bounds != (0, len(original)):
            self.pump_until(lambda: "selection_source_full_range" in self.harness.diagnostic(),
                            "authoritative full-field proof rejected the partial publication")
        if previous_selection:
            self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
                            "the earlier selection identity cannot authorize its renewal")
        self.wait_event_loop_idle("selection command completed without a replacement")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(self.entry.get_selection_bounds(), bounds)
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == original.replace("ghbdtn", "привет"),
                        "fresh press corrects the selection")

    def prepare_released_primary(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, -1)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "previous PRIMARY owner")
        self.entry.set_position(-1)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
                        "PRIMARY released")
        self.wait_event_loop_idle("observer sees the empty PRIMARY interval")

    def test_buffered_pause_expiry_preserves_selection(self) -> None:
        self.check_selection_at_press(buffered=True, expire=True)

    def check_selection_at_press(self, *, buffered: bool, expire: bool = False,
                                 empty: bool = False) -> None:
        self.prepare_entry_selection()
        original = "first ghbdtn"
        self.entry.set_text(original)
        if empty:
            self.entry.set_position(-1)
            self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
            self.assertEqual(self.entry.get_selection_bounds(), ())
        else:
            first = (6, len(original)) if expire else (0, 5)
            self.entry.select_region(*first)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY)
                            == original[slice(*first)],
                            "first selection published")
        with self.pending_pause(KEY_LEFTSHIFT, buffered=buffered):
            if expire:
                self.pump_for(0.12)
            else:
                self.entry.select_region(6, len(original))
                self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                                "selection changed before release")
        self.harness.send_events([
            (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.output_count(KEY_LEFTSHIFT, 0) > 0, "Shift released")
        self.pump_for(0.25)
        self.assertEqual(self.entry.get_text(), original)
        self.assertEqual(self.entry.get_selection_bounds(), (6, len(original)))
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "first привет",
                        "fresh command corrects the new selection")

    def test_selection_layout_long_plain_paste_and_immediate_inverse(self) -> None:
        self.prepare_entry_selection()
        source = "a" * 147
        self.entry.set_text("before " + source + " after")
        self.entry.select_region(7, 7 + len(source))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                        "complete long selection published")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "before " + "ф" * 147 + " after",
                        "complete selected range converted")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "before " + source + " after",
                        "long selection restored with neighbours intact", timeout=4)
        self.assertEqual(self.entry.get_position(), 7 + len(source))
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before " + source + "f after",
                        "typing resumes at the restored caret")

    def test_selection_case_keeps_plain_trailing_spaces(self) -> None:
        self.assert_selection_correction("AbC🙂  ", "aBc🙂  ", (KEY_LEFTALT,), paste=True)
        self.assertEqual(self.keyboard_group(), 0)

    def test_selection_layout_converts_both_letter_groups(self) -> None:
        self.assert_selection_correction("helloпривет", "руддщghbdtn", (KEY_LEFTSHIFT,))

    def test_selection_layout_preserves_primary_key_levels(self) -> None:
        self.assert_selection_correction(
            "бБюЮжЖэЭхХъЪёЁ", ",<.>;:'\"[{]}`~", (KEY_LEFTSHIFT,))
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before ,<.>;:'\"[{]}`~f after",
                        "next key after canonical primary-key conversion")

    def test_selection_layout_preserves_shifted_digit_levels(self) -> None:
        self.assert_layout_follows_actual_source(
            "a!@#$%^&*()", 0, 'ф!"№;%:?*()', 1, selected=True)

    def test_selection_layout_derives_shift_under_caps_lock(self) -> None:
        self.prepare_entry_selection()
        self.keyboard_locks(2)
        self.entry.set_text("бБ")
        self.entry.select_region(0, -1)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "бБ",
                        "selected Russian comma levels under Caps Lock")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "<,",
                        "canonical physical Shift levels under current Caps Lock")
        self.assertEqual(self.keyboard_locks(), 2)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "<,F", "Caps Lock survives selected conversion")

    def test_selection_layout_uses_active_group_without_letters(self) -> None:
        self.assert_layout_follows_actual_source(":", 1, "^", 0, selected=True)

    def test_selection_layout_uses_english_group_without_letters(self) -> None:
        self.assert_layout_follows_actual_source(":", 0, "Ж", 1, selected=True)

    def test_selection_layout_unique_english_symbols_keep_russian_target(self) -> None:
        self.assert_layout_follows_actual_source("@#$^&", 1, '"№;:?', 1, selected=True)

    def test_selection_layout_unique_russian_symbol_keeps_english_target(self) -> None:
        self.assert_layout_follows_actual_source("№", 0, "#", 0, selected=True)

    def test_selection_case_right_control_left_alt_alias(self) -> None:
        self.assert_selection_correction("sEleCt", "SeLEcT", (KEY_RIGHTCTRL, KEY_LEFTALT))
        self.assertFalse(self.key_is_down(KEY_RIGHTCTRL))
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before SeLEcTf after",
                        "right-Control plus left-Alt case alias preserves surrounding text and caret")

    def test_current_word_layout_preserves_shifted_russian_comma(self) -> None:
        self.prepare_word_editor()
        self.set_desktop_layout(1)
        self.harness.type_word("g")
        self.harness.send_key(KEY_COMMA, shifted=True)
        self.pump_until(lambda: self.entry.get_text() == "пБ", "physical shifted Russian comma")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "g<", "same physical Shift in target group")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "g<f", "next key after shifted comma")

    def test_current_word_key_levels_match_native_xkb(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        daemon_pid = self.harness.process.pid
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        cases = ((KEY_COMMA, False), (KEY_COMMA, True),
                 (KEY_KPDOT, False), (KEY_KPSLASH, False),
                 (KEY_KPSLASH, True),
                 (KEY_SLASH, False), (KEY_SLASH, True))

        def visible(code, group, shifted, locks):
            symbol = self.lookup_test_keysym(code, group, locks | int(shifted))
            value = Gdk.keyval_to_unicode(Gdk.keyval_from_name(symbol))
            self.assertGreater(value, 0, "physical test key has an actual XKB glyph")
            return chr(value)

        for group in (0, 1):
            for locks in (16, 18):
                for code, shifted in cases:
                    with self.subTest(group=group, locks=locks, code=code, shifted=shifted):
                        self.set_desktop_layout(group)
                        self.keyboard_locks(locks)
                        self.entry.set_text("")
                        self.harness.send_key(KEY_RIGHT)
                        source = visible(LETTER_CODES["g"], group, False, locks)
                        source += visible(code, group, shifted, locks)
                        target = visible(LETTER_CODES["g"], 1 - group, False, locks)
                        target += visible(code, 1 - group, shifted, locks)
                        self.harness.type_word("g")
                        self.harness.send_key(code, shifted)
                        self.pump_until(lambda: self.entry.get_text() == source,
                                        "actual physical source before native conversion")
                        dispatches = int(self.stats_fields()[1]["word_dispatches"])
                        self.harness.send_key(KEY_PAUSE)
                        self.pump_until(lambda: self.entry.get_text() == target,
                                        "native source and target match actual XKB key levels")
                        self.wait_word_dispatches(dispatches + 1, "physical-key operation dispatched")
                        self.assertEqual(self.keyboard_group(), 1 - group)
                        self.assertEqual(self.keyboard_locks(), locks)
                        self.assertEqual(self.entry.get_selection_bounds(), ())
                        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
                        self.harness.type_word("f")
                        following = target + visible(LETTER_CODES["f"], 1 - group, False, locks)
                        self.pump_until(lambda: self.entry.get_text() == following,
                                        "next glyph retains target group and locks")
                        self.assertEqual(self.harness.process.pid, daemon_pid)
                        self.assertIsNone(self.harness.process.poll())
                        for modifier in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                            self.assertFalse(self.key_is_down(modifier))

    def assert_physical_layout_roundtrip(self, keys: tuple[tuple[int, bool], ...],
                                        group: int, locks: int,
                                        *, extend: bool = False) -> None:
        def visible(code, selected_group, shifted=False):
            symbol = self.lookup_test_keysym(code, selected_group, locks | int(shifted))
            value = Gdk.keyval_to_unicode(Gdk.keyval_from_name(symbol))
            self.assertGreater(value, 0, "roundtrip source has an actual native XKB glyph")
            return chr(value)

        self.set_desktop_layout(group)
        self.keyboard_locks(locks)
        self.entry.set_text("")
        self.harness.send_key(KEY_RIGHT)
        daemon = (self.harness.process.pid, process_start_time(self.harness.process.pid))
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        dispatches = int(self.stats_fields()[1]["word_dispatches"])
        source = "".join(visible(code, group, shifted) for code, shifted in keys)
        target = "".join(visible(code, 1 - group, shifted) for code, shifted in keys)
        self.assertNotEqual(source, target, "this sequence tests a real layout-dependent change")
        for code, shifted in keys:
            self.harness.send_key(code, shifted)
        self.pump_until(lambda: self.entry.get_text() == source, "native physical-key source before roundtrip")
        for number, expected, selected_group in ((1, target, 1 - group), (2, source, group)):
            self.harness.send_key(KEY_PAUSE)
            self.pump_until(lambda: self.entry.get_text() == expected,
                            "Pause preserves physical key origin through both conversion directions")
            self.wait_word_dispatches(dispatches + number, "physical-key roundtrip operation dispatched")
            self.assertEqual(self.keyboard_group(), selected_group)
            self.assertEqual(self.keyboard_locks(), locks)
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.assertEqual(self.entry.get_position(), len(expected))
            self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.harness.type_word("f")
        following = source + visible(LETTER_CODES["f"], group)
        self.pump_until(lambda: self.entry.get_text() == following, "next glyph uses the restored source layout")
        if extend:
            self.harness.send_key(KEY_PAUSE)
            extended_target = target + visible(LETTER_CODES["f"], 1 - group)
            self.pump_until(lambda: self.entry.get_text() == extended_target,
                            "new input extends the owned key origin instead of reinterpreting its punctuation")
            self.wait_word_dispatches(dispatches + 3, "extended physical history dispatched")
            self.assertEqual(self.keyboard_group(), 1 - group)
            self.assertEqual(self.keyboard_locks(), locks)
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.assertEqual(self.entry.get_position(), len(extended_target))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual((self.harness.process.pid, process_start_time(daemon[0])), daemon)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_current_word_keypad_origin_survives_layout_roundtrip(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        cases = (((LETTER_CODES["g"], False), (KEY_KPDOT, False)),
                 ((LETTER_CODES["g"], False), (KEY_KPSLASH, False)),
                 ((KEY_KP1, False), (KEY_KPDOT, False)))
        for group in (0, 1):
            for keys in cases:
                with self.subTest(group=group, keys=keys):
                    self.assert_physical_layout_roundtrip(
                        keys, group, 16, extend=group == 0 and keys == cases[0])

    def test_current_word_reported_shifted_punctuation_examples(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        keys = tuple((LETTER_CODES[c], False) for c in "pyftim") + ((8, True),)
        self.assert_physical_layout_roundtrip(keys, 0, 16)
        self.assertEqual(self.entry.get_text(), "pyftim&f")
        keys = tuple((LETTER_CODES[c], False) for c in "after") + ((KEY_SLASH, True),)
        self.assert_physical_layout_roundtrip(keys, 1, 16)
        self.assertEqual(self.entry.get_text(), "фаеук,а")

    def test_current_word_shifted_punctuation_roundtrip_matches_native_xkb(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        for group in (0, 1):
            for code in (3, 7, 8, 39):
                with self.subTest(group=group, code=code):
                    self.assert_physical_layout_roundtrip(((code, True),), group, 16)
        self.assert_physical_layout_roundtrip(((KEY_COMMA, False),), 1, 18)
        digits = tuple((code, shifted) for shifted in (False, True) for code in range(2, 12))
        for group in (0, 1):
            with self.subTest(group=group, keys="whole top row"):
                self.assert_physical_layout_roundtrip(digits, group, 16)

    def test_current_word_keypad_origin_survives_undo_and_trailing_space(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        daemon = (self.harness.process.pid, process_start_time(self.harness.process.pid))
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        for undo in (True, False):
            with self.subTest(undo=undo):
                self.set_desktop_layout(0)
                self.keyboard_locks(16)
                self.entry.set_text("")
                self.harness.send_key(KEY_RIGHT)
                dispatches = int(self.stats_fields()[1]["word_dispatches"])
                self.harness.type_word("g")
                self.harness.send_key(KEY_KPDOT)
                trailing = "" if undo else " "
                if trailing:
                    self.harness.send_key(KEY_SPACE)
                source, target = "g." + trailing, "п," + trailing
                self.pump_until(lambda: self.entry.get_text() == source,
                                "keypad decimal source and exact trailing range")
                self.harness.send_key(KEY_PAUSE)
                self.pump_until(lambda: self.entry.get_text() == target, "first keypad conversion")
                self.wait_word_dispatches(dispatches + 1, "keypad source converted once")
                if undo:
                    self.send_chord((KEY_LEFTCTRL,), KEY_Z)
                    self.pump_until(lambda: self.entry.get_text() == source,
                                    "Punto undo restores keypad origin as well as visible text")
                    self.wait_word_dispatches(dispatches + 2, "keypad inverse undo dispatched")
                    self.assertEqual(self.keyboard_group(), 0)
                    self.assertEqual(self.output_count(KEY_Z), 0)
                    self.harness.send_key(KEY_PAUSE)
                    expected, group, count = target, 1, dispatches + 3
                else:
                    self.harness.send_key(KEY_PAUSE)
                    expected, group, count = source, 0, dispatches + 2
                self.pump_until(lambda: self.entry.get_text() == expected,
                                "physical keypad source survives undo or trailing-space roundtrip")
                self.wait_word_dispatches(count, "final keypad provenance operation dispatched")
                self.assertEqual(self.entry.get_selection_bounds(), ())
                self.assertEqual(self.entry.get_position(), len(expected))
                self.assertEqual(self.keyboard_group(), group)
                self.assertEqual(self.keyboard_locks(), 16)
                self.harness.type_word("f")
                self.pump_until(lambda: self.entry.get_text() == expected + ("а" if group else "f"),
                                "next glyph follows the exact restored word and trailing space")
                self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
                self.assertEqual((self.harness.process.pid, process_start_time(daemon[0])), daemon)
                self.assertIsNone(self.harness.process.poll())
                for code in (KEY_PAUSE, KEY_Z, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                    self.assertFalse(self.key_is_down(code))

    def test_current_word_keypad_origin_rejects_same_window_child_switch(self) -> None:
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        other = Gtk.Entry(text="п, ")
        other.connect("key-press-event", self._record_key, "press")
        other.connect("key-release-event", self._record_key, "release")
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(other, False, False, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "keypad source child focused")
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.keyboard_locks(16)
        daemon = (self.harness.process.pid, process_start_time(self.harness.process.pid))
        parent_xid = self.window.get_window().get_xid()
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPDOT)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "g. ", "physical keypad source with committed trailing space")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "п, ", "first child owns the converted keypad source")
        self.wait_word_dispatches(1, "first child keypad correction dispatched")
        other.set_position(-1)
        other.grab_focus()
        self.pump_until(other.has_focus, "identical text in another child of the same X11 window")
        self.assertEqual(self.window.get_window().get_xid(), parent_xid)
        foreign_selection = other.get_selection_bounds()
        foreign_caret = other.get_position()
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        activations = self.desktop_activation_count()
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "stale keypad provenance is refused in another native child")
        self.assertEqual(self.entry.get_text(), "п, ")
        self.assertEqual(other.get_text(), "п, ")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(other.get_selection_bounds(), foreign_selection)
        self.assertEqual(other.get_position(), foreign_caret)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.desktop_activation_count(), activations)
        self.set_desktop_layout(0)
        other.set_text("")
        self.harness.send_key(KEY_RIGHT)
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPDOT)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: other.get_text() == "g. ", "fresh physical keypad input in the new child")
        for count, expected, group in ((2, "п, ", 1), (3, "g. ", 0)):
            self.harness.send_key(KEY_PAUSE)
            self.pump_until(lambda: other.get_text() == expected, "new child owns only its fresh keypad history")
            self.wait_word_dispatches(count, "new child keypad roundtrip dispatched")
            self.assertEqual(self.keyboard_group(), group)
            self.assertEqual(other.get_selection_bounds(), ())
            self.assertEqual(other.get_position(), len(expected))
            self.assertEqual(self.entry.get_text(), "п, ")
        self.harness.type_word("f")
        self.pump_until(lambda: other.get_text() == "g. f", "next glyph stays in the fresh child after recovery")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual((self.harness.process.pid, process_start_time(daemon[0])), daemon)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_keypad_navigation_does_not_become_text_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        for locks, shifted in ((0, False), (16, True)):
            with self.subTest(locks=locks, shifted=shifted):
                self.keyboard_locks(locks)
                self.entry.set_text("ab")
                self.entry.set_position(-1)
                before = len(self.key_events)
                self.harness.send_key(KEY_KP4, shifted)
                self.pump_until(lambda: any(phase == "release" and name == "KP_Left"
                                           for phase, name, _ in self.key_events[before:]),
                                "keypad navigation reaches the native editor")
                self.assertEqual(self.entry.get_text(), "ab")
                self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.keyboard_locks(16)
        self.entry.set_text("")
        self.harness.send_key(KEY_RIGHT)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "fresh word after keypad navigation")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "native conversion recovers after navigation")
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_external_numlock_change_clears_keypad_navigation_history(self) -> None:
        self.prepare_word_editor()

        def fresh_keyboard_observation():
            ready, _ = self.arm_keyboard_observation()
            self.pump_until(lambda: ready.exists() and ready.read_text().strip().isdecimal(),
                            "fresh private XKB observation has an identified request")
            request = int(ready.read_text())
            self.assertGreater(request, 0)
            self.pump_until(lambda: f"[punto-e2e] keyboard_completed id={request} group=0 "
                            in self.harness.diagnostic(), "the same fresh XKB observation completed")

        self.keyboard_locks(16)
        fresh_keyboard_observation()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "tracked word began with NumLock enabled")
        diagnostic_start = len(self.harness.diagnostic())
        self.keyboard_locks(0)
        fresh_keyboard_observation()
        before = len(self.key_events)
        self.harness.send_key(KEY_KP4)
        self.pump_until(lambda: any(phase == "release" and name == "KP_Left"
                                   for phase, name, _ in self.key_events[before:]),
                        "fresh NumLock observation makes KP4 native navigation")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_position(), 5)
        self.assertIn("[punto-e2e] origin_clear", self.harness.diagnostic()[diagnostic_start:],
                      "navigation clears physical history before any correction request")
        self.assertEqual(self.output_count(KEY_NUMLOCK), 0, "lock changed outside local input handling")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.entry.set_text("")
        self.harness.send_key(KEY_RIGHT)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "fresh word after external lock navigation")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "native correction recovers after navigation")
        self.assertEqual(self.keyboard_locks(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета", "next glyph follows recovered Russian group")
        for key in (KEY_KP4, KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_numeric_keypad_input_keeps_automatic_bypass(self) -> None:
        self.prepare_word_editor()
        self.keyboard_locks(16)
        for code in (KEY_KP1, KEY_KP2, KEY_KP3, KEY_KPDOT):
            self.harness.send_key(code)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "123. ", "numeric keypad input remains literal")
        self.pump_for(0.15)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_foreign_current_word_does_not_borrow_matching_history_suffix(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPSLASH)
        self.pump_until(lambda: self.entry.get_text() == "g/", "tracked physical keypad divide")
        self.entry.set_text("xg/")
        self.entry.set_position(-1)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "чп.",
                        "foreign complete word uses canonical primary slash")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_selected_text_does_not_borrow_keypad_history(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPSLASH)
        self.pump_until(lambda: self.entry.get_text() == "g/", "tracked keypad source before selection")
        self.entry.select_region(0, -1)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "g/",
                        "explicit text selection has no physical-key provenance")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "п.",
                        "selected slash uses canonical primary keyboard mapping")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_selection_hotkeys_without_visible_selection_preserve_receipt(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "physical source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "first word conversion")
        self.wait_word_dispatches(1, "first word dispatched")
        clipboard_owner = self.selection_owner("CLIPBOARD")
        daemon_pid = self.harness.process.pid
        for modifiers in ((KEY_LEFTSHIFT,), (KEY_LEFTALT,),
                          (KEY_LEFTCTRL, KEY_LEFTALT)):
            with self.subTest(modifiers=modifiers):
                rejected = self.harness.diagnostic().count("rejection_stage=selection_range_empty")
                self.send_chord(modifiers)
                self.pump_until(
                    lambda: self.harness.diagnostic().count(
                        "rejection_stage=selection_range_empty") > rejected,
                    "selection-only operation requires a visible nonempty range",
                )
                self.assertEqual(self.entry.get_text(), "привет")
                self.assertEqual(self.entry.get_selection_bounds(), ())
                self.assertEqual(self.entry.get_position(), 6)
                self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
                self.assertEqual(self.keyboard_group(), 1)
                self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
                for key in (*modifiers, KEY_PAUSE):
                    self.assertFalse(self.key_is_down(key))
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "ordinary word reversal survives selection refusal")
        self.wait_word_dispatches(2, "word reversal dispatched")
        self.entry.select_region(0, 6)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "fresh real selection after refusal and word recovery")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh selection succeeds without restart")
        self.wait_word_dispatches(3, "fresh selection dispatched")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета",
                        "next ordinary symbol follows selected target layout")
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_selection_paste_accepts_maximum_utf8_source_range(self) -> None:
        self.prepare_entry_selection()
        source = "ф" * 2046 + "🙂"
        replacement = "a" * 2046 + "🙂"
        self.assertEqual(len(source.encode("utf-8")), 4096)
        self.entry.set_text("before " + source + " after")
        self.entry.select_region(7, 7 + len(source))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                        "maximum-byte Unicode selection exceeds old proof limits")
        pastes = []
        handler = self.entry.connect("paste-clipboard", lambda _editor: pastes.append(True))
        self.addCleanup(self.entry.disconnect, handler)
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "before " + replacement + " after",
                        "maximum-byte selected source uses guarded Unicode paste")
        self.wait_word_dispatches(1, "large selected operation dispatched")
        self.assertEqual(len(pastes), 1)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 7 + len(replacement))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "large selection restores clipboard")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before " + replacement + "f after",
                        "next physical key follows the large selection's target source")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

        oversized = source + "x"
        self.assertEqual(len(oversized.encode("utf-8")), 4097)
        self.entry.set_text(oversized)
        self.entry.select_region(0, len(oversized))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == oversized,
                        "one byte beyond the selection proof budget")
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=0") > rejected, "over-limit selection refuses")
        self.assertEqual(self.entry.get_text(), oversized)
        self.assertEqual(self.entry.get_selection_bounds(), (0, len(oversized)))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(len(pastes), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, 6)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "fresh valid selection after over-limit refusal")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "привет", "post-limit recovery")
        self.wait_word_dispatches(2, "post-limit recovery dispatched")

    def assert_selection_uses_reasserting_desktop_owner(self, source_group: int) -> None:
        self.prepare_entry_selection()
        self.set_desktop_layout(source_group)
        self.enable_desktop_reassertion()
        activations = self.desktop_activation_count()
        source, replacement = (("ghbdtn", "привет") if source_group == 0
                               else ("руддщ", "hello"))
        self.entry.set_text(source + " suffix")
        self.entry.select_region(0, len(source))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                        "exact subset under independently owned desktop source")
        clipboard_owner = self.selection_owner("CLIPBOARD")
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == replacement + " suffix",
                        "subset correction survives desktop source reassertion")
        self.wait_word_dispatches(1, "selection completed under desktop authority")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len(replacement))
        self.assertEqual(self.desktop_source_role(), 1 - source_group)
        self.assertEqual(self.keyboard_group(), 1 - source_group)
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual(self.desktop_owner().source_reassertions, 0,
                         "product must not write an independently owned raw group")
        self.harness.type_word("a")
        suffix = "ф" if source_group == 0 else "a"
        self.pump_until(lambda: self.entry.get_text() == replacement + suffix + " suffix",
                        "next physical key follows the published target source")
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)

    def test_selection_ru_to_en_uses_reasserting_desktop_owner(self) -> None:
        self.assert_selection_uses_reasserting_desktop_owner(1)

    def test_selection_en_to_ru_uses_reasserting_desktop_owner(self) -> None:
        self.assert_selection_uses_reasserting_desktop_owner(0)

    def test_native_desktop_source_reasserts_unpublished_raw_group(self) -> None:
        self.prepare_word_editor()
        self.set_desktop_layout(0)
        activations = self.desktop_activation_count()
        self.enable_desktop_reassertion()
        self.lock_keyboard_group(1)
        self.pump_until(lambda: self.desktop_owner().source_reassertions > 0,
                        "independent native source rejects an unpublished raw group")
        self.assertEqual(self.desktop_source_role(), 0)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_activation_count(), activations)

    def test_plain_paste_accelerator_keeps_ru_layout(self) -> None:
        self.prepare_entry_selection()
        self.set_desktop_layout(1)
        self.layout_shortcut.enabled = False
        self.layout_shortcut.reassert_source = True
        self.entry.set_text("source suffix")
        self.entry.select_region(0, 6)
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "replacement")
        self.send_chord((KEY_LEFTCTRL,), KEY_V)
        self.pump_until(lambda: self.entry.get_text() == "replacement suffix",
                        "physical Ctrl+V resolves GTK accelerator in RU")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.layout_shortcut.source_reassertions, 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertFalse(self.key_is_down(KEY_LEFTCTRL))

    def test_mixed_word_bridge_hop_never_writes_into_another_child(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.window.remove(self.entry)
        other = Gtk.Entry(text="destination sentinel")
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("mixed replay source Entry focus")
        self.entry.set_text("helloпривет")
        self.entry.set_position(-1)
        activations = self.desktop_activation_count()
        self.desktop_owner().before_activation = other.grab_focus
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.desktop_activation_count() == activations + 1,
                        "mixed replay awaits its intermediate desktop hop")
        self.pump_until(lambda: "Word edit dispatch status=3" in self.harness.diagnostic(),
                        "lost child authority stops already-started replay")
        self.assertEqual(other.get_text(), "destination sentinel")
        self.assertEqual(self.entry.get_text(), "HELLO")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertFalse(self.key_is_down(KEY_LEFTCTRL))
        self.assertIsNone(self.harness.process.poll())

    def test_word_boundary_changes_before_first_write(self) -> None:
        self.prepare_word_editor()
        self.set_desktop_layout(1)
        self.entry.set_text("left ghbdtn")
        self.entry.set_position(-1)
        arm = pathlib.Path("/run/punto-e2e-arm-after-replay-layout")
        reached = pathlib.Path("/run/punto-e2e-after-replay-layout")
        release = pathlib.Path("/run/punto-e2e-release-after-replay-layout")
        for marker in (arm, reached, release):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(release.touch, mode=0o600, exist_ok=True)
        arm.touch(mode=0o600)
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(reached.exists, "whole word prepared")
        self.assertEqual(self.entry.get_selection_bounds(), (5, 11))
        # Same child, offsets and selected bytes, but now only a suffix.
        self.entry.set_text("leftXghbdtn")
        self.entry.select_region(11, 5)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "selection after adjacent edit")
        release.touch(mode=0o600)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "revalidation after adjacent edit")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.entry.get_text(), "leftXghbdtn")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")

    def assert_selection_change_before_first_write_refuses_and_recovers(
            self, boundary: str, paste: bool = True, word: bool = False,
            same_range: bool = False) -> None:
        self.prepare_entry_selection()
        if boundary in ("after-replay-layout", "before-paste-publication"):
            self.set_desktop_layout(1)
        status = 1 if word else (0 if boundary in ("after-replay-layout", "before-paste-publication") else 1)
        stage = "word_source_before_replay" if word else (
            ("paste_source_before_publication" if paste else "selection_source_primary_identity")
            if status == 0 else ("paste_context_before_dispatch" if boundary == "after-paste-receipt"
                                 else "paste_submission"))
        markers = {
            name: pathlib.Path("/run", f"punto-e2e-{name}-{boundary}")
            for name in ("arm", "release")
        }
        markers["reached"] = pathlib.Path("/run", f"punto-e2e-{boundary}")
        markers["no_expiry"] = pathlib.Path("/run/punto-e2e-paste-chord-without-expiry")
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(markers["release"].touch,
                        mode=0o600, exist_ok=True)
        source = "ghbdtn🙂" if paste else ("AbC" if word else "руддщ")
        self.entry.set_text(f"before {source} after")
        if word:
            self.entry.set_position(7 + len(source))
        else:
            self.entry.select_region(7, 7 + len(source))
            self.pump_until(
                lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                "operation A selection",
            )
        refused = self.harness.diagnostic().count(f"Word edit dispatch status={status}")
        clipboard_owner = self.selection_owner("CLIPBOARD")
        pastes = []
        handler = self.entry.connect("paste-clipboard", lambda _editor: pastes.append(True))
        self.addCleanup(self.entry.disconnect, handler)
        paste_presses = sum(phase == "press" and name in {"v", "V"}
                            for phase, name, _ in self.key_events)
        daemon_pid = self.harness.process.pid
        if boundary == "before-paste-chord":
            markers["no_expiry"].touch(mode=0o600)
        markers["arm"].touch(mode=0o600)
        modifier = KEY_LEFTCTRL if word else KEY_LEFTSHIFT
        self.send_chord((modifier,))
        self.pump_until(
            markers["reached"].exists,
            "operation A reaches the real pre-mutation boundary",
        )
        self.assertFalse(markers["arm"].exists())
        self.assertEqual(self.entry.get_text(), f"before {source} after")
        if boundary == "after-replay-layout":
            self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner,
                             "pre-publication refusal must not replace the external owner")
        if same_range:
            self.entry.set_position(7)
            Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
                            "original PRIMARY generation released after paste arm")
            self.entry.select_region(7, 7 + len(source))
        else:
            self.entry.set_text("field B source")
            self.entry.select_region(0, 7)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == (source if same_range else "field B"),
                        "actual foreign PRIMARY range before dispatch resumes")
        markers["release"].touch(mode=0o600)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                f"Word edit dispatch status={status}") > refused,
            "operation A safely refuses before dispatch in changed context",
        )
        self.assertIn(f"rejection_stage={stage}", self.harness.diagnostic())
        if not paste and not word:
            self.assertIn(
                "selection admission stage=selection_source_primary_identity "
                "context_result=0 xkb_result=0 group=0 expected_group=0",
                self.harness.diagnostic(),
            )
        self.assertFalse(markers["no_expiry"].exists())
        self.assertFalse(pastes)
        self.assertEqual(sum(phase == "press" and name in {"v", "V"}
                             for phase, name, _ in self.key_events), paste_presses)
        self.assertEqual(self.entry.get_text(), f"before {source} after" if same_range else "field B source")
        self.assertEqual(self.entry.get_selection_bounds(), (7, 7 + len(source)) if same_range else (0, 7))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "unsent operation restores baseline")
        if boundary == "after-replay-layout":
            self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)

        recovery = "привет🙂" if paste else "привет"
        replacement = "ghbdtn🙂" if paste else "ghbdtn"
        self.entry.set_text(f"before {recovery} after")
        self.entry.select_region(7, 7 + len(recovery))
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == recovery,
            "fresh recovery selection",
        )
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: self.entry.get_text() == f"before {replacement} after",
            "fresh operation after stale rejection",
        )
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 7 + len(replacement))
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == f"before {replacement}f after", "recovery next key uses EN")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "fresh paste restores baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertFalse(self.key_is_down(KEY_LEFTALT))
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_selection_change_before_paste_publication_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers("before-paste-publication")

    def test_selection_context_change_before_paste_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers("after-paste-receipt")

    def test_selection_same_range_renewal_after_paste_arm_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers("after-paste-receipt", same_range=True)

    def test_selection_change_before_paste_chord_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers("before-paste-chord")

    def test_selection_change_before_direct_replay_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers("after-replay-layout", paste=False)

    def test_selection_change_before_word_replay_refuses_and_recovers(self) -> None:
        self.assert_selection_change_before_first_write_refuses_and_recovers(
            "after-replay-layout", paste=False, word=True)

    def test_selection_layout_stall_refuses_before_replay(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, 6)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
            "selected layout source before stalled desktop shortcut",
        )
        self.layout_shortcut.enabled = False
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0") > rejected,
            "selection layout final transition failure",
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 6))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.layout_shortcut.activations, 0)

    def test_selection_paste_same_layout_does_not_require_desktop_toggle(self) -> None:
        self.prepare_entry_selection()
        self.set_desktop_layout(1)
        self.entry.set_text("AbC")
        self.entry.select_region(0, 3)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "AbC",
                        "selected case source in Russian layout")
        self.layout_shortcut.enabled = False
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: self.entry.get_text() == "aBc",
                        "same-layout selection paste without desktop toggle")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.pump_for(0.35)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "same-layout selection restores clipboard after quiet grace",
        )
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def real_layout_bridge_selection_tolerates_slow_desktop_transitions(self) -> None:
        self.prepare_entry_selection()
        daemon_pid = self.harness.process.pid
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, 6)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
            "selected source before delayed layout preflight",
        )
        activations = self.desktop_activation_count()
        self.assertIsNotNone(self.real_layout_bridge)
        self.real_layout_bridge.before_activation = lambda: time.sleep(0.25)
        self.addCleanup(setattr, self.real_layout_bridge, "before_activation", None)
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "selection corrected after slow desktop transitions")
        self.pump_until(lambda: self.desktop_activation_count() == activations + 1,
                        "slow selection final desktop activation")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "slow selection final layout dispatch")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 6)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета",
                        "next key uses RU after slow desktop transition")
        self.assertEqual(self.entry.get_position(), 7)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_selection_layout_legacy_grab_disturbance_refuses(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, 6)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
            "selected source before desktop selection disturbance",
        )
        self.layout_shortcut.selection_disturbance = True
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.layout_shortcut.selection_disturbances == 1,
                        "desktop transition disturbs original selection before replay")
        self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
                        "changed selection refuses before the first replacement")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.layout_shortcut.selection_disturbances, 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.layout_shortcut.selection_disturbance = False
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def real_layout_bridge_selection_disturbance_refuses_and_recovers(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn suffix")
        self.entry.select_region(0, 6)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "original range before native bridge callback")
        activations = self.desktop_activation_count()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)

        def disturb_range():
            self.entry.select_region(1, 6)

        self.real_layout_bridge.before_activation = disturb_range
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
                        "native bridge range change refuses before replacement")
        self.assertEqual(self.entry.get_text(), "ghbdtn suffix")
        self.assertEqual(self.entry.get_selection_bounds(), (1, 6))
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "hbdtn")
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.real_layout_bridge.before_activation = None
        self.entry.set_text("руддщ suffix")
        self.entry.select_region(0, 5)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "руддщ",
                        "fresh subset after bridge disturbance refusal")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "hello suffix",
                        "fresh selection recovers on the same daemon")
        self.wait_word_dispatches(1, "fresh selection dispatch after refusal")
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.desktop_source_role(), 0)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))


    def test_selection_layout_never_retargets_adjacent_duplicate(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("aa suffix")
        self.entry.select_region(0, 1)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "a",
            "left duplicate selected",
        )
        self.layout_shortcut.selection_disturbance = True
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
            "selection correction kept the original duplicate range",
        )
        self.assertEqual(self.entry.get_position(), 1)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_text(), "aa suffix")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_selection_layout_activation_limit_refuses_before_replay(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn")
        self.entry.select_region(0, 6)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
            "selected source before post-paste layout failure",
        )
        self.layout_shortcut.activation_limit = 0
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
            "honest selection post-replay partial failure",
        )
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "replay applied before final layout failure")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_selection_case_hotkey_changes_real_editor_text(self) -> None:
        self.assert_selection_correction("sEleCt", "SeLEcT", (KEY_LEFTALT,))
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before SeLEcTf after",
                        "case correction leaves caret after replacement")

    def test_selection_case_replay_stops_after_external_select_all(self) -> None:
        self.check_selection_case_replay_interruption(click=False)

    def test_selection_case_replay_stops_after_same_position_click(self) -> None:
        self.check_selection_case_replay_interruption(click=True)

    def check_selection_case_replay_interruption(self, *, click: bool) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("before AB after")
        self.entry.select_region(7, 9)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "AB",
                        "initial selection for direct case replay")
        if click:
            x, y = self.entry.translate_coordinates(
                self.window, 15, self.entry.get_allocated_height() // 2)
            self.xdo("mousemove", "--window", str(self.window.get_window().get_xid()),
                     str(x), str(y))
            pointer = self.pointer_position()
        arm = pathlib.Path("/run/punto-e2e-arm-replay-ack")
        held = pathlib.Path("/run/punto-e2e-replay-ack-held")
        release = pathlib.Path("/run/punto-e2e-release-replay-ack")
        for marker in (arm, held, release):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        arm.touch(mode=0o600)
        partial = "before a after"
        try:
            self.send_chord((KEY_LEFTALT,))
            self.pump_until(held.exists, "replay acknowledgment held after first stroke")
            self.pump_until(lambda: self.entry.get_text() == partial,
                            "first replay letter visible with surrounding text")
            if click:
                self.assertEqual(self.entry.get_position(), 8)
                self.xdo("mousedown", "1", "mouseup", "1")
                self.assertEqual(self.pointer_position(), pointer)
            else:
                self.xdo("key", "--delay", "0", "ctrl+a")
                self.pump_until(lambda: self.entry.get_selection_bounds() == (0, len(partial)),
                                "external Ctrl+A selects the whole entry before the second stroke")
                self.assertFalse(self.key_is_down(KEY_LEFTCTRL))
        finally:
            release.touch(mode=0o600, exist_ok=True)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "interrupted case replay settled")
        if click:
            self.pump_until(lambda: self.entry.get_position() < 6,
                            "same-position click moves the caret before the replayed range")
        self.assertEqual(self.entry.get_text(), partial)
        self.assertFalse(any(phase == "press" and key in {"b", "B"}
                             for phase, key, _ in self.key_events))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")

    def test_queued_word_layout_keeps_its_editor(self) -> None:
        self.check_queued_word_replay_origin((), "привет", change_focus=True)

    def test_queued_word_case_keeps_its_editor(self) -> None:
        self.check_queued_word_replay_origin((KEY_LEFTCTRL,), "GHBDTN", change_focus=True)

    def test_queued_word_case_can_complete_in_the_same_editor(self) -> None:
        self.check_queued_word_replay_origin((KEY_LEFTCTRL,), "before AB after",
                                             change_focus=False)

    def check_queued_word_replay_origin(self, modifiers: tuple[int, ...],
                                        expected: str, *, change_focus: bool) -> None:
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="ghbdtn")
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(other, False, False, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "original entry focused")
        self.prepare_entry_selection()
        self.entry.set_text("before AB after")
        self.entry.select_region(7, 9)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "AB",
                        "source selected for direct replay")
        arm = pathlib.Path("/run/punto-e2e-arm-replay-ack")
        held = pathlib.Path("/run/punto-e2e-replay-ack-held")
        release = pathlib.Path("/run/punto-e2e-release-replay-ack")
        for marker in (arm, held, release):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        arm.touch(mode=0o600)
        try:
            self.send_chord((KEY_LEFTALT,))
            self.pump_until(held.exists, "first replay stroke held")
            self.pump_until(lambda: self.entry.get_text() == "before a after",
                            "first replay letter visible")
            self.send_chord(modifiers)
            if change_focus:
                other.grab_focus()
                other.set_position(-1)
                self.pump_until(other.has_focus, "other entry focused before acknowledgment")
            self.assertTrue(held.exists())
        finally:
            release.touch(mode=0o600, exist_ok=True)

        if change_focus:
            self.pump_until(
                lambda: "Word edit dispatch status=0 rejection_stage=editor_context"
                in self.harness.diagnostic(),
                "queued word hotkey refused in a different entry",
            )
            self.assertEqual(self.entry.get_text(), "before a after")
            self.assertEqual(other.get_text(), "ghbdtn")
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
            self.send_chord(modifiers)
            self.wait_word_dispatches(1, "fresh hotkey edits the focused entry",
                                      ready=lambda: other.get_text() == expected)
        else:
            self.wait_word_dispatches(2, "queued hotkey stays in the same entry",
                                      ready=lambda: self.entry.get_text() == expected)
            self.assertEqual(other.get_text(), "ghbdtn")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertFalse(self.key_is_down(KEY_LEFTCTRL))

    def test_selection_case_paste_expiry_preserves_published_source(self) -> None:
        self.prepare_plain_case_paste_from_russian()
        marker = pathlib.Path("/run/punto-e2e-expire-before-paste-publication")
        marker.unlink(missing_ok=True)
        marker.touch(mode=0o600)
        self.addCleanup(marker.unlink, missing_ok=True)
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0"
            ) > rejected,
            "paste publication deadline rejection",
        )
        self.assertFalse(marker.exists())
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD), "plain clipboard"
        )
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1, self.harness.diagnostic())
        self.entry.set_position(len(self.entry.get_text()))
        self.harness.type_word("a")
        self.pump_until(
            lambda: self.entry.get_text() == PASTE_CASE_ORIGINAL + "ф",
            "next physical key uses unchanged Russian source",
        )

    def prepare_plain_case_paste_from_russian(self) -> None:
        self.prepare_selected_case_paste()
        self.set_desktop_layout(1)
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "plain clipboard")

    def prepare_selected_case_paste(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text(PASTE_CASE_ORIGINAL)
        self.entry.select_region(*PASTE_CASE_BOUNDS)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == PASTE_CASE_SOURCE,
            "actual unrepresentable selection requires plaintext paste",
        )

    def paste_publication_hold_markers(self) -> dict[str, pathlib.Path]:
        markers = {
            name: pathlib.Path("/run", "punto-e2e-" + name)
            for name in (
                "arm-before-paste-publication",
                "before-paste-publication",
                "release-before-paste-publication",
            )
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(
            markers["release-before-paste-publication"].touch,
            mode=0o600,
            exist_ok=True,
        )
        markers["arm-before-paste-publication"].touch(mode=0o600)
        return markers

    def assert_plain_case_rejected_with_source_preserved(self) -> None:
        self.pump_until(
            lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
            "plain case paste rejected",
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1, self.harness.diagnostic())

    def test_selection_case_clipboard_takeover_preserves_published_source(self) -> None:
        self.prepare_plain_case_paste_from_russian()
        markers = self.paste_publication_hold_markers()
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            markers["before-paste-publication"].exists,
            "paste publication reached before clipboard takeover",
        )
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "new user copy")
        markers["release-before-paste-publication"].touch(mode=0o600)
        self.assert_plain_case_rejected_with_source_preserved()
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD), "new user copy"
        )

    def test_selection_case_cancellation_preserves_published_source(self) -> None:
        self.prepare_plain_case_paste_from_russian()
        markers = self.paste_publication_hold_markers()
        admitted = pathlib.Path("/run/punto-e2e-macro-ipc-admitted")
        admitted.unlink(missing_ok=True)
        self.addCleanup(admitted.unlink, missing_ok=True)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            markers["before-paste-publication"].exists,
            "paste publication reached before cancellation",
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(EVENT_TIMEOUT)
            client.connect("/run/punto.sock")
            client.sendall(b"SET_STATUS 0\n")
            self.pump_until(
                admitted.exists,
                "status cancellation admitted while paste remains held",
            )
            markers["release-before-paste-publication"].touch(mode=0o600)
            self.assertEqual(client.recv(512), b"OK DISABLED\n")
        self.assert_plain_case_rejected_with_source_preserved()
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD), "plain clipboard"
        )








    def test_selection_transliteration_has_modifier_priority(self) -> None:
        self.assert_selection_correction("привет", "privet", (KEY_LEFTCTRL, KEY_LEFTALT))
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before privetf after",
                        "transliteration leaves caret after replacement")

    def test_context_change_after_paste_arm_cancels_before_dispatch(self) -> None:
        self.prepare_selected_case_paste()
        marker_names = (
            "punto-e2e-arm-after-paste-receipt",
            "punto-e2e-after-paste-receipt",
            "punto-e2e-release-after-paste-receipt",
        )
        markers = {name: pathlib.Path("/run", name) for name in marker_names}
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(markers["punto-e2e-release-after-paste-receipt"].touch,
                        exist_ok=True)
        original_pointer = self.pointer_position()
        paste_presses = sum(
            phase == "press" and name in {"v", "V"}
            for phase, name, _ in self.key_events
        )
        markers["punto-e2e-arm-after-paste-receipt"].touch(mode=0o600)
        statuses = self.harness.diagnostic().count("Word edit dispatch status=1")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(markers["punto-e2e-after-paste-receipt"].exists,
                        "paste receipt armed before dispatch")
        self.xdo("mousemove", str(original_pointer[0] + 40),
                 str(original_pointer[1]))
        markers["punto-e2e-release-after-paste-receipt"].touch(mode=0o600)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=1") > statuses,
            "post-arm context rejection",
        )
        self.assertEqual(
            sum(
                phase == "press" and name in {"v", "V"}
                for phase, name, _ in self.key_events
            ),
            paste_presses,
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.entry.get_selection_bounds(), PASTE_CASE_BOUNDS)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "unsent context rejection restores original clipboard", timeout=2,
        )
        self.assertEqual(
            sum(
                phase == "press" and name in {"v", "V"}
                for phase, name, _ in self.key_events
            ),
            paste_presses,
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.entry.get_selection_bounds(), PASTE_CASE_BOUNDS)

        self.xdo("mousemove", str(original_pointer[0]), str(original_pointer[1]))
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: self.entry.get_text() == PASTE_CASE_RESULT,
                        "selection correction after post-arm rejection")
        self.pump_until(
            lambda: sum(
                phase == "press" and name in {"v", "V"}
                for phase, name, _ in self.key_events
            ) > paste_presses,
            "GTK observes recovery paste chord",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def delay_selection_paste(
        self, arm_hold: float = 0.0, after_intercept=None
    ) -> float:
        self.prepare_selected_case_paste()
        markers = None
        if arm_hold > 0.0:
            marker_names = (
                "punto-e2e-arm-after-paste-receipt",
                "punto-e2e-after-paste-receipt",
                "punto-e2e-release-after-paste-receipt",
            )
            markers = {name: pathlib.Path("/run", name) for name in marker_names}
            for marker in markers.values():
                marker.unlink(missing_ok=True)
                self.addCleanup(marker.unlink, missing_ok=True)
            self.addCleanup(markers["punto-e2e-release-after-paste-receipt"].touch,
                            exist_ok=True)
        intercepted: list[float] = []

        def delay_paste(editor):
            intercepted.append(time.monotonic())
            editor.stop_emission_by_name("paste-clipboard")

        handler = self.entry.connect("paste-clipboard", delay_paste)
        if markers is not None:
            markers["punto-e2e-arm-after-paste-receipt"].touch(mode=0o600)
        dispatch_start = len(self.harness.stderr)
        self.send_chord((KEY_LEFTALT,))
        if markers is not None:
            self.pump_until(markers["punto-e2e-after-paste-receipt"].exists,
                            "paste receipt armed before delayed activation")
            self.pump_for(arm_hold)
            markers["punto-e2e-release-after-paste-receipt"].touch(mode=0o600)
        self.pump_until(lambda: len(intercepted) == 1, "application receives paste chord")
        if after_intercept is not None:
            after_intercept()
        self.pump_until(
            lambda: self.harness.stderr.find(
                b"[punto] Word edit dispatch status=3 rejection_stage=", dispatch_start
            ) >= 0,
            "bounded paste transfer wait expires",
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.entry.get_selection_bounds(), PASTE_CASE_BOUNDS)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(ipc_request(b"GET_STATUS\n", timeout=0.2), b"OK ENABLED\n")
        self.entry.disconnect(handler)
        return intercepted[0]

    def test_late_paste_receipt_restores_clipboard_without_false_undo(self) -> None:
        self.delay_selection_paste()
        # Only the application's late request may acknowledge payload delivery.
        self.entry.emit("paste-clipboard")
        self.pump_until(lambda: self.entry.get_text() == PASTE_CASE_RESULT, "late real GTK paste receives retained payload")
        self.pump_for(0.35)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "late transfer restores original clipboard",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.output_count(KEY_Z, 0) == 1, "partial operation has no Punto undo")
        self.assertEqual(self.output_count(KEY_Z, 1), 1)

    def test_same_client_probe_does_not_consume_delayed_paste_payload(self) -> None:
        self.delay_selection_paste()
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            PASTE_CASE_REPLACEMENT,
            "same-client clipboard probe receives the prepared payload",
        )
        self.pump_for(0.1)
        self.entry.emit("paste-clipboard")
        self.pump_until(
            lambda: self.entry.get_text() == PASTE_CASE_RESULT,
            "delayed paste still receives payload after an early same-client probe",
        )
        self.pump_for(0.35)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "quiet delivery window restores the original clipboard",
        )

    def test_original_delayed_paste_cannot_mutate_new_selection_context(self) -> None:
        self.prepare_selected_case_paste()
        daemon_pid = self.harness.process.pid
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "operation A clipboard")
        markers = {
            name: pathlib.Path("/run", name)
            for name in (
                "punto-e2e-arm-delay-clipboard-payload",
                "punto-e2e-clipboard-payload-blocked",
                "punto-e2e-release-clipboard-payload",
            )
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(
            markers["punto-e2e-release-clipboard-payload"].touch,
            exist_ok=True,
        )
        markers["punto-e2e-arm-delay-clipboard-payload"].touch(mode=0o600)

        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            markers["punto-e2e-clipboard-payload-blocked"].exists,
            "original operation A clipboard request blocked before transfer",
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.entry.get_selection_bounds(), PASTE_CASE_BOUNDS)
        # Expire the real request budget before replacing its source context.
        self.pump_for(0.04)

        self.entry.set_text("field B source")
        self.entry.select_region(0, 7)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "field B",
            "new selection context B",
        )
        markers["punto-e2e-release-clipboard-payload"].touch(mode=0o600)
        self.pump_for(0.3)
        self.assertEqual(self.entry.get_text(), "field B source")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 7))
        self.pump_for(2.1)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "operation A clipboard",
            "operation A clipboard restored after rejected late request",
        )
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "operation A clipboard",
        )
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.output_count(KEY_Z, 0) == 1,
                        "uncertain paste has no Punto undo")
        self.assertEqual(self.output_count(KEY_Z, 1), 1)
        self.entry.select_region(0, 7)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "field B",
                        "fresh selection after late-request refusal")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: self.entry.get_text() == "FIELD b source",
                        "fresh selection succeeds without restarting Punto")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "fresh selection dispatch")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "FIELD bf source",
                        "next physical key follows the recovered range")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "operation A clipboard")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_same_client_probe_cannot_authorize_original_paste_in_new_context(
        self,
    ) -> None:
        self.prepare_selected_case_paste()
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "operation A clipboard")
        observed: list[str | None] = []

        def change_context_before_original_paste(editor):
            observed.append(self.selection_text(Gdk.SELECTION_CLIPBOARD))
            editor.set_text("field B source")
            editor.select_region(0, 7)

        handler = self.entry.connect(
            "paste-clipboard", change_context_before_original_paste
        )
        self.addCleanup(self.entry.disconnect, handler)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: bool(observed), "same-client pre-paste probe")
        self.pump_for(0.3)
        self.assertEqual(observed, [PASTE_CASE_REPLACEMENT])
        self.assertEqual(self.entry.get_text(), "field B source")
        self.assertEqual(self.entry.get_selection_bounds(), (0, 7))
        self.pump_for(2.1)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "operation A clipboard",
            "clipboard restored after original paste rejects context B",
        )

    def test_same_client_probes_cannot_retain_clipboard_forever(self) -> None:
        self.delay_selection_paste()
        deadline = time.monotonic() + 1.5
        observed = None
        while time.monotonic() < deadline:
            observed = self.selection_text(Gdk.SELECTION_CLIPBOARD)
            if observed == "startup clipboard baseline":
                break
            self.assertEqual(observed, PASTE_CASE_REPLACEMENT)
            self.pump_for(0.08)
        self.assertEqual(observed, "startup clipboard baseline")

    def test_late_same_client_probes_restore_clipboard_before_retirement(self) -> None:
        intercepted_at = self.delay_selection_paste(arm_hold=0.13)
        remaining = intercepted_at + 1.90 - time.monotonic()
        if remaining > 0.0:
            self.pump_for(remaining)
        reads = 0
        observed = None
        first_read = time.monotonic()
        restored_elapsed = 0.0
        deadline = first_read + 1.4
        while time.monotonic() < deadline:
            observed = self.selection_text(Gdk.SELECTION_CLIPBOARD)
            if observed == "startup clipboard baseline":
                restored_elapsed = time.monotonic() - first_read
                break
            self.assertEqual(observed, PASTE_CASE_REPLACEMENT)
            reads += 1
            self.pump_for(0.08)
        self.assertGreaterEqual(
            reads, 1, "late same-client probe must be admitted before expiry"
        )
        self.assertEqual(observed, "startup clipboard baseline")
        self.assertGreaterEqual(
            restored_elapsed,
            0.975,
            "active same-client probes must retain clipboard for at least 0.975s",
        )
        self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_same_client_probes_extend_quiet_grace(self) -> None:
        self.delay_selection_paste()
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), PASTE_CASE_REPLACEMENT)
            self.pump_for(0.08)
        self.pump_for(0.35)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "clipboard restores after the same-client quiet period",
        )

    def test_foreign_probes_do_not_extend_same_client_quiet_grace(self) -> None:
        self.delay_selection_paste()
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), PASTE_CASE_REPLACEMENT)
        deadline = time.monotonic() + 0.65
        observed = None
        while time.monotonic() < deadline:
            observed = self.external_selection_text()
            if observed == "startup clipboard baseline":
                break
            self.assertEqual(observed, PASTE_CASE_REPLACEMENT)
            self.pump_for(0.08)
        self.assertEqual(observed, "startup clipboard baseline")

    def test_missing_receipt_expires_and_reenables_selection_correction(self) -> None:
        self.delay_selection_paste()
        self.pump_for(1.0)
        self.assertEqual(
            self.external_selection_text(),
            PASTE_CASE_REPLACEMENT,
            "unused paste payload remains available before its deadline",
        )
        self.pump_for(1.3)
        self.assertEqual(
            self.external_selection_text(),
            "startup clipboard baseline",
            "unused paste payload expires and restores the clipboard",
        )
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            lambda: self.entry.get_text() == PASTE_CASE_RESULT,
            "selection correction is admitted after unused paste expiry",
        )

    def test_paused_driver_during_pending_paste_restores_clipboard_and_recovers(
        self,
    ) -> None:
        self.check_paused_clipboard_restore(drop_timestamp=False)

    def test_paused_restore_lost_timestamp_allows_next_selection(self) -> None:
        self.check_paused_clipboard_restore(drop_timestamp=True)

    def test_paused_restore_lost_timestamp_preserves_new_copy(self) -> None:
        self.check_paused_clipboard_restore(drop_timestamp=True, new_copy=True)

    def test_expired_same_client_paste_cannot_read_pending_rollback(self) -> None:
        self.check_paused_clipboard_restore(
            drop_timestamp=True, probe_expired_payload=True
        )

    def check_paused_clipboard_restore(
        self, *, drop_timestamp: bool, new_copy: bool = False,
        probe_expired_payload: bool = False,
    ) -> None:
        drop = pathlib.Path("/run/punto-e2e-drop-rollback-timestamp")
        dropped = pathlib.Path("/run/punto-e2e-rollback-timestamp-dropped")
        for marker in (drop, dropped):
            self.addCleanup(marker.unlink, missing_ok=True)

        def hold_driver() -> None:
            pid = self.harness.process.pid
            os.kill(pid, signal.SIGSTOP)
            try:
                self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())
                self.pump_for(3.25)
                self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())
                if drop_timestamp:
                    drop.touch(mode=0o600, exist_ok=False)
            finally:
                os.kill(pid, signal.SIGCONT)
            if probe_expired_payload:
                self.pump_until(dropped.exists, "expired paste loses its first restore timestamp")
                dropped.unlink()
                drop.touch(mode=0o600)
                self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), PASTE_CASE_SOURCE)
                try:
                    for _ in range(10):
                        drop.touch(mode=0o600, exist_ok=True)
                        self.assertIsNone(
                            self.selection_text(Gdk.SELECTION_CLIPBOARD),
                            "same GTK client must not receive the expired replacement",
                        )
                    self.pump_until(dropped.exists, "background restore also lost its timestamp")
                finally:
                    drop.unlink(missing_ok=True)
                self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), PASTE_CASE_SOURCE)

        self.delay_selection_paste(after_intercept=hold_driver)
        expected = "startup clipboard baseline"
        if drop_timestamp and not probe_expired_payload:
            self.pump_until(dropped.exists, "restore missed the server timestamp")
            if new_copy:
                expected = "new user copy"
                self.set_selection(Gdk.SELECTION_CLIPBOARD, expected)
            self.entry.select_region(0, 0)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) != PASTE_CASE_SOURCE,
                            "old selection released")
            self.entry.select_region(*PASTE_CASE_BOUNDS)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == PASTE_CASE_SOURCE,
                            "new selection owns PRIMARY")
            self.assertEqual(self.entry.get_text(), PASTE_CASE_ORIGINAL)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == expected,
            "correct clipboard after paused driver resumes past retirement",
        )
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(
            lambda: self.entry.get_text() == PASTE_CASE_RESULT,
            "next selection edit succeeds after clipboard restoration",
        )
        self.pump_until(
            lambda: self.stats_fields()[1]["word_dispatches"] == "1",
            "next selection edit dispatch counted",
        )
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == expected,
            "correct clipboard preserved after recovered edit",
        )
        self.assertIsNone(self.harness.process.poll())

    def test_foreign_copy_after_paste_timeout_is_preserved_and_recovers(self) -> None:
        self.delay_selection_paste()
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "new user copy")
        self.wait_event_loop_idle("foreign clipboard ownership observed")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "new user copy")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: self.entry.get_text() == PASTE_CASE_RESULT, "new correction after clipboard owner recovery")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "new user copy",
                        "new copy preserved after later successful correction")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_missing_paste_receipt_refuses_manual_then_recovers_after_expiry(self) -> None:
        self.delay_selection_paste()
        self.pump_for(0.7)

        self.entry.set_text("")
        self.entry.set_position(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
            "old primary selection released",
        )
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "fresh source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: "rejection_stage=busy" in self.harness.diagnostic(),
            "unknown manual range safely refuses while old paste remains pending",
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)

        z_presses = self.output_count(KEY_Z)
        z_releases = self.output_count(KEY_Z, 0)
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(
            lambda: self.output_count(KEY_Z) == z_presses + 1
            and self.output_count(KEY_Z, 0) == z_releases + 1,
            "physical undo passes through while an old paste is pending",
        )
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "unused receipt expiry restores baseline and releases admission",
        )
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh manual operation succeeds after pending expiry")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета",
                        "next character uses corrected RU source after recovery")

    def test_full_stdout_stops_buffered_macro_drain_after_first_failure(self) -> None:
        self.prepare_selected_case_paste()
        intercepted = []

        def delay_paste(editor):
            editor.stop_emission_by_name("paste-clipboard")
            intercepted.append(True)

        self.entry.connect("paste-clipboard", delay_paste)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: len(intercepted) == 1, "macro is awaiting application transfer")
        self.harness.relay.stop()
        self.assertFalse(self.harness.relay.reader.is_alive())
        self.assertFalse(self.harness.relay.injector.is_alive())
        output = self.harness.process.stdout
        assert output is not None and not output.closed
        writer = os.open(f"/proc/{self.harness.process.pid}/fd/1", os.O_WRONLY | os.O_NONBLOCK)
        try:
            self.assertEqual(os.fstat(writer).st_ino, os.fstat(output.fileno()).st_ino)
            for size in (4096, 1):
                while True:
                    try:
                        os.write(writer, bytes(size))
                    except BlockingIOError:
                        break
        finally:
            os.close(writer)
        probe = os.open(f"/proc/{self.harness.process.pid}/fd/0", os.O_RDONLY | os.O_NONBLOCK)
        started = time.monotonic()
        try:
            self.harness.send_events([(EV_SYN, SYN_REPORT, 0)] * 3)

            def all_frames_buffered():
                available = array.array("i", [0])
                fcntl.ioctl(probe, termios.FIONREAD, available, True)
                return available[0] == 0

            self.pump_until(all_frames_buffered, "macro consumed all queued input frames", timeout=0.15)
            self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())
            self.pump_until(lambda: self.harness.process.poll() is not None,
                            "one stdout timeout terminates buffered drain", timeout=3.0)
            self.assertEqual(self.harness.process.returncode, 3)
            self.assertGreater(time.monotonic() - started, 1.8)
        finally:
            os.close(probe)
            output.close()

    def assert_eof_during_macro(self, payload: bytes, exit_code: int) -> None:
        self.prepare_selected_case_paste()
        intercepted = []

        def delay_paste(editor):
            editor.stop_emission_by_name("paste-clipboard")
            intercepted.append(True)

        self.entry.connect("paste-clipboard", delay_paste)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: len(intercepted) == 1, "macro awaiting application paste")
        stream = self.harness.process.stdin
        assert stream is not None
        os.write(stream.fileno(), payload)
        stream.close()
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "EOF during macro reaches terminal process state")
        self.assertEqual(self.harness.process.returncode, exit_code)

    def test_partial_input_event_during_macro_is_runtime_failure(self) -> None:
        self.assert_eof_during_macro(b"\0", 3)

    def test_missing_syn_during_macro_is_runtime_failure(self) -> None:
        self.assert_eof_during_macro(bytes(InputEvent(type=EV_KEY, code=LETTER_CODES["f"], value=1)), 3)

    def test_complete_frame_eof_during_macro_is_orderly(self) -> None:
        self.assert_eof_during_macro(bytes(InputEvent(type=EV_SYN, code=SYN_REPORT, value=0)), 0)

    def test_repeated_manual_word_correction_is_reversible(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "physical source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO", "first case correction")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "second case correction")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")

    def assert_layout_follows_actual_source(self, source: str, desktop_group: int,
                                          expected: str, target_group: int,
                                          *, selected: bool = False) -> None:
        self.prepare_entry_selection()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.entry.set_text(source)
        self.entry.set_position(-1)
        self.set_desktop_layout(desktop_group)
        self.assertEqual(self.keyboard_group(), desktop_group)
        self.assertEqual(self.desktop_source_role(), desktop_group)
        if selected:
            self.entry.select_region(0, -1)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                            "actual user selection without daemon typing history")
            self.send_chord((KEY_LEFTSHIFT,))
        else:
            self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == expected,
                        "actual source determines word and selection direction")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "actual-source operation dispatched")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len(expected))
        self.assertEqual(self.keyboard_group(), target_group)
        self.assertEqual(self.desktop_source_role(), target_group)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() ==
                        expected + ("а" if target_group else "f"),
                        "next physical key uses the transformed source layout")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_extensionless_current_ru_word_with_en_desktop(self) -> None:
        self.assert_layout_follows_actual_source("привет", 0, "ghbdtn", 0)

    def test_extensionless_current_en_word_with_ru_desktop(self) -> None:
        self.assert_layout_follows_actual_source("ghbdtn", 1, "привет", 1)

    def assert_whitespace_current_word(self, source: str, expected: str, *,
                                       typed: bool = False,
                                       typed_suffix: str | None = None,
                                       case: bool = False,
                                       caret: int | None = None) -> None:
        from unittest.mock import patch

        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.set_desktop_layout(0)
        self.harness.send_key(KEY_RIGHT)
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        dispatches = int(self.stats_fields()[1]["word_dispatches"])
        prefix = "" if typed else (source[:-len(typed_suffix)] if typed_suffix else source)
        self.entry.set_text(prefix)
        self.entry.set_position(-1)
        with patch.dict(LETTER_CODES, {" ": KEY_SPACE, "-": 12, ".": KEY_DOT,
                                      ";": 39, "[": 26, "]": 27}):
            if typed or typed_suffix:
                self.harness.type_word(source if typed else typed_suffix)
        self.pump_until(lambda: self.entry.get_text() == source, "complete native token source")
        position = len(source) if caret is None else caret
        self.entry.set_position(position)
        self.send_chord((KEY_LEFTCTRL,) if case else ())
        self.pump_until(lambda: self.entry.get_text() == expected,
                        "whitespace boundary includes the complete punctuation-bearing token")
        self.wait_word_dispatches(dispatches + 1, "complete whitespace token dispatched once")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), position)
        self.assertEqual(self.keyboard_group(), 0 if case else 1)
        self.harness.type_word("f")
        following = expected[:position] + ("f" if case else "а") + expected[position:]
        self.pump_until(lambda: self.entry.get_text() == following,
                        "next glyph preserves untouched token prefix and suffix")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_current_word_whitespace_boundary_includes_internal_punctuation(self) -> None:
        for source, expected, typed in (
            ("before ghbdtn-ghbdtn", "before привет-привет", False),
            ("ghbdtn--ghbdtn", "привет--привет", True),
            ("before ghbdtn.ghbdtn", "before приветюпривет", True),
            ("before ghbdtn;ghbdtn", "before приветжпривет", True),
            ("before [ghbdtn]", "before хприветъ", True),
            ("before\u00a0ghbdtn-ghbdtn  ", "before\u00a0привет-привет  ", False),
        ):
            with self.subTest(source=source, typed=typed):
                self.assert_whitespace_current_word(source, expected, typed=typed)

    def test_current_word_whitespace_boundary_includes_untracked_prefix(self) -> None:
        self.assert_whitespace_current_word(
            "before ghbdtn-ghbdtn", "before привет-привет", typed_suffix="ghbdtn")

    def test_current_word_whitespace_boundary_case_and_caret(self) -> None:
        for source, expected, caret in (
            ("before hELLo-hELLo", "before HellO-HellO", None),
            ("before hELLo-hELLo", "before HellO-HelLo", 16),
            ("before\u00a0hELLo-hELLo  ", "before\u00a0HellO-HellO  ", None),
        ):
            with self.subTest(source=source, caret=caret):
                self.assert_whitespace_current_word(source, expected, case=True, caret=caret)

    def test_current_word_boundary_slow_native_reads_recheck_before_extension(self) -> None:
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        if not hasattr(type(self), "_slow_token_range_entry_type"):
            class SlowTokenRange(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoE2ESlowTokenRangeAccessible"

                def do_get_text(self, start, end):
                    widget = self.get_widget()
                    if widget is None:
                        return ""
                    text = widget.get_text()
                    result = text[start:] if end < 0 else text[start:end]
                    if result and widget.native_read_delay:
                        widget.native_delay_calls += 1
                        if text == widget.native_read_source:
                            snapshot = (start, end)
                            widget.native_reads[snapshot] = widget.native_reads.get(snapshot, 0) + 1
                        time.sleep(widget.native_read_delay)
                    return result

            class SlowTokenEntry(Gtk.Entry):
                __gtype_name__ = "PuntoE2ESlowTokenRangeEntry"

            SlowTokenEntry.set_accessible_type(SlowTokenRange)
            type(self)._slow_token_range_entry_type = SlowTokenEntry
        warmed = self.harness.diagnostic().count("[punto-e2e] editor_warmed")
        self.window.remove(self.entry)
        self.entry = type(self)._slow_token_range_entry_type()
        self.entry.native_read_delay = 0
        self.entry.native_delay_calls = 0
        self.entry.native_reads = {}
        self.entry.native_read_source = "before ghbdtn-ghbdtn"
        self.entry.connect("key-press-event", self._record_key, "press")
        self.entry.connect("key-release-event", self._record_key, "release")
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "slow native token editor focus")
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.pump_until(lambda: self.harness.diagnostic().count(
            "[punto-e2e] editor_warmed") > warmed, "replacement accessible child warmed")
        source = self.entry.native_read_source
        self.entry.set_text(source)
        self.entry.set_position(-1)
        self.entry.native_read_delay = .015
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.harness.send_key(KEY_PAUSE)
        expected = "before привет-привет"
        self.pump_until(lambda: self.entry.get_text() == expected,
                        "slow native reads still permit complete compound replacement")
        self.wait_word_dispatches(1, "slow native token dispatched completely")
        self.assertGreaterEqual(self.entry.native_delay_calls, 6, "real provider reads exercised the delay")
        self.assertEqual(self.entry.native_reads.get((source.index("-"), len(source))), 2,
                         "one word boundary proof and one fresh range proof before Shift+Left")
        self.assertNotIn("Word edit dispatch status=3", self.harness.diagnostic())
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len(expected))
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == expected + "а", "next glyph after slow native boundary")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual((self.harness.process.pid, process_start_time(daemon_pid)), (daemon_pid, daemon_start))
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_current_word_whitespace_boundary_oversize_refuses_and_recovers(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        daemon_pid = self.harness.process.pid
        source = "before " + "a-" * 64 + "a"
        self.entry.set_text(source)
        self.entry.set_position(-1)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "overlong compound token refused")
        self.assertEqual(self.entry.get_text(), source)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.entry.set_text("")
        self.harness.send_key(KEY_RIGHT)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh short token corrects after overlong-token refusal")
        self.wait_word_dispatches(1, "fresh token recovers without daemon restart")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привета", "next glyph after recovery")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_extensionless_selected_ru_word_with_en_desktop(self) -> None:
        self.assert_layout_follows_actual_source("привет", 0, "ghbdtn", 0, selected=True)

    def test_extensionless_selected_en_word_with_ru_desktop(self) -> None:
        self.assert_layout_follows_actual_source("ghbdtn", 1, "привет", 1, selected=True)

    def test_first_word_after_focus_switch_between_fields_is_independent(self) -> None:
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        helper_pid = (self.session_bridge_process.pid
                      if self.session_bridge_process is not None else None)
        helper_start = process_start_time(helper_pid) if helper_pid is not None else None
        parent_xid = self.window.get_window().get_xid()
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        other = Gtk.Entry()
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(other, False, False, 0)
        self.window.add(box)
        self.window.set_default_size(400, 100)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "first field focused")
        self.prepare_word_editor()
        warm_marker = b"[punto-e2e] editor_warmed\n"
        self.pump_until(lambda: warm_marker in bytes(self.harness.stderr),
                        "first empty field idle preparation completed")
        self.assertEqual(self.stats_fields()[1]["history_words"], "0")

        other.grab_focus()
        self.pump_until(other.has_focus, "second empty field focused")
        self.assertEqual(self.window.get_window().get_xid(), parent_xid)
        self.assertEqual(self.stats_fields()[1]["history_words"], "0")
        completed_before = bytes(self.harness.stderr).count(warm_marker)
        # One synchronous read for A may finish after B gains focus. Requiring
        # two new completions excludes that read from satisfying preparation.
        self.pump_until(
            lambda: bytes(self.harness.stderr).count(warm_marker) >= completed_before + 2,
            "second empty field idle preparation completed after focus switch",
        )
        self.assertEqual(self.entry.get_text(), "")
        self.assertEqual(other.get_text(), "")
        self.assertEqual(self.stats_fields()[1]["history_words"], "0")

        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "first field refocused before physical word")
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo",
                        "first field physical word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO",
                        "first field correction")

        other.grab_focus()
        self.pump_until(other.has_focus, "second field focused")
        self.assertEqual(self.window.get_window().get_xid(), parent_xid)

        self.harness.type_word("hELLo")
        self.pump_until(lambda: other.get_text() == "hELLo",
                        "second field first physical word")
        self.send_chord((KEY_LEFTCTRL,))
        try:
            self.pump_until(lambda: other.get_text() == "HellO",
                            "first correction in the second field")
        except AssertionError as error:
            self.fail(f"{error}\nfirst={self.entry.get_text()!r} "
                      f"second={other.get_text()!r} focus={other.has_focus()}")
        self.assertEqual(self.entry.get_text(), "HellO")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: other.get_text() == "HellOf",
                        "next physical key stays in second field")
        self.assertEqual(self.entry.get_text(), "HellO")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        if helper_pid is not None:
            self.assertEqual(self.session_bridge_process.pid, helper_pid)
            self.assertEqual(process_start_time(helper_pid), helper_start)
            self.assertIsNone(self.session_bridge_process.poll())

    def test_first_word_after_reparent_and_focus_switch_is_independent(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo",
                        "original field physical word before reparent")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO",
                        "original field correction before reparent")

        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        other = Gtk.Entry()
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(other, False, False, 0)
        self.window.add(box)
        self.window.show_all()
        other.grab_focus()
        self.pump_until(other.has_focus, "new field focused after reparent")

        self.harness.type_word("hELLo")
        self.pump_until(lambda: other.get_text() == "hELLo",
                        "new field physical word after reparent")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: other.get_text() == "HellO",
                        "first correction in new field after reparent")
        self.assertEqual(self.entry.get_text(), "HellO")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")

    def test_selected_combining_mark_and_space_keep_plain_text(self) -> None:
        self.prepare_entry_selection()
        source = "Cafe\u0301 "
        self.entry.set_text("before " + source + "after")
        self.entry.select_region(7, 7 + len(source))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                        "exact selection with a combining mark and separator")
        self.send_chord((KEY_LEFTALT,))
        self.wait_word_dispatches(1, "plain selection case change")
        self.pump_until(lambda: self.entry.get_text() == "before cAFE\u0301 after",
                        "combining mark and space preserved before next word")
        self.assertEqual(self.entry.get_position(), 7 + len(source))

    def test_gui_queued_inverse_survives_transient_clipboard_restore_failure(self) -> None:
        self.prepare_selected_case_paste()
        native_undo_keys = []

        def observe_native_undo(_entry, event) -> bool:
            if event.keyval in (Gdk.KEY_z, Gdk.KEY_Z) and event.state & Gdk.ModifierType.CONTROL_MASK:
                native_undo_keys.append(event.keyval)
            return False

        self.entry.connect("key-press-event", observe_native_undo)
        markers = {name: pathlib.Path("/run", f"punto-e2e-{name}") for name in (
            "arm-after-paste-delivered", "after-paste-delivered", "release-after-paste-delivered",
            "drop-rollback-timestamp", "rollback-timestamp-dropped",
        )}
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        markers["arm-after-paste-delivered"].touch(mode=0o600)
        dispatch_start = len(self.harness.stderr)
        self.send_chord((KEY_LEFTALT,))
        try:
            self.pump_until(lambda: markers["after-paste-delivered"].exists()
                            and self.entry.get_text() == PASTE_CASE_RESULT,
                            "GTK paste delivered and held before edit completion")
            markers["drop-rollback-timestamp"].touch(mode=0o600)
            self.send_chord((KEY_LEFTCTRL,), KEY_Z)
            self.assertEqual(self.output_count(KEY_Z), 0)
            self.assertFalse(markers["rollback-timestamp-dropped"].exists())
            self.assertNotIn(b"Word edit dispatch status=", self.harness.stderr[dispatch_start:])
        finally:
            markers["release-after-paste-delivered"].touch(mode=0o600)
        queued_at = time.monotonic()

        self.pump_until(markers["rollback-timestamp-dropped"].exists,
                        "queued undo overlaps one dropped restore timestamp")
        self.assertFalse(markers["drop-rollback-timestamp"].exists())
        second = markers["drop-rollback-timestamp"]
        second.touch(mode=0o600, exist_ok=False)
        self.pump_until(lambda: not second.exists(), "service retry loses the second timestamp")
        print("GUI queued before two confirmed timestamp losses", flush=True)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "original clipboard restored")
        restored_ms = (time.monotonic() - queued_at) * 1000
        self.wait_word_dispatches(
            2, "retired clipboard allows queued GUI undo",
            ready=lambda: len(native_undo_keys) == 1 or self.entry.get_text() == PASTE_CASE_ORIGINAL,
        )
        print(f"GTK transient fault: recovery_ms={restored_ms:.0f} "
              f"completion_ms={(time.monotonic()-queued_at)*1000:.0f} "
              f"native_Z={len(native_undo_keys)} relay_Z={self.output_count(KEY_Z)} "
              f"dispatches={self.stats_fields()[1]['word_dispatches']}", flush=True)
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.assertEqual(self.output_count(KEY_Z, 0), 0)

    def test_inverse_restores_exact_explicit_selection_inside_word(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("leftghbdtnright")
        self.entry.select_region(4, 10)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "selected interior range")
        self.send_chord((KEY_LEFTSHIFT,))
        self.wait_word_dispatches(1, "only explicit selection converted")
        self.assertEqual(self.entry.get_text(), "leftприветright")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_word_dispatches(2, "inverse at the same interior range")
        self.assertEqual(self.entry.get_text(), "leftghbdtnright")
        self.assertEqual(self.entry.get_position(), 10)
        self.assertEqual(self.output_count(KEY_Z, 1), 0)

    def test_inverse_after_explicit_selection_rejects_moved_duplicate_word(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn привет")
        self.entry.select_region(0, 6)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "explicit selection source before duplicate move")
        self.send_chord((KEY_LEFTSHIFT,))
        self.wait_word_dispatches(1, "explicit selection layout converted")
        self.assertEqual(self.entry.get_text(), "привет привет")
        self.assertEqual(self.keyboard_group(), 1)
        self.entry.set_position(-1)
        self.pump_until(lambda: self.entry.get_position() == 13,
                        "caret moved to duplicate neighbor")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(
            lambda: int(self.stats_fields()[1]["word_dispatches"]) >= 2
            or "Word edit dispatch status=0" in self.harness.diagnostic(),
            "moved duplicate inverse rejected",
        )
        self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 1)
        self.assertEqual(self.entry.get_text(), "привет привет")
        self.assertEqual(self.entry.get_position(), 13)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.output_count(KEY_Z, 1), 0)

    def test_inverse_after_explicit_selection_rejects_active_selection_on_xinput_outage(self) -> None:
        self.prepare_entry_selection()
        self.entry.set_text("ghbdtn other")
        self.entry.select_region(0, 6)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "explicit selection source before noncollapsed undo")
        self.send_chord((KEY_LEFTSHIFT,))
        self.wait_word_dispatches(1, "explicit selection converted before active selection")
        self.assertEqual(self.entry.get_text(), "привет other")
        self.assertEqual(self.keyboard_group(), 1)
        self.entry.select_region(7, 12)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (7, 12),
                        "new noncollapsed selection")
        arm = pathlib.Path("/run/punto-e2e-fail-initial-xinput-barrier")
        arm.unlink(missing_ok=True)
        self.addCleanup(arm.unlink, missing_ok=True)
        arm.touch(mode=0o600)
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(
            lambda: int(self.stats_fields()[1]["word_dispatches"]) >= 2
            or "Word edit dispatch status=0" in self.harness.diagnostic(),
            "noncollapsed active selection undo rejected",
        )
        self.assertEqual(int(self.stats_fields()[1]["word_dispatches"]), 1)
        self.assertEqual(self.entry.get_text(), "привет other")
        self.assertEqual(self.entry.get_selection_bounds(), (7, 12))
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.output_count(KEY_Z, 1), 0)

    def test_immediate_undo_restores_word_and_then_passes_through(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "physical source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO", "case correction before undo")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "immediate Punto undo")
        self.wait_event_loop_idle("Punto undo completed")
        self.assertEqual(self.output_count(KEY_Z, 1), 0)
        self.assertEqual(self.output_count(KEY_Z, 0), 0)
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.output_count(KEY_Z, 0) == 1, "second undo release passed to application")
        self.assertEqual(self.output_count(KEY_Z, 1), 1)
        self.assertEqual(self.output_count(KEY_Z, 2), 0)

    def test_manual_case_after_backspace_uses_visible_word(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "physical source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO", "first case correction")
        self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == "Hell", "backspace edits visible correction")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "hELL", "case correction uses remaining visible word")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_textview_editor_transaction_word_and_selection(self) -> None:
        self.prepare_word_editor()
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("TextView transaction focus", widget=editor)
        document = editor.get_buffer()

        self.harness.type_word("hELLo")
        self.pump_until(
            lambda: document.get_text(*document.get_bounds(), True) == "hELLo",
            "TextView physical source word",
        )
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(
            lambda: document.get_text(*document.get_bounds(), True) == "HellO",
            "TextView editor-owned word change",
        )
        caret = document.get_iter_at_mark(document.get_insert()).get_offset()
        self.assertEqual(caret, 5)

        document.set_text("before ghbdtn after")
        document.select_range(
            document.get_iter_at_offset(7), document.get_iter_at_offset(13))
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
            "TextView editor-owned selection source",
        )
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: document.get_text(*document.get_bounds(), True)
            == "before привет after",
            "TextView editor-owned selection change",
        )
        self.assertEqual(document.get_selection_bounds(), ())
        self.assertEqual(document.get_iter_at_mark(document.get_insert()).get_offset(), 13)
        self.harness.type_word("f")
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True)
                        == "before привета after", "next key preserves TextView prefix and suffix")
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "startup clipboard baseline",
        )

    def test_ctrl_shift_z_passes_through_with_fresh_punto_undo(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "physical source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO", "fresh correction before native redo")
        self.send_chord((KEY_LEFTCTRL, KEY_LEFTSHIFT), KEY_Z)
        self.pump_until(lambda: self.output_count(KEY_Z, 0) == 1, "native redo release")
        self.assertEqual(self.output_count(KEY_Z, 1), 1)
        self.wait_event_loop_idle("native redo completed")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.entry.get_text(), "HellO")

    def assert_native_undo_after_invalidation(self, expire: bool) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "physical source word")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: self.entry.get_text() == "HellO", "successful correction")
        if expire:
            self.pump_for(2.6)
            expected = "HellO"
        else:
            self.harness.type_word("f")
            self.pump_until(lambda: self.entry.get_text() == "HellOf", "new physical input invalidates undo")
            expected = "HellOf"
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.output_count(KEY_Z, 0) == 1, "native undo release after invalidation")
        self.assertEqual(self.output_count(KEY_Z, 1), 1)
        self.wait_event_loop_idle("invalidated undo processed")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.entry.get_text(), expected)

    def test_expired_undo_passes_to_application(self) -> None:
        self.assert_native_undo_after_invalidation(expire=True)

    def test_new_input_invalidates_punto_undo(self) -> None:
        self.assert_native_undo_after_invalidation(expire=False)

    def test_manual_layout_preserves_repeated_space(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("ghbdtn")
        self.harness.send_events([
            (EV_KEY, KEY_SPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_SPACE, 2), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_SPACE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn  ", "physical repeated spaces")
        self.assertEqual(self.output_count(KEY_SPACE, 1), 1)
        self.assertEqual(self.output_count(KEY_SPACE, 2), 1)
        self.assertEqual(self.output_count(KEY_SPACE, 0), 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет  ", "manual correction preserves repeated separators")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.output_count(KEY_PAUSE), 0)

    def test_manual_word_layout_preserves_literal_textview_tab(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("text view focus", widget=editor)
        document = editor.get_buffer()

        def visible_text():
            start, end = document.get_bounds()
            return document.get_text(start, end, True)

        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: visible_text() == "ghbdtn\t", "physical literal tab in text view")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: visible_text() == "привет\t", "word correction preserves literal tab")
        self.assertFalse(document.get_has_selection())
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "tab replacement restores clipboard after transfer")

    def test_auto_word_layout_preserves_literal_textview_tab(self) -> None:
        self.prepare_word_editor()
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("text view focus", widget=editor)
        document = editor.get_buffer()

        def visible_text():
            return document.get_text(*document.get_bounds(), True)

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: visible_text() == "ghbdtn", "physical source before automatic Tab")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: visible_text() == "привет\t", "automatic correction preserves literal tab")
        self.assertFalse(document.get_has_selection())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original TextView Tab release")
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "automatic tab replacement restores clipboard")
        self.harness.type_word("f")
        self.pump_until(lambda: visible_text() == "привет\tа", "automatic Tab retains target layout")

    def wait_source_entry(self, description: str, *, widget: "Gtk.Widget | None" = None) -> None:
        widget = self.entry if widget is None else widget
        self.pump_until(widget.has_focus, description)
        stderr = self.harness.stderr
        offset = len(stderr)
        warm_marker = b"[punto-e2e] editor_warmed\n"
        # One in-flight read for the previous editor may finish after focus changes.
        self.pump_until(lambda: widget.has_focus() and stderr.count(warm_marker, offset) >= 2,
                        f"{description} confirmed by AT-SPI")

    def test_auto_entry_tab_corrects_before_focus_transfer(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus before Tab")

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        sent_at = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.output_count(KEY_TAB, 1) == 1,
                        "original Tab output")
        output_ms = round((time.monotonic() - sent_at) * 1000)
        self.assertLess(output_ms, 1000)
        print(json.dumps({"r37_upstream_tab_release_ms": output_ms,
                          "path": "EventLoop_to_XTEST_relay_to_GTK"}), flush=True)
        self.pump_until(next_editor.has_focus, "original Tab focus transfer")
        self.assertEqual(self.entry.get_text(), "привет", self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original Tab release")
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "original clipboard restoration")
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "first key in corrected layout after focus transfer")

    def test_pause_ru_keypad_with_literal_tab_roundtrip(self) -> None:
        self.check_keypad_tab_roundtrip(automatic=False)

    def test_pause_ru_keypad_after_auto_skips_literal_tab(self) -> None:
        self.check_keypad_tab_roundtrip(automatic=True)

    def test_pause_uppercase_keeps_keypad_origin_across_literal_tab(self) -> None:
        self.check_keypad_tab_roundtrip(automatic=False, capitalize=True)

    def test_pause_two_level_caps_keeps_keypad_origin(self) -> None:
        self.check_keypad_tab_roundtrip(automatic=False, two_level=True)

    def check_keypad_tab_roundtrip(self, *, automatic: bool, capitalize: bool = False,
                                  two_level: bool = False) -> None:
        self.prepare_word_editor()
        if not automatic:
            self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("literal Tab keypad field", widget=editor)
        if two_level:
            self.install_word_test_map(
                'key <AC05> { type[Group1]="TWO_LEVEL", type[Group2]="TWO_LEVEL", '
                'symbols[Group1]=[ g, G ], symbols[Group2]=[ Cyrillic_pe, Cyrillic_PE ] };')
            self.assertEqual(self.lookup_test_keysym(LETTER_CODES["g"], 1, 19), "Cyrillic_PE")
            self.assertEqual(self.lookup_test_keysym(LETTER_CODES["g"], 0, 19), "G")
        self.set_desktop_layout(1)
        self.keyboard_locks(18 if two_level else 16)
        document = editor.get_buffer()
        text = lambda: document.get_text(*document.get_bounds(), True)
        self.harness.send_key(LETTER_CODES["g"], shifted=two_level)
        self.harness.send_key(KEY_KPDOT)
        self.harness.send_key(KEY_TAB)
        initial = "П,\t" if two_level else "п,\t"
        self.pump_until(lambda: text() == initial, "Russian keypad and literal Tab")
        if capitalize:
            document.set_text("П,\t")
            document.place_cursor(document.get_end_iter())
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "keypad layout preserving literal Tab")
        self.assertEqual(text(), "G.\t" if capitalize or two_level else "g.\t")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(2, "keypad roundtrip preserving literal Tab")
        self.assertEqual(text(), "П,\t" if capitalize else initial)

    def prepare_literal_tab_editor(self):
        self.prepare_word_editor()
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("literal Tab source field", widget=editor)
        return editor.get_buffer()

    def test_auto_literal_tab_keeps_punto_undo(self) -> None:
        document = self.prepare_literal_tab_editor()
        text = lambda: document.get_text(*document.get_bounds(), True)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: text() == "привет\t", "actual automatic correction plus literal Tab")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "clipboard settled before immediate Punto undo")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: text() == "ghbdtn\t", "exact Punto inverse includes original literal Tab")
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: text() == "ghbdtn\tf", "undo restores EN for the next ordinary key")
        self.assertEqual(self.stats_fields()[1]["exclusions"], "0")

    def test_auto_literal_tab_explicit_gesture_learns_once(self) -> None:
        document = self.prepare_literal_tab_editor()
        text = lambda: document.get_text(*document.get_bounds(), True)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: text() == "привет\t", "automatic literal Tab correction")
        self.wait_word_dispatches(1, "literal Tab candidate dispatched")
        self.send_explicit_learning_gesture()
        self.pump_until(lambda: text() == "ghbdtn\t", "explicit inverse includes literal Tab")
        self.wait_word_dispatches(2, "literal Tab inverse dispatched")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.pump_until(lambda: exclusions.exists() and exclusions.read_text() == "ghbdtn\n",
                        "literal Tab learns the word, not its delimiter")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 0)

    def test_auto_literal_tab_three_backspaces_do_not_learn(self) -> None:
        document = self.prepare_literal_tab_editor()
        text = lambda: document.get_text(*document.get_bounds(), True)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: text() == "привет\t", "automatic Tab correction before learning")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "clipboard settled before Backspace learning")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        baseline_generation = self.stats_fields()[1]["learning_generation"]
        self.assertEqual(self.stats_fields()[1]["exclusions"], "0")
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text(),
                         "correction alone must not teach an exclusion")
        for number, expected in enumerate(("привет", "приве", "прив"), 1):
            self.harness.send_key(KEY_BACKSPACE)
            self.pump_until(lambda: text() == expected, f"actual Backspace {number}")
            fields = self.stats_fields()[1]
            self.assertEqual(fields["exclusions"], "0")
            self.assertEqual(fields["learning_generation"], baseline_generation)
            self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text(),
                             "ordinary Backspaces must not teach an exclusion")
        self.pump_until(lambda: text() == "прив", "three actual Backspaces include the literal Tab")
        self.wait_event_loop_idle("literal Tab deletion completed without learning")
        self.assertEqual(self.stats_fields()[1]["exclusions"], "0")
        self.assertEqual(self.stats_fields()[1]["learning_generation"], baseline_generation)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 3)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 3)

    def test_auto_entry_tab_read_deadline_releases_original_tab(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "source Entry before deadline control")
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        marker = pathlib.Path("/run/punto-e2e-withhold-primary-conversion-barrier")
        marker.touch(mode=0o600)
        sent_at = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original Tab pair after bounded read refusal")
        self.assertLess(time.monotonic() - sent_at, 1.0)
        self.assertFalse(marker.exists())
        self.assertTrue(pathlib.Path(
            "/run/punto-e2e-primary-conversion-barrier-submitted").exists())
        self.pump_until(next_editor.has_focus, "unchanged Tab reaches destination")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "f",
                        "ordinary next key stays in original EN source")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_auto_entry_tab_reader_loss_collapses_exact_source_range(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        destination = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(destination, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "source before PRIMARY reader loss")
        daemon_pid = self.harness.process.pid
        names = ("fail-next-primary-transport",)
        markers = [pathlib.Path("/run", f"punto-e2e-{name}") for name in names]
        for marker in markers:
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "real typed source")
        prepared = []

        def close_prepared_reader(_entry, _property):
            if not prepared and self.entry.get_selection_bounds() == (0, 6):
                prepared.append(self.output_count(KEY_TAB, 1))
                markers[0].touch(mode=0o600)

        self.entry.connect("notify::selection-bound", close_prepared_reader)
        self.entry.connect("notify::cursor-position", close_prepared_reader)
        started = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "unchanged Tab after bounded reader failure")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(prepared, [0], "actual selection was prepared before original Tab")
        self.assertFalse(markers[0].exists(), "real PRIMARY read consumed the connection-failure seam")
        rights = [phase for phase, name, _ in self.key_events if name == "Right"]
        self.assertEqual(rights, ["press", "release"],
                         "exact continuous accessible range authorizes one collapse pair")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.assertEqual(self.output_count(KEY_V), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_TAB, KEY_RIGHT, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_auto_entry_tab_prepared_cleanup_respects_hard_expiry(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        destination = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(destination, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "source Entry before prepared expiry")
        daemon_pid = self.harness.process.pid
        observations = []

        def observe_selection(_entry, _property):
            if self.entry.get_selection_bounds() == (0, 6):
                observations.append(self.output_count(KEY_TAB, 1))

        self.entry.connect("notify::selection-bound", observe_selection)
        self.entry.connect("notify::cursor-position", observe_selection)
        names = ("arm-fail-selection-revalidation",
                 "selection-revalidation-fault-armed",
                 "primary-payload-read-failed",
                 "expire-prepared-cleanup-hard-deadline",
                 "prepared-cleanup-hard-deadline-expired")
        markers = [pathlib.Path("/run", f"punto-e2e-{name}") for name in names]
        for marker in markers:
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "physical source")
        markers[0].touch(mode=0o600)
        markers[3].touch(mode=0o600)
        sent_at = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original Tab after injected hard expiry")
        self.assertLess(time.monotonic() - sent_at, 1.0)
        self.assertTrue(all(markers[index].exists() for index in (1, 2, 4)))
        self.assertIn(0, observations, "real prepared range before Tab dispatch")
        self.assertFalse(any(phase == "press" and name == "Right"
                             for phase, name, _time in self.key_events))
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.pump_until(destination.has_focus, "original Tab transfers focus")
        self.harness.type_word("f")
        document = destination.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "next physical key follows observed target RU layout")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        for key in (KEY_TAB, KEY_RIGHT, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_auto_entry_tab_nested_delete_preserves_following_input(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        observations: list[tuple[str, bool, str, int]] = []
        deletions: list[tuple[int, int]] = []
        insertions: list[str] = []
        armed = {"value": True}
        release = {"value": False}

        def on_delete(_widget, _start, _end):
            if not armed["value"]:
                return
            armed["value"] = False
            deletions.append((_start, _end))

            def send_following_input():
                self.harness.type_word("f")
                return False

            def release_from_control_source():
                observations.append(("before_release", self.entry.has_focus(),
                                     self.entry.get_text(),
                                     self.output_count(KEY_TAB, 1)))
                release["value"] = True
                return False

            GLib.timeout_add(5, send_following_input)
            GLib.timeout_add(40, release_from_control_source)
            until = time.monotonic() + 2.0
            while not release["value"] and time.monotonic() < until:
                if Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                else:
                    time.sleep(0.002)

        self.entry.connect("delete-text", on_delete)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.entry.get_buffer().connect(
            "inserted-text", lambda _buffer, _position, text, _length:
            insertions.append(text))
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: bool(observations), "nested delete control callback")
        self.assertEqual(observations, [("before_release", True, "ghbdtn", 0)],
                         self.harness.diagnostic())
        self.pump_until(next_editor.has_focus, "original Tab focus after edit")
        self.assertEqual(self.entry.get_text(), "привет", self.harness.diagnostic())
        self.assertEqual(deletions, [(0, 6)])
        self.assertEqual(insertions, ["привет"])
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "queued following key after original Tab")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original Tab release")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "original clipboard restoration")
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def prepare_portable_clipboard(self):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        payloads = (
            ("UTF8_STRING", "UTF8_STRING", 8, b"portable clipboard sentinel"),
            ("text/html", "text/html", 8, b"<b>portable</b>\x00tail"),
            ("chromium/x-web-custom-data", "chromium/x-web-custom-data", 8,
             b"\x00\xff\x80\x00"),
            ("application/x-punto-fixture", "application/octet-stream", 8,
             b"\x00\xff\x01\x00\x7f\x80\x00"),
        )
        class TargetEntry(ctypes.Structure):
            _fields_ = [("target", ctypes.c_char_p), ("flags", ctypes.c_uint),
                        ("info", ctypes.c_uint)]
        get_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_uint, ctypes.c_void_p)
        clear_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
        library = ctypes.CDLL(ctypes.util.find_library("gtk-3"))
        gdk = ctypes.CDLL(ctypes.util.find_library("gdk-3"))
        gdk.gdk_atom_intern.argtypes = (ctypes.c_char_p, ctypes.c_int)
        gdk.gdk_atom_intern.restype = ctypes.c_void_p
        library.gtk_selection_data_set.argtypes = (
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
        def provide(_clipboard, selection, info, _data):
            _, data_type, format_bits, data = payloads[info]
            storage = ctypes.create_string_buffer(data)
            library.gtk_selection_data_set(selection,
                gdk.gdk_atom_intern(data_type.encode("ascii"), False),
                format_bits, storage, len(data))
        get = get_type(provide)
        clear = clear_type(lambda *_args: None)
        targets = (TargetEntry * len(payloads))(*(
            TargetEntry(name.encode("ascii"), 0, index)
            for index, (name, *_rest) in enumerate(payloads)))
        capsule_pointer = ctypes.pythonapi.PyCapsule_GetPointer
        capsule_pointer.argtypes = (ctypes.py_object, ctypes.c_char_p)
        capsule_pointer.restype = ctypes.c_void_p
        library.gtk_clipboard_set_with_data.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(TargetEntry), ctypes.c_uint,
            get_type, clear_type, ctypes.c_void_p)
        library.gtk_clipboard_set_with_data.restype = ctypes.c_int
        self.assertTrue(library.gtk_clipboard_set_with_data(
            capsule_pointer(clipboard.__gpointer__, None), targets, len(targets),
            get, clear, None))
        self._portable_clipboard_callbacks = (get, clear, targets, library, gdk)
        self.addCleanup(clipboard.set_text, "retired portable fixture", -1)
        def snapshot():
            available, atoms = clipboard.wait_for_targets()
            self.assertTrue(available)
            names = sorted(atom.name() for atom in atoms if atom.name() not in
                           ("TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS"))
            data = []
            for name in names:
                value = clipboard.wait_for_contents(Gdk.atom_intern(name, False))
                self.assertIsNotNone(value, name)
                data.append((name, value.get_data_type().name(), value.get_format(),
                             value.get_data()))
            return data
        before = snapshot()
        self.assertEqual(before, sorted(payloads))

        def assert_restored() -> None:
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                            == "portable clipboard sentinel", "complete baseline restoration")
            self.assertEqual(snapshot(), before)
        return assert_restored

    def test_auto_tab_portable_clipboard_preserves_all_representations(self) -> None:
        self.prepare_word_editor()
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        destination = Gtk.Entry()
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(destination, False, False, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "portable clipboard source focus")
        assert_restored = self.prepare_portable_clipboard()
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "portable source word")
        self.harness.send_key(KEY_TAB)
        self.pump_until(destination.has_focus, "original Tab after portable correction")
        self.assertEqual(self.entry.get_text(), "привет", self.harness.diagnostic())
        assert_restored()
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: destination.get_text() == "а", "next key in RU after Tab")
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_auto_tab_rich_clipboard_refuses_and_recovers(self) -> None:
        self.assert_auto_tab_rich_clipboard_refuses_and_recovers()

    def test_auto_tab_fresh_origin_with_renewed_none_identity_recovers(self) -> None:
        self.assert_auto_tab_rich_clipboard_refuses_and_recovers(renew_primary=True)

    def assert_auto_tab_rich_clipboard_refuses_and_recovers(self, renew_primary=False) -> None:
        self.prepare_word_editor()
        ownership = []
        primary = Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY)
        handler = primary.connect(
            "owner-change", lambda _clipboard, event:
            ownership.append((event.owner, event.selection_time)))
        self.addCleanup(primary.disconnect, handler)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        daemon_pid = self.harness.process.pid

        rich_document = Gtk.TextBuffer()
        rich_document.set_text("formatted clipboard sentinel")
        rich_document.apply_tag(rich_document.create_tag("emphasis", weight=700),
                                *rich_document.get_bounds())
        rich_document.select_range(*rich_document.get_bounds())
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        rich_document.copy_clipboard(clipboard)
        Gdk.flush()

        def snapshot():
            available, atoms = clipboard.wait_for_targets()
            self.assertTrue(available)
            names = sorted(atom.name() for atom in atoms)
            self.assertTrue(any("rich-text" in name for name in names), names)
            representations = []
            for name in names:
                if name in ("TARGETS", "MULTIPLE", "SAVE_TARGETS"):
                    continue
                payload = clipboard.wait_for_contents(Gdk.atom_intern(name, False))
                self.assertIsNotNone(payload, name)
                representations.append((name, payload.get_data_type().name(),
                                        payload.get_format(), payload.get_data()))
            return self.selection_owner("CLIPBOARD"), names, representations

        before = snapshot()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "original Tab after safe clipboard refusal")
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original refused Tab release")
        self.assertEqual(self.entry.get_text(), "ghbdtn", self.harness.diagnostic())
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertIn("r37_tab_edit status=0 stage=clipboard_snapshot_targets",
                      self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_V), 0)
        self.assertFalse(any(phase == "press" and name in ("v", "V")
                             for phase, name, _ in self.key_events))

        self.set_selection(Gdk.SELECTION_CLIPBOARD, "startup clipboard baseline")
        self.entry.grab_focus_without_selecting()
        self.wait_source_entry("fresh source focus without restart")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len("ghbdtn"))
        if renew_primary:
            owner = self.selection_owner()
            self.assertNotEqual(owner, 0)
            self.pump_until(
                lambda: any(window and window.get_xid() == owner
                            for window, _stamp in ownership),
                "retained GTK PRIMARY ownership event")
            owner_window, old_stamp = next(
                (window, stamp) for window, stamp in reversed(ownership)
                if window and window.get_xid() == owner)
            self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
            self.assertTrue(Gdk.selection_owner_set_for_display(
                Gdk.Display.get_default(), owner_window, Gdk.SELECTION_PRIMARY,
                Gdk.CURRENT_TIME, False))
            Gdk.flush()
            self.pump_until(
                lambda: any(window and window.get_xid() == owner and
                            stamp != old_stamp for window, stamp in ownership),
                "fresh same-owner server PRIMARY identity")
            self.assertEqual(self.selection_owner(), owner)
            self.assertIsNone(self.selection_text(Gdk.SELECTION_PRIMARY))
        self.set_desktop_layout(0)
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ghbdtn",
                        "fresh input without bypassing PRIMARY admission")
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "fresh original Tab focus transfer")
        self.assertEqual(self.entry.get_text(), "ghbdtn привет", self.harness.diagnostic())
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 2,
                        "fresh original Tab release")
        self.assertEqual(self.output_count(KEY_TAB, 1), 2)
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "fresh destination input uses recovered RU source")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "recovered clipboard restoration")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_auto_tab_preflight_refuses_before_paste_and_recovers(self) -> None:
        self.prepare_word_editor()
        fault = pathlib.Path("/run/punto-e2e-withhold-post-bridge-pointer")
        consumed = pathlib.Path("/run/punto-e2e-post-bridge-pointer-reply-withheld")
        for marker in (fault, consumed):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        fault.touch(mode=0o600)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        activations = self.desktop_activation_count()
        clipboard_owner = self.selection_owner("CLIPBOARD")
        self.addCleanup(self.set_desktop_layout, 0)
        if self.real_layout_bridge is not None:
            self.addCleanup(setattr, self.real_layout_bridge, "suppress_xkb_once", False)
            self.real_layout_bridge.suppress_xkb_once = True
        else:
            self.layout_shortcut.arm_source_only_activation()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        started = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "original Tab after preflight refusal")
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "refused original Tab release")
        self.assertFalse(fault.exists())
        self.assertTrue(consumed.exists(), "genuine pointer reply captured before deadline")
        self.assertIn("r37_tab_edit status=0 stage=layout_bridge_xkb_timeout",
                      self.harness.diagnostic())
        tab_times = [at for at, kind, code, _ in self.harness.relay.snapshot()
                     if kind == EV_KEY and code == KEY_TAB]
        self.assertEqual(len(tab_times), 2)
        self.assertLessEqual(max(tab_times) - started, 1.0,
                             self.harness.diagnostic())
        self.assertEqual(self.desktop_activation_count(), activations + 1)
        self.assertEqual(self.desktop_source_role(), 1)
        if self.real_layout_bridge is not None:
            self.assertFalse(self.real_layout_bridge.suppress_xkb_once)
        self.assertEqual(self.entry.get_text(), "ghbdtn", self.harness.diagnostic())
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len("ghbdtn"))
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                         "startup clipboard baseline")
        self.assertFalse(any(phase == "press" and name in ("v", "V")
                             for phase, name, _ in self.key_events))
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

        self.set_desktop_layout(0)
        self.entry.grab_focus_without_selecting()
        self.wait_source_entry("fresh source focus without restart")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len("ghbdtn"))
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ghbdtn",
                        "fresh input after desktop mismatch without PRIMARY reset")
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "fresh original Tab focus transfer")
        self.assertEqual(self.entry.get_text(), "ghbdtn привет", self.harness.diagnostic())
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 2,
                        "fresh original Tab release")
        self.assertEqual(self.output_count(KEY_TAB, 1), 2)
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "fresh destination input uses recovered RU source")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "recovered clipboard restoration")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def begin_blocked_tab_input(
            self, probe_events: list[tuple[int, int, int]]) -> tuple[float, int]:
        self.wait_event_loop_idle("source ingestion before held Tab")
        self.pump_for(0.01)
        if self.real_layout_bridge is not None:
            fixture = self.real_layout_bridge
            activations = fixture.switches
            self.addCleanup(fixture.release_result_loss)
            fixture.arm_result_loss()
        else:
            self.layout_shortcut.arm_blocked_activation()
            self.addCleanup(self.layout_shortcut.permit_activation.set)
        baseline = len(self.harness.relay.snapshot())
        started = time.monotonic()
        self.harness.send_key(KEY_TAB)
        if self.real_layout_bridge is not None:
            self.pump_until(fixture.switch_committed.is_set,
                            "committed desktop activation has no available reply")
            self.assertGreater(fixture.switch_committed_us, 0)
            self.assertLess(fixture.switch_committed_us, fixture.switch_deadline_us)
            self.assertEqual(fixture.switches, activations + 1)
            self.assertEqual(self.desktop_source_role(), 1)
            self.assertEqual(self.keyboard_group(), 1)
            self.assertTrue(fixture.hold_switch_reply)
            self.assertTrue(fixture.pending_invocations)
        else:
            self.pump_until(self.layout_shortcut.activation_started.is_set,
                            "real desktop activation holds the Tab edit")
            self.assertFalse(self.layout_shortcut.block_next_activation.is_set(),
                             "blocked activation admission was not consumed")
            self.assertEqual(self.layout_shortcut.activations, 0)
            self.assertFalse(self.layout_shortcut.permit_activation.is_set())
        self.assertNotIn("r37_tab_edit status=", self.harness.diagnostic())
        self.assertEqual(self.harness.relay.snapshot()[baseline:], [])

        self.harness.send_events(probe_events)
        probe = os.open(f"/proc/{self.harness.process.pid}/fd/0",
                        os.O_RDONLY | os.O_NONBLOCK)
        try:
            def probe_consumed():
                available = array.array("i", [0])
                fcntl.ioctl(probe, termios.FIONREAD, available, True)
                return available[0] == 0

            self.pump_until(probe_consumed, "busy macro consumed complete SYN probe",
                            timeout=0.1)
        finally:
            os.close(probe)
        if self.real_layout_bridge is not None:
            self.assertTrue(fixture.hold_switch_reply)
            self.assertEqual(fixture.switches, activations + 1)
        else:
            self.assertFalse(self.layout_shortcut.permit_activation.is_set())
            self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertNotIn("r37_tab_edit status=", self.harness.diagnostic())
        self.assertEqual(self.harness.relay.snapshot()[baseline:], [],
                         "accepted probe escaped while the Tab edit was busy")
        return started, baseline

    def test_auto_tab_release_survives_non_nested_delete(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        snapshots: list[tuple[float, float, bool]] = []
        armed = {"value": True}
        delete_entered = threading.Event()
        delete_completed = threading.Event()

        def check_active():
            if not delete_entered.wait(timeout=2.0):
                return
            until = time.monotonic() + 1.05
            while time.monotonic() < until:
                tab = [(at, value) for at, kind, code, value
                       in self.harness.relay.snapshot()
                       if kind == EV_KEY and code == KEY_TAB]
                if [value for _, value in tab] == [1, 0]:
                    snapshots.append((tab[0][0], tab[1][0],
                                      delete_completed.is_set()))
                    return
                time.sleep(0.002)

        observer = threading.Thread(target=check_active, daemon=True)
        observer.start()

        def on_delete(_widget, _start, _end):
            if not armed["value"]:
                return
            armed["value"] = False

            delete_entered.set()
            time.sleep(1.25)
            delete_completed.set()

        self.entry.connect("delete-text", on_delete)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        started = time.monotonic()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: bool(snapshots), "bounded Tab lifecycle snapshot")
        observer.join(timeout=1.0)
        self.assertEqual(len(snapshots), 1, self.harness.diagnostic())
        press_at, release_at, callback_completed = snapshots[0]
        self.assertLessEqual(press_at - started, 1.0, self.harness.diagnostic())
        self.assertLessEqual(release_at - started, 1.0, self.harness.diagnostic())
        self.assertLessEqual(press_at, release_at)
        self.assertFalse(callback_completed,
                         "Tab was not released until GTK unblocked")
        self.pump_until(next_editor.has_focus, "original Tab focus after edit")
        self.assertEqual(self.entry.get_text(), "привет", self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        restoration_started = time.monotonic()
        restoration_observations = []

        def clipboard_restored():
            text = self.selection_text(Gdk.SELECTION_CLIPBOARD)
            restored = text == "startup clipboard baseline"
            restoration_observations.append({
                "elapsed_ms": round((time.monotonic() - restoration_started) * 1000),
                "owner": self.selection_owner("CLIPBOARD"),
                "baseline": restored,
                "none": text is None,
            })
            return restored

        self.pump_until(clipboard_restored,
                        "non-nested paste restores the exact clipboard baseline")
        self.assertEqual(self.external_selection_text(),
                         "startup clipboard baseline", self.harness.diagnostic())
        print(json.dumps({"non_nested_clipboard": restoration_observations}))
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "next physical character follows the corrected RU layout")
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_auto_tab_respects_learned_exclusion(self) -> None:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ",
                        "automatic correction before exclusion")
        self.send_explicit_learning_gesture()
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ",
                        "undo records exclusion")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.pump_until(lambda: exclusions.exists() and
                        "ghbdtn\n" in exclusions.read_text(),
                        "exclusion persisted")
        self.harness.send_key(KEY_LEFT)
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "excluded source before Tab")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original excluded Tab release")
        self.assertEqual(self.entry.get_text(), "ghbdtn",
                         self.harness.diagnostic())

    def test_auto_tab_following_window_backpressures_without_loss(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        writer_done = threading.Event()
        writer_errors: list[BaseException] = []
        cycles = 1200
        following = [(kind, code, value) for _ in range(cycles)
                     for kind, code, value in
                     ((EV_KEY, KEY_LEFT, 1), (EV_SYN, SYN_REPORT, 0),
                      (EV_KEY, KEY_LEFT, 0), (EV_SYN, SYN_REPORT, 0))]

        def send_following():
            try:
                self.harness.send_events(following[4:])
            except BaseException as error:
                writer_errors.append(error)
            finally:
                writer_done.set()

        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        activations = self.desktop_activation_count()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        started, baseline = self.begin_blocked_tab_input(following[:4])
        writer = threading.Thread(target=send_following, daemon=True)
        writer.start()
        try:
            self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                            "saturated busy edit releases original Tab")
            tab_times = [at for at, kind, code, _ in self.harness.relay.snapshot()
                         if kind == EV_KEY and code == KEY_TAB]
            self.assertEqual(len(tab_times), 2)
            self.assertLessEqual(max(tab_times) - started, 1.0,
                                 self.harness.diagnostic())
            self.pump_until(writer_done.is_set, "saturated upstream writer drains")
            self.assertEqual(writer_errors, [])
            self.pump_until(lambda: self.output_count(KEY_LEFT, 0) == cycles,
                            "all accepted key releases forwarded", timeout=8.0)
            delivered = [(kind, code, value) for _, kind, code, value
                         in self.harness.relay.snapshot()[baseline:]]
            expected = [(EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
                        (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0), *following]
            self.assertEqual(delivered, expected, self.harness.diagnostic())
            self.assertEqual(self.entry.get_text(), "ghbdtn",
                             self.harness.diagnostic())
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
            if self.real_layout_bridge is not None:
                self.real_layout_bridge.release_result_loss()
            else:
                self.layout_shortcut.permit_activation.set()
            self.pump_until(lambda: self.desktop_activation_count() == activations + 1
                            and self.keyboard_group() == 1,
                            "cancelled activation actually settles before recovery")
            self.pump_until(next_editor.has_focus, "cancelled original Tab focus")
            self.harness.type_word("f")
            document = next_editor.get_buffer()
            self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                            "following physical input drains before fresh recovery")
            self.harness.send_key(KEY_SPACE)
            self.harness.type_word("hello")
            self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а руддщ",
                            "fresh recovery uses actual settled RU source")
            self.harness.send_key(KEY_TAB)
            self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а hello\t",
                            "fresh automatic correction recovers without restart")
            self.assertTrue(next_editor.has_focus())
            self.harness.type_word("f")
            self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а hello\tf",
                            "next physical character follows recovered EN source")
            self.assertEqual(self.entry.get_text(), "ghbdtn")
            self.assertEqual(self.keyboard_group(), 0)
            self.assertEqual(self.desktop_source_role(), 0)
            self.assertFalse(document.get_has_selection())
            self.assertEqual(document.get_iter_at_mark(document.get_insert()).get_offset(),
                             len("а hello\tf"))
            self.assertEqual(self.output_count(KEY_TAB, 1), 2)
            self.assertEqual(self.output_count(KEY_TAB, 0), 2)
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
            self.assertEqual(self.desktop_activation_count(), activations + 2)
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                            == "startup clipboard baseline", "recovered clipboard restoration")
            self.assertEqual(self.harness.process.pid, daemon_pid)
            self.assertEqual(process_start_time(daemon_pid), daemon_start)
            self.assertIsNone(self.harness.process.poll())
            for code in (KEY_TAB, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                self.assertFalse(self.key_is_down(code))
        finally:
            if self.real_layout_bridge is not None:
                self.real_layout_bridge.release_result_loss()
            else:
                self.layout_shortcut.permit_activation.set()
            writer.join(timeout=1.0)

    def _capture_capacity_snapshot(
        self,
        entered: threading.Event,
        release: threading.Event,
        events: list[tuple[int, int, int]],
        baseline: int,
        minimum_committed_count: int,
        retained_frame_events: int,
        description: str,
    ) -> tuple[list[tuple[int, int, int]], threading.Event,
               threading.Thread, threading.Thread]:
        capacity = 4096
        queued_tab_release_events = 2
        capacity_marker = (
            f"[punto-e2e] macro_event_capacity reached={capacity}".encode())
        self.assertNotIn(capacity_marker, self.harness.stderr)
        drain_marker = (
            "[punto-e2e] macro_capacity_drained retained_frame_events="
            f"{retained_frame_events}\n".encode())
        self.assertNotIn(drain_marker, self.harness.stderr)
        prefix_count = capacity - queued_tab_release_events
        prefix = events[:prefix_count]
        tail = events[prefix_count:]
        self.assertEqual(len(prefix), prefix_count)
        self.assertTrue(tail, "capacity fixture must retain an upstream tail")

        allow_tail = threading.Event()
        sent = threading.Event()
        snapshots: list[list[tuple[int, int, int]]] = []
        errors: list[BaseException] = []

        def send_events() -> None:
            try:
                if not entered.wait(timeout=2.0):
                    raise RuntimeError("Tab edit did not enter the active window")
                self.harness.send_events(prefix)
                if not allow_tail.wait(timeout=EVENT_TIMEOUT):
                    raise RuntimeError("capacity snapshot did not release the upstream tail")
                self.harness.send_events(tail)
                sent.set()
            except BaseException as error:
                errors.append(error)

        def capture_snapshot() -> None:
            try:
                if not entered.wait(timeout=2.0):
                    raise RuntimeError("Tab edit did not enter the active window")
                deadline = time.monotonic() + EVENT_TIMEOUT
                while time.monotonic() < deadline:
                    if (capacity_marker in self.harness.stderr
                            and drain_marker in self.harness.stderr):
                        current = [(kind, code, value)
                                   for _, kind, code, value
                                   in self.harness.relay.snapshot()]
                        if len(current) - baseline >= minimum_committed_count:
                            # The relay reads one event at a time; a later 4ms
                            # incomplete-frame flush is not a capacity drain.
                            snapshots.append(current[:baseline + minimum_committed_count])
                            return
                    if self.harness.relay.error is not None:
                        raise self.harness.relay.error
                    time.sleep(0.002)
                raise RuntimeError("capacity output did not commit before the deadline")
            except BaseException as error:
                errors.append(error)
            finally:
                allow_tail.set()
                release.set()

        writer = threading.Thread(target=send_events, daemon=True)
        observer = threading.Thread(target=capture_snapshot, daemon=True)
        writer.start()
        observer.start()
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: bool(snapshots) or bool(errors), description)
        self.assertFalse(
            errors, f"{description}: {errors!r}\n{self.harness.diagnostic()}")
        self.assertIn(capacity_marker, self.harness.stderr)
        self.assertIn(drain_marker, self.harness.stderr)
        return snapshots[0], sent, writer, observer

    def test_auto_tab_active_window_preserves_mixed_key_lifecycles(self) -> None:
        self.prepare_word_editor()
        entered = threading.Event()
        release = threading.Event()
        armed = {"value": True}
        following: list[tuple[int, int, int]] = []
        following.extend(((EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0)))
        following.extend(((EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_PAUSE, 2), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)))
        for _ in range(1020):
            following.extend(((EV_KEY, KEY_LEFT, 1), (EV_SYN, SYN_REPORT, 0),
                              (EV_KEY, KEY_LEFT, 0), (EV_SYN, SYN_REPORT, 0)))
        following.extend(((EV_KEY, KEY_RIGHT, 1), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_RIGHT, 2), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_RIGHT, 0), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)))

        def on_delete(_widget, _start, _end):
            if armed["value"]:
                armed["value"] = False
                entered.set()
                release.wait(timeout=EVENT_TIMEOUT + 1.0)

        self.entry.connect("delete-text", on_delete)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        baseline = len(self.harness.relay.snapshot())
        during, sent, writer, observer = self._capture_capacity_snapshot(
            entered, release, following[2:], baseline, 4095, 0,
            "active mixed-key window snapshot")
        snapshot = during[baseline:]
        self.assertEqual(snapshot, [
            (EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0),
            *(event for event in following[2:4096]
              if event[:2] != (EV_KEY, KEY_PAUSE))])
        self.assertGreaterEqual(len(snapshot), 4000,
                                "active window never approached its quota")
        rights = [(code, value) for kind, code, value in snapshot
                  if kind == EV_KEY and code == KEY_RIGHT]
        self.assertEqual(sum(value == 1 for _, value in rights),
                         sum(value == 0 for _, value in rights),
                         "active window stranded KEY_RIGHT before its accepted release")
        self.assertEqual(snapshot[-1], (EV_SYN, SYN_REPORT, 0))
        self.pump_until(sent.is_set, "upstream mixed sequence sent", timeout=8.0)
        self.pump_until(lambda: self.output_count(KEY_LEFTSHIFT, 0) == 1,
                        "mixed sequence flushed", timeout=8.0)
        self.assertEqual(self.output_count(KEY_PAUSE), 0,
                         "active Tab leaked Pause to the native output")
        expected = [(EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
                    *(event for event in following
                      if event[:2] != (EV_KEY, KEY_PAUSE))]
        self.pump_until(lambda: len(self.harness.relay.snapshot()) >= baseline + len(expected),
                        "complete mixed stream including final SYN")
        delivered = [(kind, code, value) for _, kind, code, value
                     in self.harness.relay.snapshot()[baseline:]]
        self.assertEqual(delivered, expected, self.harness.diagnostic())
        self.assertEqual(self.entry.get_text(), "привет", self.harness.diagnostic())
        assert self.harness.process.stdin is not None
        self.harness.process.stdin.close()
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "complete mixed sequence EOF")
        self.assertEqual(self.harness.process.returncode, 0,
                         self.harness.diagnostic())
        writer.join(timeout=1.0)
        observer.join(timeout=1.0)

    def test_auto_tab_active_window_never_splits_syn_frame(self) -> None:
        self.prepare_word_editor()
        entered = threading.Event()
        release = threading.Event()
        armed = {"value": True}
        following: list[tuple[int, int, int]] = []
        for _ in range(1022):
            following.extend(((EV_KEY, KEY_LEFT, 1), (EV_SYN, SYN_REPORT, 0),
                              (EV_KEY, KEY_LEFT, 0), (EV_SYN, SYN_REPORT, 0)))
        following.extend(((EV_KEY, KEY_RIGHT, 1), (EV_KEY, KEY_RIGHT, 2),
                          (EV_KEY, KEY_RIGHT, 0), (EV_KEY, KEY_LEFTSHIFT, 1),
                          (EV_SYN, SYN_REPORT, 0),
                          (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)))

        def on_delete(_widget, _start, _end):
            if armed["value"]:
                armed["value"] = False
                entered.set()
                release.wait(timeout=EVENT_TIMEOUT + 1.0)

        self.entry.connect("delete-text", on_delete)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        baseline = len(self.harness.relay.snapshot())
        snapshot, sent, writer, observer = self._capture_capacity_snapshot(
            entered, release, following, baseline, 4097, 1,
            "active frame-boundary snapshot")
        self.assertGreaterEqual(len(snapshot[baseline:]), 4000,
                                "active window never approached its quota")
        self.assertEqual(snapshot[baseline:], [
            (EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0), *following[:4093]])
        self.assertEqual(snapshot[-1], (EV_SYN, SYN_REPORT, 0),
                         "active quota split a committed SYN frame")
        self.pump_until(sent.is_set, "upstream frame-boundary sequence sent",
                        timeout=8.0)
        self.pump_until(lambda: self.output_count(KEY_LEFTSHIFT, 0) == 1,
                        "frame-boundary sequence flushed", timeout=8.0)
        expected = [(EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
                    (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0), *following]
        self.pump_until(lambda: len(self.harness.relay.snapshot()) >= baseline + len(expected),
                        "complete frame-boundary stream including final SYN")
        delivered = [(kind, code, value) for _, kind, code, value
                     in self.harness.relay.snapshot()[baseline:]]
        self.assertEqual(delivered, expected, self.harness.diagnostic())
        assert self.harness.process.stdin is not None
        self.harness.process.stdin.close()
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "complete frame-boundary EOF")
        self.assertEqual(self.harness.process.returncode, 0,
                         self.harness.diagnostic())
        writer.join(timeout=1.0)
        observer.join(timeout=1.0)

    def test_auto_tab_repeated_corrections_preserve_release_and_next_input(self) -> None:
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")

        def completed_tab_releases() -> int:
            events = [(kind, code, value) for _, kind, code, value
                      in self.harness.relay.snapshot()]
            return sum(event == (EV_KEY, KEY_TAB, 0) and
                       events[index + 1] == (EV_SYN, SYN_REPORT, 0)
                       for index, event in enumerate(events[:-1]))

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "original Tab focus transfer")
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "first automatic correction settled")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "first operation dispatched once")
        self.pump_until(lambda: completed_tab_releases() >= 1,
                        "first original Tab release frame delivered")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.assertEqual(completed_tab_releases(), 1)
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        self.entry.grab_focus()
        self.wait_source_entry("fresh source focus")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "fresh word")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: self.entry.get_text() == "привет",
                        "fresh automatic correction")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "2",
                        "fresh operation dispatched once")
        self.pump_until(lambda: completed_tab_releases() >= 2,
                        "second original Tab release frame delivered")
        self.pump_until(next_editor.has_focus, "second Tab destination focus")
        self.assertEqual(self.output_count(KEY_TAB, 1), 2)
        self.assertEqual(self.output_count(KEY_TAB, 0), 2)
        self.assertEqual(completed_tab_releases(), 2)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "repeated clipboard restoration")
        for code in (KEY_TAB, KEY_LEFTCTRL, KEY_RIGHTCTRL, KEY_LEFTSHIFT,
                     KEY_RIGHTSHIFT, KEY_LEFTALT, KEY_RIGHTALT,
                     KEY_LEFTMETA, KEY_RIGHTMETA):
            self.assertFalse(self.key_is_down(code), f"released key {code}")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "а",
                        "next physical key reaches the destination in RU")
        self.assertEqual(self.entry.get_text(), "привет")

    def test_auto_tab_incomplete_following_frame_reports_eof(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_TAB)
        self.harness.send_events([(EV_KEY, KEY_LEFT, 1)])
        assert self.harness.process.stdin is not None
        self.harness.process.stdin.close()
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "incomplete following frame reports EOF")
        self.assertEqual(self.harness.process.returncode, 3,
                         self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)

    def test_auto_tab_active_incomplete_frame_eof_exits(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        started, baseline = self.begin_blocked_tab_input([(EV_SYN, SYN_REPORT, 0)])
        try:
            self.harness.send_events([(EV_KEY, KEY_LEFT, 1)])
            assert self.harness.process.stdin is not None
            self.harness.process.stdin.close()
            self.pump_until(lambda: self.harness.process.poll() is not None,
                            "busy incomplete frame EOF exits", timeout=3.0)
            self.assertEqual(self.harness.process.returncode, 3,
                             self.harness.diagnostic())
            self.assertIn("stdin closed with an incomplete input frame",
                          self.harness.diagnostic())
            self.pump_until(lambda: self.output_count(KEY_LEFT, 1) == 1,
                            "accepted incomplete key reaches native output")
            delivered = [(kind, code, value) for _, kind, code, value
                         in self.harness.relay.snapshot()[baseline:]]
            self.assertEqual(delivered,
                             [(EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
                              (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0),
                              (EV_SYN, SYN_REPORT, 0), (EV_KEY, KEY_LEFT, 1)],
                             self.harness.diagnostic())
            tab_times = [at for at, kind, code, _ in self.harness.relay.snapshot()
                         if kind == EV_KEY and code == KEY_TAB]
            self.assertLessEqual(max(tab_times) - started, 1.0,
                                 self.harness.diagnostic())
            self.assertEqual(self.entry.get_text(), "ghbdtn", self.harness.diagnostic())
            self.assertNotIn("r37_tab_edit status=2", self.harness.diagnostic())
            self.assertEqual(self.output_count(KEY_TAB, 1), 1)
            self.assertEqual(self.output_count(KEY_TAB, 0), 1)
            self.assertEqual(self.output_count(KEY_LEFT, 1), 1)
            self.assertEqual(self.output_count(KEY_LEFT, 0), 0)
            self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD),
                             "startup clipboard baseline")
        finally:
            if self.real_layout_bridge is not None:
                self.real_layout_bridge.release_result_loss()
            else:
                self.layout_shortcut.permit_activation.set()

    def test_auto_tab_partial_following_event_reports_eof(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_TAB)
        assert self.harness.process.stdin is not None
        os.write(self.harness.process.stdin.fileno(), b"\0")
        self.harness.process.stdin.close()
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "partial following event reports EOF")
        self.assertEqual(self.harness.process.returncode, 3,
                         self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)

    def test_auto_tab_pre_ready_saturation_preserves_input(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        gtk_blocked = threading.Event()
        writer_done = threading.Event()
        writer_elapsed: list[float] = []
        cycles = 2200

        def block_gtk():
            gtk_blocked.set()
            time.sleep(1.3)
            return False

        def send_while_blocked():
            if not gtk_blocked.wait(timeout=2.0):
                return
            started = time.monotonic()
            events = [(EV_KEY, KEY_TAB, 1), (EV_SYN, SYN_REPORT, 0),
                      (EV_KEY, KEY_TAB, 0), (EV_SYN, SYN_REPORT, 0)]
            for _ in range(cycles):
                events.extend(((EV_KEY, KEY_LEFT, 1), (EV_SYN, SYN_REPORT, 0),
                               (EV_KEY, KEY_LEFT, 0), (EV_SYN, SYN_REPORT, 0)))
            self.harness.send_events(events)
            assert self.harness.process.stdin is not None
            self.harness.process.stdin.close()
            writer_elapsed.append(time.monotonic() - started)
            writer_done.set()

        writer = threading.Thread(target=send_while_blocked, daemon=True)
        writer.start()
        GLib.idle_add(block_gtk)
        self.pump_until(writer_done.is_set, "pre-READY upstream writer drains",
                        timeout=5.0)
        self.pump_until(lambda: self.output_count(KEY_LEFT, 0) == cycles,
                        "all pre-READY accepted releases delivered", timeout=8.0)
        self.pump_until(lambda: self.harness.process.poll() is not None,
                        "complete pre-READY stream exits")
        self.assertEqual(self.harness.process.returncode, 0,
                         self.harness.diagnostic())
        self.assertEqual(self.entry.get_text(), "ghbdtn",
                         self.harness.diagnostic())
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.assertEqual(self.output_count(KEY_TAB, 0), 1)
        self.assertEqual(self.output_count(KEY_LEFT, 1), cycles)
        self.assertLess(writer_elapsed[0], 0.7,
                        "capacity fallback should not wait for the blocked editor")
        self.assertIn("r37_tab_fallback deadline_or_capacity",
                      self.harness.diagnostic())
        self.assertNotIn("r38_tab_quiescent", self.harness.diagnostic())
        writer.join(timeout=1.0)

    def test_auto_entry_tab_reverse_ru_to_en(self) -> None:
        self.prepare_word_editor()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        next_editor = Gtk.TextView()
        self.window.remove(self.entry)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(next_editor, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.wait_source_entry("source Entry focus")
        self.set_desktop_layout(1)
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "руддщ", "RU wrong-layout source")
        self.harness.send_key(KEY_TAB)
        self.pump_until(next_editor.has_focus, "original Tab focus transfer")
        self.assertEqual(self.entry.get_text(), "hello", self.harness.diagnostic())
        self.harness.type_word("f")
        document = next_editor.get_buffer()
        self.pump_until(lambda: document.get_text(*document.get_bounds(), True) == "f",
                        "first key in corrected English layout")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original Tab release")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "reverse Entry clipboard restoration")

    def test_auto_textview_tab_reverse_ru_to_en(self) -> None:
        self.prepare_word_editor()
        self.window.remove(self.entry)
        editor = Gtk.TextView()
        self.window.add(editor)
        self.window.show_all()
        editor.grab_focus()
        self.wait_source_entry("TextView focus", widget=editor)
        document = editor.get_buffer()

        def visible_text():
            return document.get_text(*document.get_bounds(), True)

        self.set_desktop_layout(1)
        self.harness.type_word("hello")
        self.pump_until(lambda: visible_text() == "руддщ", "RU wrong-layout source")
        self.harness.send_key(KEY_TAB)
        self.pump_until(lambda: visible_text() == "hello\t",
                        "TextView correction and literal Tab")
        self.assertEqual(self.output_count(KEY_TAB, 1), 1)
        self.pump_until(lambda: self.output_count(KEY_TAB, 0) == 1,
                        "original TextView Tab release")
        self.harness.type_word("f")
        self.pump_until(lambda: visible_text() == "hello\tf",
                        "first key in corrected English layout")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "reverse TextView clipboard restoration")

    def send_text_batch(self, text: str) -> None:
        events = []
        for character in text:
            code = KEY_SPACE if character == " " else LETTER_CODES[character]
            events.extend([(EV_KEY, code, 1), (EV_SYN, SYN_REPORT, 0),
                           (EV_KEY, code, 0), (EV_SYN, SYN_REPORT, 0)])
        self.harness.send_events(events)

    def test_auto_correction_preserves_younger_unfinished_word(self) -> None:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn hel")
        self.pump_until(lambda: self.entry.get_text() == "привет hel", "older correction preserves unfinished English tail")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привет helа", "new input follows corrected layout")

    def test_mixed_history_common_symbols_do_not_oscillate_layout(self) -> None:
        self.prepare_word_editor()
        activations = self.desktop_activation_count()
        clipboard_owner = self.selection_owner("CLIPBOARD")
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.send_text_batch("ghbdtn foo bar")
        self.pump_until(lambda: self.entry.get_text() == "привет foo bar",
                        "mixed-layout history correction")
        self.wait_word_dispatches(1, "mixed history completes once under native desktop authority")
        # RU prefix and EN suffix need two real hops; common spaces inherit
        # the preceding group instead of causing additional transitions.
        self.assertEqual(self.desktop_activation_count(), activations + 2)
        self.assertEqual(self.entry.get_position(), len("привет foo bar"))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.desktop_source_role(), 0)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.type_word("a")
        self.pump_until(lambda: self.entry.get_text() == "привет foo bara",
                        "next physical key follows final EN source")
        self.pump_for(0.08)
        self.assertEqual(self.desktop_activation_count(), activations + 2,
                         "no late layout hop after completion")
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)

    def test_auto_history_preserves_words_observed_in_different_layouts(self) -> None:
        self.assert_auto_history_preserves_words_observed_in_different_layouts()

    def test_auto_history_waits_for_slow_gtk_replacement(self) -> None:
        self.assert_auto_history_preserves_words_observed_in_different_layouts(slow_replacement=True)

    def assert_auto_history_preserves_words_observed_in_different_layouts(self, slow_replacement=False) -> None:
        self.prepare_word_editor()
        stalled_selections = []
        if slow_replacement:
            def stall_first_replacement(entry, event):
                bounds = entry.get_selection_bounds()
                if event.keyval == Gdk.KEY_Cyrillic_pe and bounds and not stalled_selections:
                    stalled_selections.append(entry.get_chars(*bounds))
                    time.sleep(0.08)
                return False

            handler = self.entry.connect("key-press-event", stall_first_replacement)
            self.addCleanup(self.entry.disconnect, handler)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn",
                        "first physical word delivered before boundary probe")
        ready, release = self.arm_keyboard_observation(hold=True)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: ready.exists()
            and (marker := ready.read_text()).endswith("\n")
            and marker.strip().isdecimal(),
            "complete identity of the held keyboard reply",
        )
        held_request = int(ready.read_text())
        self.assertGreater(held_request, 0, "held reply belongs to a keyboard worker")
        self.pump_until(
            lambda: f"[punto-e2e] automatic_boundary id={held_request}\n"
            in self.harness.diagnostic(),
            "held reply matches the actual automatic boundary request",
        )
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ",
                        "first physical word delivered before layout change")
        self.set_desktop_layout(1)
        self.send_text_batch("world ")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn цщкдв ", "second physical word in Russian layout")
        release.touch(mode=0o600)
        self.pump_until(
            lambda: f"[punto-e2e] keyboard_completed id={held_request} group=0 "
            in self.harness.diagnostic(),
            "the same boundary reply completed after release",
        )
        if slow_replacement:
            self.pump_until(lambda: bool(stalled_selections), "GTK receives first replacement with suffix selected")
            self.assertEqual(stalled_selections, ["ghbdtn цщкдв "])
        self.pump_until(lambda: self.entry.get_text() == "привет world ", "ordered corrections preserve each word source layout")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "привет world f", "last correction sets English layout")

    def test_variable_length_typo_preserves_younger_word_and_undo(self) -> None:
        self.prepare_word_editor()
        config = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
        original = config.read_text(encoding="utf-8")
        self.addCleanup(config.write_text, original, encoding="utf-8")
        config.write_text(original.replace("typo_correction_enabled: false",
                                           "typo_correction_enabled: true"), encoding="utf-8")
        before = int(self.stats_fields()[1]["config_generation"])
        self.assertEqual(ipc_request(b"RELOAD\n"), b"OK Scheduled\n")
        self.pump_until(lambda: int(self.stats_fields()[1]["config_generation"]) > before
                        and self.stats_fields()[1]["config_pending"] == "0", "typo config committed")
        self.send_text_batch("helllo world ")
        self.pump_until(lambda: self.entry.get_text() == "hello world ", "variable length typo correction preserves younger word")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "helllo world ", "undo restores original lengths and tail")

    def test_explicit_learning_survives_restart(self) -> None:
        self.assert_automatic_undo_learning("ghbdtn", "привет")

    def test_explicit_learning_punctuation_key_survives_restart(self) -> None:
        from unittest.mock import patch

        with patch.dict(LETTER_CODES, {";": 39}):
            self.assert_automatic_undo_learning(";tcn", "жест")

    def prepare_keyboard_punctuation_word(self, source: str = ";tcn") -> int:
        from unittest.mock import patch

        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        with patch.dict(LETTER_CODES, {";": 39}):
            self.send_text_batch(source)
        self.pump_until(lambda: self.entry.get_text() == source,
                        "physical keyboard-mapped punctuation prefix")
        return self.harness.process.pid

    def test_manual_word_layout_includes_proven_keyboard_punctuation_prefix(self) -> None:
        daemon_pid = self.prepare_keyboard_punctuation_word()
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "жест",
                        "two proven native units include the punctuation key")
        self.assertEqual(self.entry.get_position(), 4)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "жеста", "next key uses RU after prefix correction")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def test_manual_word_layout_includes_multiple_proven_prefix_keys_after_word(self) -> None:
        daemon_pid = self.prepare_keyboard_punctuation_word("hello ;;tcn ")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "hello жжест ",
                        "bounded prefix steps include both keys without selecting the previous word")
        self.assertEqual(self.entry.get_position(), len("hello жжест "))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "hello жжест а", "next key after multiple prefix steps")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def assert_keyboard_prefix_refusal_recovers(self, mode: str, prefix: str = ";") -> None:
        daemon_pid = self.prepare_keyboard_punctuation_word(prefix + "tcn")
        text = "before " + prefix + "tcn"
        self.entry.set_text(text)
        self.entry.set_position(-1)
        native_units = []
        native_controls = []
        late_selection = []
        allow_late = False
        late_timer = [None]

        def native_left(_editor, event):
            modifiers = Gdk.ModifierType.SHIFT_MASK
            if event.keyval != Gdk.KEY_Left or event.state & modifiers != modifiers:
                return False
            native_units.append(self.entry.get_chars(*self.entry.get_selection_bounds())
                                if self.entry.get_selection_bounds() else "")
            native_controls.append(bool(event.state & Gdk.ModifierType.CONTROL_MASK))
            if len(native_units) != 2:
                return False
            if mode == "foreign":
                self.entry.select_region(0, 2)
            elif mode == "timeout":
                def deliver_late_range():
                    if not allow_late:
                        return True
                    self.entry.select_region(7, len(text))
                    late_selection.append(True)
                    late_timer[0] = None
                    return False
                late_timer[0] = GLib.timeout_add(10, deliver_late_range)
            return True

        handler = self.entry.connect("key-press-event", native_left)
        self.addCleanup(self.entry.disconnect, handler)
        self.addCleanup(lambda: GLib.source_remove(late_timer[0]) if late_timer[0] is not None else None)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        activations = self.desktop_activation_count()
        started = time.monotonic()
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "bounded prefix refusal")
        self.assertEqual(len(native_units), 2, "one initial unit and one bounded prefix probe")
        self.assertEqual(native_controls, [True, False], "prefix selection is one character, not another word unit")
        self.assertEqual(native_units[1], "tcn", "first native unit matches the hinted suffix")
        self.assertEqual(self.entry.get_text(), text)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_activation_count(), activations)
        if mode == "foreign":
            self.assertEqual(self.entry.get_selection_bounds(), (0, 2))
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "be")
        else:
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.assertEqual(self.entry.get_position(), len(text))
        if mode == "timeout":
            self.assertGreaterEqual(time.monotonic() - started, .3)
            allow_late = True
            self.pump_until(lambda: bool(late_selection), "late native selection arrives after refusal")
            self.pump_for(.05)
            self.assertEqual(len(native_units), 2, "late selection cannot queue the remaining prefix step")
            self.assertEqual(self.entry.get_selection_bounds(), (7, len(text)))
            self.assertEqual(self.entry.get_text(), text)
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.entry.set_text("before ghbdtn after")
        self.entry.select_region(7, 13)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "fresh user range after prefix refusal")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "before привет after",
                        "fresh selection succeeds after refused prefix without restart")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 13)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before привета after",
                        "next key preserves prefix and suffix after recovery")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_manual_word_layout_uses_native_boundary_after_stale_prefix_hint(self) -> None:
        daemon_pid = self.prepare_keyboard_punctuation_word()
        daemon_start = process_start_time(daemon_pid)
        self.entry.set_text("before tcn")
        self.entry.set_position(-1)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "before ест",
                        "actual whitespace token overrides the stale punctuation-prefix hint")
        self.wait_word_dispatches(1, "native token dispatches once without adding the stale prefix")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), len("before ест"))
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before еста",
                        "next glyph preserves the untouched native prefix")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_keyboard_prefix_unchanged_native_range_refuses_and_recovers(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("unchanged")

    def test_keyboard_prefix_new_user_range_is_not_collapsed(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("foreign")

    def test_keyboard_prefix_late_native_range_cannot_resume_old_mutation(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("timeout")

    def test_multiple_keyboard_prefix_stops_before_new_user_range_is_changed(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("foreign", ";;")

    def test_multiple_keyboard_prefix_stops_when_first_step_does_not_grow(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("unchanged", ";;")

    def test_multiple_keyboard_prefix_late_first_step_cannot_queue_remaining_step(self) -> None:
        self.assert_keyboard_prefix_refusal_recovers("timeout", ";;")

    def test_current_word_foreign_duplicate_revokes_late_boundary_range(self) -> None:
        daemon_pid = self.prepare_keyboard_punctuation_word()
        text = ";tcn before ;tcn"
        self.entry.set_text(text)
        self.entry.set_position(-1)
        native_units = []
        late_range = []
        timer = [None]
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        diagnostic_start = len(self.harness.diagnostic())
        activations = self.desktop_activation_count()

        def restore_after_native_foreign_observation():
            diagnostic = self.harness.diagnostic()[diagnostic_start:]
            if "start=0 end=4 chars=4 hash_match=1" not in diagnostic:
                return True
            late_range.append(self.entry.get_selection_bounds())
            self.entry.select_region(len(text) - 4, len(text))
            timer[0] = None
            return False

        def native_left(_editor, event):
            if (event.keyval != Gdk.KEY_Left or
                    not event.state & Gdk.ModifierType.SHIFT_MASK):
                return False
            native_units.append(bool(event.state & Gdk.ModifierType.CONTROL_MASK))
            if len(native_units) != 2:
                return False
            self.entry.select_region(0, 4)
            timer[0] = GLib.timeout_add(1, restore_after_native_foreign_observation)
            return True

        handler = self.entry.connect("key-press-event", native_left)
        self.addCleanup(self.entry.disconnect, handler)
        self.addCleanup(lambda: GLib.source_remove(timer[0]) if timer[0] is not None else None)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: bool(late_range), "old planned range arrives after observed foreign duplicate")
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") > attempts, "foreign native range permanently revokes preparation")
        self.pump_for(.1)
        self.assertEqual(late_range, [(0, 4)], "foreign native range is preserved before late publication")
        self.assertEqual(native_units, [True, False], "revoked operation queues no additional selection step")
        self.assertEqual(self.entry.get_text(), text)
        self.assertEqual(self.entry.get_selection_bounds(), (len(text) - 4, len(text)))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.desktop_activation_count(), activations)
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.entry.set_text("before ghbdtn after")
        self.entry.select_region(7, 13)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "ghbdtn",
                        "fresh explicit selection after revoked boundary operation")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: self.entry.get_text() == "before привет after",
                        "fresh operation recovers without restarting after foreign duplicate")
        self.wait_word_dispatches(1, "fresh range dispatched independently of revoked operation")
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "before привета after", "next glyph after foreign-range recovery")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_clear_exclusions_restores_automatic_correction(self) -> None:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ",
                        "automatic correction before learning reset")
        self.send_explicit_learning_gesture()
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ",
                        "undo records learned exclusion")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.pump_until(lambda: exclusions.exists() and "ghbdtn\n" in exclusions.read_text(),
                        "learned exclusion persisted before reset")
        daemon_epoch = self.stats_fields()[1]["daemon_epoch"]
        response = ipc_request(b"CLEAR_EXCLUSIONS\n")
        self.assertRegex(
            response,
            rb"^OK EXCLUSIONS SCHEDULED [1-9][0-9]* [1-9][0-9]*\n$",
        )
        self.assertEqual(response.decode("ascii").split()[3], daemon_epoch)
        self.pump_until(lambda: not exclusions.exists() or not exclusions.read_text(),
                        "cleared exclusion store persisted")
        self.harness.send_key(KEY_LEFT)
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
            "previous correction selection released after learning reset",
        )
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ",
                        "automatic correction restored after learning reset")

    def assert_automatic_undo_learning(self, source: str, corrected: str) -> None:
        self.prepare_word_editor()
        self.send_text_batch(source + " ")
        self.pump_until(lambda: self.entry.get_text() == corrected + " ", "automatic correction before learning")
        self.send_explicit_learning_gesture()
        self.pump_until(lambda: self.entry.get_text() == source + " ", "undo restores automatic correction")
        self.send_text_batch(source + " ")
        self.pump_until(lambda: self.stats_fields()[1]["analyzed"] == "2", "repeated word analyzed")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), source + " " + source + " ")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.pump_until(lambda: exclusions.exists() and source + "\n" in exclusions.read_text(),
                        "learned exclusion persisted")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == source + " " + corrected + " ", "manual correction remains available for learned exclusion")
        self.assertEqual(self.entry.get_position(), len(source + " " + corrected + " "))
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == source + " " + corrected + " а",
                        "manual correction of learned exclusion establishes next RU key")
        self.harness.stop()
        self.entry.set_text("")
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.harness = EventLoopHarness(DRIVER, self.x11.display)
        self.addCleanup(self.harness.stop)
        self.harness.wait_ready(self.pump_once)
        self.prepare_word_editor()
        self.send_text_batch(source + " ")
        self.pump_until(lambda: self.stats_fields()[1]["analyzed"] == "1", "word analyzed after restart")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), source + " ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def assert_backspace_learning(self, intervening_key: bool) -> None:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "automatic correction before backspaces")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1", "automatic dispatch recorded")
        generation = self.stats_fields()[1]["learning_generation"]
        if intervening_key:
            self.harness.type_word("f")
            self.pump_until(lambda: self.entry.get_text() == "привет а", "intervening ordinary input")
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        remaining = "приве" if intervening_key else "прив"
        self.pump_until(lambda: self.entry.get_text() == remaining, "three real backspaces delivered")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 3)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 3)
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.wait_event_loop_idle("ordinary Backspaces completed")
        self.assertEqual(self.stats_fields()[1]["exclusions"], "0")
        self.assertEqual(self.stats_fields()[1]["learning_generation"], generation)
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text())
        self.harness.send_key(KEY_LEFT)
        self.pump_until(lambda: self.output_count(KEY_LEFT, 0) == 1, "navigation resets old word tracking")
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "ordinary deletion never excludes the next word")
        self.wait_word_dispatches(2, "fresh automatic correction after ordinary deletion")
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text())

    def test_three_backspaces_do_not_learn_automatic_correction(self) -> None:
        self.assert_backspace_learning(intervening_key=False)

    def test_ordinary_key_before_backspaces_does_not_learn(self) -> None:
        self.assert_backspace_learning(intervening_key=True)

    def prepare_explicit_learning_candidate(self) -> str:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "automatic learning candidate")
        self.wait_word_dispatches(1, "automatic candidate dispatched")
        return self.stats_fields()[1]["learning_generation"]

    def assert_no_exclusion_learning(self, generation: str) -> None:
        self.wait_event_loop_idle("learning input processed")
        fields = self.stats_fields()[1]
        self.assertEqual(fields["exclusions"], "0")
        self.assertEqual(fields["learning_generation"], generation)
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text())

    def test_ctrl_z_undo_does_not_learn_automatic_correction(self) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "ordinary Ctrl+Z restores source")
        self.wait_word_dispatches(2, "ordinary inverse dispatched")
        self.assert_no_exclusion_learning(generation)
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn привет ", "ordinary undo does not suppress AUTO")
        self.wait_word_dispatches(3, "AUTO remains available after ordinary undo")

    def assert_explicit_learning_gesture_restores_and_learns_once(
            self, ctrl=KEY_LEFTCTRL, shift=KEY_LEFTSHIFT) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.send_explicit_learning_gesture(ctrl, shift)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "explicit gesture restores exact source")
        self.wait_word_dispatches(2, "explicit inverse completed before learning")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.pump_until(lambda: exclusions.exists() and exclusions.read_text() == "ghbdtn\n",
                        "explicit learning durably stored once")
        learned = self.stats_fields()[1]
        self.assertEqual(learned["learning_generation"], str(int(generation) + 1))
        self.assertEqual(learned["exclusions"], "1")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 0)
        self.send_explicit_learning_gesture(ctrl, shift)
        self.wait_event_loop_idle("duplicate gesture processed")
        self.assertEqual(self.stats_fields()[1]["learning_generation"], learned["learning_generation"])
        self.assertEqual(exclusions.read_text(), "ghbdtn\n")
        for key in (KEY_BACKSPACE, KEY_LEFTCTRL, KEY_RIGHTCTRL, KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_explicit_learning_gesture_restores_and_learns_once(self) -> None:
        self.assert_explicit_learning_gesture_restores_and_learns_once()

    def test_explicit_learning_left_control_right_shift_learns_once(self) -> None:
        self.assert_explicit_learning_gesture_restores_and_learns_once(KEY_LEFTCTRL, KEY_RIGHTSHIFT)

    def test_explicit_learning_right_control_left_shift_learns_once(self) -> None:
        self.assert_explicit_learning_gesture_restores_and_learns_once(KEY_RIGHTCTRL, KEY_LEFTSHIFT)

    def test_explicit_learning_right_control_right_shift_learns_once(self) -> None:
        self.assert_explicit_learning_gesture_restores_and_learns_once(KEY_RIGHTCTRL, KEY_RIGHTSHIFT)

    def test_explicit_learning_single_press_repeat_does_not_learn(self) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 2), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 2), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.entry.get_text(), "привет ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 2), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 0)

    def test_explicit_learning_modifier_release_absorbs_backspace_tail(self) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 2), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.entry.get_text(), "привет ")
        for value in (0, 1, 2):
            self.assertEqual(self.output_count(KEY_BACKSPACE, value), 0)
        for key in (KEY_BACKSPACE, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_explicit_learning_wrong_modifiers_do_not_learn(self) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.send_chord((KEY_LEFTCTRL,), KEY_BACKSPACE)
        self.send_chord((KEY_LEFTCTRL,), KEY_BACKSPACE)
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 2)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 2)

    def test_explicit_learning_expired_candidate_does_not_learn(self) -> None:
        self.prepare_explicit_learning_candidate()
        self.pump_for(2.6)
        generation = self.stats_fields()[1]["learning_generation"]
        self.send_explicit_learning_gesture()
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_explicit_learning_expiry_between_presses_never_deletes(self) -> None:
        generation = self.prepare_explicit_learning_candidate()
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.assert_no_exclusion_learning(generation)
        self.pump_for(2.6)
        generation = self.stats_fields()[1]["learning_generation"]
        self.harness.send_events([
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.entry.get_text(), "привет ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE, 0), 0)
        for key in (KEY_BACKSPACE, KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_explicit_learning_manual_correction_does_not_learn(self) -> None:
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "manual source")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.entry.get_text() == "привет", "manual correction")
        self.wait_word_dispatches(1, "manual correction dispatched")
        generation = self.stats_fields()[1]["learning_generation"]
        self.send_explicit_learning_gesture()
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_explicit_learning_without_correction_does_not_learn(self) -> None:
        self.prepare_word_editor()
        generation = self.stats_fields()[1]["learning_generation"]
        self.send_explicit_learning_gesture()
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")

    def test_explicit_learning_focus_change_does_not_learn(self) -> None:
        self.prepare_word_editor()
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="привет ")
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "learning source field focus")
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "source correction before field drift")
        self.wait_word_dispatches(1, "source correction dispatched")
        generation = self.stats_fields()[1]["learning_generation"]
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.wait_event_loop_idle("first gesture press processed")
        self.assert_no_exclusion_learning(generation)
        other.grab_focus()
        self.pump_until(other.has_focus, "identical second field takes focus")
        self.harness.send_events([
            (EV_KEY, KEY_BACKSPACE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_BACKSPACE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.assert_no_exclusion_learning(generation)
        self.assertEqual(self.entry.get_text(), "привет ")
        self.assertEqual(other.get_text(), "привет ")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0)

    def assert_failed_undo_does_not_learn(self, failure: str, explicit: bool = False) -> None:
        self.prepare_word_editor()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "automatic correction before reserved undo")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1", "automatic correction recorded")
        # Keep the caret fixed so the prepared case reaches the text mismatch.
        self.entry.set_text("another")
        self.entry.set_position(-1)
        if failure == "rejected":
            # A layout mismatch alone permits native undo in the same editor.
            self.window.remove(self.entry)
            self.entry.destroy()
            self.entry = Gtk.Entry()
            self.entry.connect("key-press-event", self._record_key, "press")
            self.entry.connect("key-release-event", self._record_key, "release")
            self.entry.set_text("another")
            self.entry.set_position(-1)
            self.window.add(self.entry)
            self.entry.show()
            self.entry.grab_focus()
            self.pump_until(self.entry.has_focus, "new editor rejects old undo authority")
            self.entry.set_position(-1)
            self.assertEqual(self.entry.get_selection_bounds(), ())
            self.lock_keyboard_group(0)
        if failure == "cancelled":
            ready, release = self.arm_keyboard_observation(hold=True)
        if explicit:
            self.send_explicit_learning_gesture()
        else:
            self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        if failure == "cancelled":
            self.pump_until(ready.exists, "reserved undo keyboard reply held")
        else:
            status = 0 if failure == "rejected" else 1
            self.pump_until(lambda: f"Word edit dispatch status={status}" in self.harness.diagnostic(),
                            "reserved undo rejected without successful restoration")
        self.assertEqual(self.entry.get_text(), "another")
        self.assertEqual(self.output_count(KEY_Z, 1), 0, "original Ctrl+Z was reserved, not passed through")
        if explicit:
            self.assertEqual(self.output_count(KEY_BACKSPACE, 1), 0, "failed explicit inverse never falls back to native deletion")
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == "anot", "backspaces edit unrelated text", timeout=0.5)
        if failure == "cancelled":
            release.touch(mode=0o600)
            self.pump_until(lambda: not release.exists(), "cancelled undo reply delivered")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.harness.send_key(KEY_LEFT)
        self.pump_until(lambda: self.output_count(KEY_LEFT, 0) == 1, "old word tracking reset")
        self.entry.set_text("")
        self.entry.set_position(0)
        self.set_desktop_layout(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.send_text_batch("ghbdtn ")
        self.pump_until(lambda: self.entry.get_text() == "привет ", "failed undo must not teach an exclusion")
        exclusions = pathlib.Path("/etc/punto/undo_exclusions.txt")
        self.assertFalse(exclusions.exists() and "ghbdtn\n" in exclusions.read_text())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")

    def test_prepared_undo_failure_does_not_learn_from_backspaces(self) -> None:
        self.assert_failed_undo_does_not_learn("prepared")

    def test_rejected_undo_does_not_learn_from_backspaces(self) -> None:
        self.assert_failed_undo_does_not_learn("rejected")

    def test_cancelled_undo_observation_does_not_learn_from_backspaces(self) -> None:
        self.assert_failed_undo_does_not_learn("cancelled")

    def test_explicit_learning_failed_inverse_does_not_learn(self) -> None:
        self.assert_failed_undo_does_not_learn("prepared", explicit=True)

    def test_combined_fix_preserves_trailing_punctuation(self) -> None:
        self.prepare_word_editor()
        config = pathlib.Path("/tmp/punto-home/.config/punto/config.yaml")
        original = config.read_text(encoding="utf-8")
        self.addCleanup(config.write_text, original, encoding="utf-8")
        config.write_text(
            original.replace("sticky_shift_correction_enabled: false",
                             "sticky_shift_correction_enabled: true"),
            encoding="utf-8",
        )
        _, before = self.stats_fields()
        self.assertEqual(ipc_request(b"RELOAD\n"), b"OK Scheduled\n")

        def committed() -> bool:
            fields = self.stats_fields()[1]
            return (
                int(fields["config_generation"]) > int(before["config_generation"])
                and fields["config_pending"] == "0"
                and fields["config_result"] == "ok"
            )

        self.pump_until(
            committed,
            "case correction config commit",
        )
        self.harness.type_word("GHbdtn")
        self.harness.send_key(KEY_DOT)
        self.pump_until(lambda: self.entry.get_text() == "GHbdtn.", "original word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "Приветю ", "combined correction retains the ending key"
        )

    def test_later_input_cancels_pending_word_hotkey(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "original word")
        self.harness.send_events([
            (EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, LETTER_CODES["a"], 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, LETTER_CODES["a"], 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "helloa", "newer input")
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "helloa")

    def test_word_hotkey_waits_for_ordinary_key_release(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hell")
        self.harness.send_events([
            (EV_KEY, LETTER_CODES["o"], 1), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "hello", "held final key")
        self.harness.hotkey(KEY_LEFTCTRL, repeat=False)
        self.pump_for(0.1)
        self.assertEqual(self.entry.get_text(), "hello")
        self.harness.send_events([
            (EV_KEY, LETTER_CODES["o"], 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "HELLO", "final key release")

    def test_modifier_press_cancels_pending_auto_correction(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("ghbdtn")
        self.harness.send_events([
            (EV_KEY, KEY_SPACE, 1), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "held delimiter")
        self.pump_until(
            lambda: self.stats_fields()[1]["need_switch"] == "1", "auto decision"
        )
        self.harness.send_events([
            (EV_KEY, KEY_LEFTCTRL, 1), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTCTRL, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_SPACE, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())

    def test_disable_cancels_pending_auto_correction(self) -> None:
        self.prepare_word_editor()
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "initial config commit",
        )
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_events(
            [(EV_KEY, KEY_SPACE, 1), (EV_SYN, SYN_REPORT, 0)]
        )
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "held space")
        self.pump_until(
            lambda: int(self.stats_fields()[1]["need_switch"]) >= 1,
            "pending automatic correction",
        )
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.send_events(
            [(EV_KEY, KEY_SPACE, 0), (EV_SYN, SYN_REPORT, 0)]
        )
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertNotIn("Word edit dispatch status=", self.harness.diagnostic())

    def test_auto_toggle_controls_real_text_without_changing_config(self) -> None:
        self.prepare_word_editor()
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "initial config commit",
        )
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn ", "disabled auto")
        self.pump_for(0.2)
        self.assertEqual(self.entry.get_text(), "ghbdtn ")
        self.assertEqual(self.stats_fields()[1]["configured_enabled"], "1")
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        self.harness.type_word("ghbdtn")
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn ghbdtn", "second source word"
        )
        self.harness.send_key(KEY_SPACE)
        self.pump_until(
            lambda: self.entry.get_text() == "ghbdtn привет ", "enabled auto"
        )
        fields = self.stats_fields()[1]
        self.assertEqual(fields["enabled"], "1")
        self.assertEqual(fields["text_mutation"], "x11")
        self.assertEqual(fields["word_dispatches"], "1")

    def test_manual_word_edit_remains_available_when_auto_disabled(self) -> None:
        self.prepare_word_editor()
        self.pump_until(
            lambda: self.stats_fields()[1]["config_pending"] == "0",
            "initial config commit",
        )
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "source word")
        self.harness.hotkey(KEY_LEFTCTRL, repeat=False)
        self.pump_until(lambda: self.entry.get_text() == "HellO", "manual case edit")
        self.assertEqual(ipc_request(b"GET_STATUS\n"), b"OK DISABLED\n")

    def test_word_editor_rejects_unsupported_keyboard_map(self) -> None:
        self.prepare_word_editor()
        self.harness.type_word("hello")
        self.pump_until(lambda: self.entry.get_text() == "hello", "original word")
        subprocess.run(
            ["setxkbmap", "-display", self.x11.display, "-layout", "de,ru"],
            check=True, timeout=3,
        )
        self.harness.hotkey(KEY_LEFTCTRL, repeat=False)
        self.pump_until(
            lambda: "Word edit dispatch status=0" in self.harness.diagnostic(),
            "unsupported map rejection",
        )
        self.assertEqual(self.entry.get_text(), "hello")
        self.assertEqual(self.entry.get_selection_bounds(), ())

    def test_gui_word_case_does_not_require_terminal_insert_binding(self) -> None:
        self.prepare_word_editor()
        subprocess.run(["xmodmap", "-display", self.x11.display,
                        "-e", "keycode 118 = F12 F12 F12 F12"],
                       check=True, timeout=3)
        self.harness.type_word("hELLo")
        self.pump_until(lambda: self.entry.get_text() == "hELLo", "GUI source with remapped Insert")
        self.harness.hotkey(KEY_LEFTCTRL, repeat=False)
        self.pump_until(lambda: self.entry.get_text() == "HellO",
                        "GUI case editing ignores the unused terminal paste key")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_stale_word_gui_hotkey_does_not_select_or_mutate(self) -> None:
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "abort clipboard sentinel")
        self.set_selection(Gdk.SELECTION_PRIMARY, "abort primary sentinel")
        self.harness.type_word("abc")
        self.pump_until(lambda: self.entry.get_text() == "abc", "tracked source word")
        self.entry.set_text("xyz")
        self.entry.set_position(3)
        before = self.harness.relay.snapshot()

        self.harness.hotkey(KEY_LEFTCTRL, repeat=True)
        self.wait_event_loop_idle("stale GUI word pre-dispatch skip")

        self.assertEqual(self.entry.get_text(), "xyz")
        self.assertEqual(self.entry.get_position(), 3)
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_PRIMARY), "abort primary sentinel"
        )
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "abort clipboard sentinel",
        )
        mutating_codes = {
            KEY_C,
            KEY_V,
            KEY_LEFT,
            KEY_RIGHT,
            KEY_BACKSPACE,
            KEY_PAUSE,
        }
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code in mutating_codes
                for _, event_type, event_code, _ in self.harness.relay.snapshot()[
                    len(before) :
                ]
            )
        )

    def prepare_vte_line_editor(self, selected_source: str = "AbC", sibling=None):
        self.prepare_word_editor()
        self.window.destroy()
        self.window = Gtk.Window(title="punto-event-loop-vte-line-e2e")
        self.window.set_wmclass("gnome-terminal-server", "Gnome-terminal")
        self.window.set_default_size(640, 320)
        self.key_events.clear()
        self.window.connect("key-press-event", self._record_key, "press")
        self.window.connect("key-release-event", self._record_key, "release")
        terminal = Vte.Terminal()
        if sibling is None:
            self.window.add(terminal)
        else:
            panes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.window.add(panes)
            panes.pack_start(terminal, True, True, 0)
            panes.pack_start(sibling, True, True, 0)
        accelerator = Gtk.AccelGroup()
        self.window.add_accel_group(accelerator)

        def paste_clipboard(*_arguments):
            terminal.paste_clipboard()
            return True

        accelerator.connect(Gdk.KEY_v,
                            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK,
                            Gtk.AccelFlags.VISIBLE, paste_clipboard)
        self.window.show_all()
        temporary = tempfile.TemporaryDirectory(prefix="punto-vte-line-")
        self.addCleanup(temporary.cleanup)
        received = pathlib.Path(temporary.name) / "received"
        reader = (
            "import pathlib, sys\n"
            "destination = pathlib.Path(sys.argv[1])\n"
            "print(sys.argv[2], flush=True)\n"
            "print('scrollback sentinel', flush=True)\n"
            "for line in sys.stdin:\n"
            "    with destination.open('a', encoding='utf-8') as stream:\n"
            "        stream.write(line)\n"
            "        stream.flush()\n"
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            spawned, child_pid = terminal.spawn_sync(
                Vte.PtyFlags.DEFAULT, None,
                [sys.executable, "-c", reader, str(received), selected_source],
                ["PATH=/usr/bin:/bin", "LANG=C.UTF-8", "LC_ALL=C.UTF-8"],
                GLib.SpawnFlags.DEFAULT, None, None, None)
        self.assertTrue(spawned)
        self.assertGreater(child_pid, 1)

        def stop_reader():
            try:
                os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                try:
                    waited, _ = os.waitpid(child_pid, os.WNOHANG)
                except ChildProcessError:
                    return
                if waited == child_pid:
                    return
                self.pump_for(0.01)
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            try:
                os.waitpid(child_pid, 0)
            except ChildProcessError:
                pass

        self.addCleanup(stop_reader)
        terminal.grab_focus()
        self.pump_until(lambda: self.window.get_window().is_viewable(), "VTE window mapped")
        xid = self.window.get_window().get_xid()
        self.xdo("windowfocus", "--sync", str(xid))
        self.publish_active_window(xid)
        self.pump_until(lambda: "scrollback sentinel" in terminal.get_text_format(Vte.Format.TEXT),
                        "canonical PTY reader ready")
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        return terminal, received

    def select_vte_source_word(self, terminal, source: str, recent_clicks: int = 0,
                               *, row_text: str | None = None) -> None:
        pointer_events = []
        row = source if row_text is None else row_text

        def record_pointer(_widget, event):
            pointer_events.append((event.type, event.time, event.x, event.y,
                                   int(event.state), getattr(event, "button", None)))
            return False

        for event_name in ("button-press-event", "button-release-event", "motion-notify-event"):
            terminal.connect(event_name, record_pointer)
        self.pump_until(
            lambda: terminal.get_mapped() and terminal.get_realized()
            and terminal.get_char_width() > 0 and terminal.get_char_height() > 0
            and terminal.get_allocated_width() > (len(source) + 1) * terminal.get_char_width()
            and terminal.get_allocated_height() > terminal.get_char_height()
            and terminal.get_text_format(Vte.Format.TEXT).startswith(row + "\n"),
            "visible first-row VTE source and allocated character cells")
        origin = terminal.translate_coordinates(self.window, 0, 0)
        self.assertIsNotNone(origin)
        padding = terminal.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
        x = origin[0] + padding.left + 1
        y = origin[1] + padding.top + terminal.get_char_height() // 2
        xid = str(self.window.get_window().get_xid())
        deadline = time.monotonic() + EVENT_TIMEOUT

        def wait_receipt(predicate, description):
            self.pump_until(predicate, description, timeout=max(0.0, deadline - time.monotonic()))

        try:
            for _ in range(recent_clicks):
                try:
                    self.xdo("mousemove", "--window", xid, str(x), str(y), "mousedown", "1")
                    wait_receipt(lambda: any(event[0] == Gdk.EventType.BUTTON_PRESS and event[5] == 1
                                             for event in pointer_events), "VTE received prior click press")
                finally:
                    self.xdo("mouseup", "1")
                wait_receipt(lambda: any(event[0] == Gdk.EventType.BUTTON_RELEASE and event[5] == 1
                                         for event in pointer_events), "VTE received prior click release")
                pointer_events.clear()
            click_interval = terminal.get_settings().get_property("gtk-double-click-time") / 1000.0
            # GTK3 also recognizes triple clicks across twice this interval:
            # https://github.com/GNOME/gtk/blob/3.24.41/gdk/gdkevents.c#L2079
            single_click_at = time.monotonic() + 2 * click_interval + 0.001
            wait_receipt(lambda: time.monotonic() >= single_click_at,
                         "GTK double/triple-click recognition window elapsed")
            try:
                self.xdo("mousemove", "--window", xid, str(x), str(y), "mousedown", "1")
                wait_receipt(lambda: any(event[0] == Gdk.EventType.BUTTON_PRESS and event[5] == 1
                                         for event in pointer_events), "VTE received gesture button press")
                after_press = len(pointer_events)
                end_x = x + len(source) * terminal.get_char_width()
                self.xdo("mousemove", "--sync", "--window", xid, str(end_x), str(y))
                wait_receipt(lambda: any(
                    event[0] == Gdk.EventType.MOTION_NOTIFY
                    and event[4] & int(Gdk.ModifierType.BUTTON1_MASK)
                    and abs(event[2] - (end_x - origin[0])) <= 1
                    and abs(event[3] - (y - origin[1])) <= 1
                    for event in pointer_events[after_press:]), "VTE received held-button endpoint motion")
                after_motion = len(pointer_events)
            finally:
                self.xdo("mouseup", "1")
            wait_receipt(lambda: any(event[0] == Gdk.EventType.BUTTON_RELEASE and event[5] == 1
                                     for event in pointer_events[after_motion:]), "VTE received gesture release")
            self.assertFalse(any(event[0] in (Gdk.EventType.DOUBLE_BUTTON_PRESS,
                                              Gdk.EventType.TRIPLE_BUTTON_PRESS)
                                 for event in pointer_events), "drag must begin with a single click")
            wait_receipt(lambda: terminal.get_has_selection()
                         and self.selection_text(Gdk.SELECTION_PRIMARY) == source,
                         "real VTE drag selects exactly the source word")
        except AssertionError:
            print(f"VTE pointer diagnostic source={source!r} origin={origin!r} "
                  f"cell={terminal.get_char_width()}x{terminal.get_char_height()} "
                  f"selection={terminal.get_has_selection()} "
                  f"primary={self.selection_text(Gdk.SELECTION_PRIMARY)!r} "
                  f"events={pointer_events!r} text={terminal.get_text_format(Vte.Format.TEXT)!r}",
                  file=sys.stderr)
            raise

    def test_vte_reopens_word_after_deleting_spaces_and_editing_ending(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("left")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdx")
        self.harness.send_key(KEY_SPACE)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: "left ghbdx" in terminal.get_text_format(Vte.Format.TEXT),
                        "physical PTY input")
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("tn")
        self.pump_until(lambda: "left ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "edited ending in terminal")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "terminal whole-word conversion")
        self.assertFalse(received.exists(), "Punto must not submit a command")
        self.assertIn("left привет", terminal.get_text_format(Vte.Format.TEXT))
        self.harness.type_word("f")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "left привета\n".encode(),
                        "PTY receives exact prefix, complete correction and next glyph")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_vte_rewritten_word_never_erases_a_command_prefix(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("left")
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdx")
        self.harness.send_key(KEY_SPACE)
        text = lambda: terminal.get_text_format(Vte.Format.TEXT)
        self.pump_until(lambda: "left ghbdx " in text(), "physical word echoed")
        # A shell abbreviation redraws the command line after Space.
        terminal.feed(b"\r\x1b[Kleft x ")
        self.pump_until(lambda: "left x " in text(), "shorter shell echo")
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("tn")
        self.pump_until(lambda: "left tn" in text(), "physical suffix")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "terminal proof completed")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertIn("left tn", text())
        self.assertFalse(received.exists())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_vte_caps_at_enter_boundary_preserves_first_word(self) -> None:
        terminal, _ = self.prepare_vte_line_editor()
        self.keyboard_locks(2)
        self.harness.send_key(KEY_ENTER)
        self.harness.send_key(KEY_CAPSLOCK)
        self.pump_until(lambda: not self.keyboard_locks() & 2, "Caps Lock off")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "complete word at prompt")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "Caps Lock at a verified boundary")
        self.assertIn("привет", terminal.get_text_format(Vte.Format.TEXT))

    def test_vte_expanded_word_cannot_authorize_retyped_suffix(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("g")
        self.harness.send_key(KEY_SPACE)
        text = lambda: terminal.get_text_format(Vte.Format.TEXT)
        self.pump_until(lambda: "g " in text(), "one-letter abbreviation")
        terminal.feed(b"\r\x1b[Kgit ")
        self.pump_until(lambda: "git " in text(), "longer shell expansion")
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "gighbdtn" in text(), "suffix after expanded word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "no counted edit after exhausting the reopened history")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertIn("gighbdtn", text())
        self.assertEqual(self.keyboard_group(), 0)
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "fresh terminal word after shell expansion")
        self.assertIn("gighbdtn привет", text())

    def test_vte_reopened_suffix_exhaustion_preserves_unknown_prefix(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 0\n"), b"OK DISABLED\n")
        self.harness.type_word("start")
        self.harness.send_key(KEY_END)
        self.harness.type_word("x")
        self.harness.send_key(KEY_SPACE)
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.send_key(KEY_BACKSPACE)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "physical suffix after reopening then deleting a word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "manual action with unverified prefix")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertIn("ghbdtn", terminal.get_text_format(Vte.Format.TEXT))
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "a separator left in the field starts fresh history")

    def test_vte_enter_in_another_window_cannot_validate_a_suffix(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("start")
        self.harness.send_key(KEY_END)
        self.pump_until(lambda: "start" in terminal.get_text_format(Vte.Format.TEXT),
                        "first terminal contains a command prefix")
        other = Gtk.Window(title="punto-unrelated-window")
        self.addCleanup(other.destroy)
        entry = Gtk.Entry()
        other.add(entry)
        other.show_all()
        entry.grab_focus()
        self.pump_until(lambda: other.get_window().is_viewable(), "second window mapped")
        for window in (other, self.window):
            xid = window.get_window().get_xid()
            self.xdo("windowfocus", "--sync", str(xid))
            self.publish_active_window(xid)
            self.pump_until(window.is_active, "window changed")
            if window is other:
                self.harness.type_word("x")
                self.pump_until(lambda: entry.get_text() == "x", "unrelated field typed")
                self.harness.send_key(KEY_ENTER)
                self.wait_event_loop_idle("Enter in another window")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "physical suffix after returning to the terminal")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "manual action after window change")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertIn("ghbdtn", terminal.get_text_format(Vte.Format.TEXT))
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(received.exists, "first terminal received its own Enter")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "first terminal recovered on its own line")

    def test_vte_enter_in_another_pane_cannot_validate_a_suffix(self) -> None:
        other = Vte.Terminal()
        terminal, received = self.prepare_vte_line_editor(sibling=other)
        self.harness.type_word("start")
        self.harness.send_key(KEY_END)
        self.pump_until(lambda: "start" in terminal.get_text_format(Vte.Format.TEXT),
                        "first pane has a command prefix")
        entered = []
        other.connect("key-press-event",
                      lambda _, event: entered.append(event.keyval) or False)
        other.grab_focus()
        self.pump_until(other.has_focus, "second terminal pane focused")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: Gdk.KEY_Return in entered, "second pane received Enter")
        terminal.grab_focus()
        self.pump_until(terminal.has_focus, "original terminal pane focused")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "suffix appended in the original pane")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "manual action after same-window pane change")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes().endswith(
            b"ghbdtn\n"), "untouched suffix in original PTY")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "same pane recovered with a new line")

    def test_vte_auto_refuses_identical_word_in_sibling_pane(self) -> None:
        self.check_terminal_origin_change(automatic=True)

    def test_vte_pause_refuses_identical_word_in_sibling_pane(self) -> None:
        self.check_terminal_origin_change(automatic=False)

    def check_terminal_origin_change(self, *, automatic: bool) -> None:
        other = Vte.Terminal()
        terminal, received = self.prepare_vte_line_editor(sibling=other)
        other.feed(b"prefix ghbdtn " if automatic else b"prefix ghbdtn")
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "whole physical word typed in the first pane")
        other.grab_focus()
        self.pump_until(other.has_focus, "second pane focused before the first proof")
        self.harness.send_key(KEY_SPACE if automatic else KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "attempted correction in pane with matching text")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertFalse(received.exists())
        self.assertIn("ghbdtn", terminal.get_text_format(Vte.Format.TEXT))

    def test_vte_inverse_refuses_identical_word_in_sibling_pane(self) -> None:
        other = Vte.Terminal()
        terminal, received = self.prepare_vte_line_editor(sibling=other)
        other.feed("prefix привет".encode())
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "first pane corrected")
        self.pump_until(lambda: "привет" in terminal.get_text_format(Vte.Format.TEXT),
                        "first pane echoed replacement")
        other.grab_focus()
        self.pump_until(lambda: other.has_focus() and
                        "prefix привет" in other.get_text_format(Vte.Format.TEXT),
                        "second pane focused with identical last word")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=") >= 2, "inverse attempted in second pane")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertFalse(received.exists())

    def test_vte_navigation_does_not_authorize_suffix_deletion(self) -> None:
        _, received = self.prepare_vte_line_editor()
        self.harness.type_word("ghbd")
        self.harness.send_key(KEY_END)
        self.harness.type_word("tn")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic(),
                        "manual action after unknown cursor motion")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.send_key(KEY_SPACE)
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(1, "recovered after a real space")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes().endswith(
            "tn привет\n".encode()), "untouched ending and next whole word")

    def wait_vte_word_dispatch(self, terminal: "Vte.Terminal", count: int,
                               line: str, description: str) -> None:
        self.wait_word_dispatches(
            count, description,
            ready=lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1:] == [line],
        )

    def test_vte_word_layout_correction_reaches_real_pty(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal physical source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "привет" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal corrected line")
        self.assertFalse(received.exists(), "correction must not submit a command")
        self.assertIn("scrollback sentinel", terminal.get_text_format(Vte.Format.TEXT))
        self.harness.type_word("f")
        self.pump_until(lambda: "привета" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal next key uses the corrected desktop layout")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "привета\n".encode(),
                        "exact corrected canonical PTY input")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def check_vte_counted_proof(self, *phases: str, change_echo: bool = False,
                               change_boundary: bool = False, lag_echo: bool = False,
                               advance_caret: bool = False,
                               new_copy: str | None = None) -> None:
        terminal, received = self.prepare_vte_line_editor()
        terminal.feed(b"prompt ")
        self.harness.type_word("ghbdtn")

        def visible_line() -> str:
            return terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1]

        self.pump_until(lambda: visible_line() == "prompt ghbdtn", "source at the PTY prompt")
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        if lag_echo:
            terminal.connect("key-press-event", lambda _widget, event:
                             event.keyval == Gdk.KEY_BackSpace)
        pastes = []
        terminal.connect("paste-clipboard", lambda _terminal: pastes.append(True))
        markers = []
        for phase in phases:
            name = f"terminal-{phase}-proof"
            reached = f"{name}-held"
            if phase == "before-paste":
                name = reached = "before-paste-chord"
                no_expiry = pathlib.Path("/run/punto-e2e-paste-chord-without-expiry")
                self.addCleanup(no_expiry.unlink, missing_ok=True)
                no_expiry.touch(mode=0o600, exist_ok=True)
            arm, held, release = (pathlib.Path("/run", marker) for marker in (
                f"punto-e2e-arm-{name}", f"punto-e2e-{reached}",
                f"punto-e2e-release-{name}"))
            for marker in (arm, held, release):
                marker.unlink(missing_ok=True)
                self.addCleanup(marker.unlink, missing_ok=True)
            self.addCleanup(release.touch, mode=0o600, exist_ok=True)
            arm.touch(mode=0o600)
            markers.append((phase, held, release))

        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.harness.send_key(KEY_PAUSE)
        for phase, held, release in markers:
            erasing = phase in ("erase", "before-erase")
            first_erase = phase == "first-erase"
            erased = 0 if first_erase else 4 if erasing else 6
            left = "prompt ghbdtn" if lag_echo or first_erase else ("prompt gh" if erasing else "prompt")
            self.pump_until(lambda: held.exists() and visible_line() == left,
                            f"positive terminal proof held before {phase}")
            self.assertEqual(keys.count("BackSpace"), erased)
            self.assertEqual(pastes, [])
            if change_echo:
                terminal.feed(b"\bx")
                changed = "prompt ghbdtx" if lag_echo or first_erase else "prompt gx"
                self.pump_until(lambda: visible_line() == changed, "changed same-pane echo")
            if phase == "before-paste":
                if lag_echo:
                    def deliver_erases():
                        self.assertEqual(pastes, [])
                        terminal.feed_child(b"\x7f" * 6)
                        return GLib.SOURCE_REMOVE

                    GLib.timeout_add(35, deliver_erases)
                if change_boundary:
                    terminal.feed(b"\bx")
                    self.pump_until(lambda: visible_line() == "promptx",
                                    "same caret and changed paste boundary")
            elif new_copy is None and phase != "before-erase":
                self.pump_for(0.035)
                if advance_caret:
                    terminal.feed(b"x")
                    self.pump_until(lambda: visible_line() == "prompt ghx",
                                    "caret advances beyond the last positive proof")
                    GLib.timeout_add(20, lambda: terminal.feed(b"\b") or GLib.SOURCE_REMOVE)
            elif new_copy is not None:
                Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(new_copy, -1)
                Gdk.Display.get_default().sync()
            release.touch(mode=0o600)

        self.pump_until(lambda: self.harness.diagnostic().count("Word edit dispatch status=")
                        == attempts + 1, "exactly one terminal replacement attempt")
        success = not (change_echo or change_boundary or advance_caret) and new_copy is None and len(phases) == 1
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1" if success else "0")
        expected_erases = 6
        if change_echo and phases == ("first-erase",):
            expected_erases = 0
        elif (change_echo or advance_caret) and phases != ("before-paste",):
            expected_erases = 4
        self.assertEqual(keys.count("BackSpace"), expected_erases)
        self.assertEqual(pastes, [True] if success else [])
        self.assertEqual(keys.count("Insert"), int(success))
        self.assertFalse(received.exists())
        if success:
            self.harness.type_word("f")
            self.pump_until(lambda: visible_line() == "prompt привета", "regular input after paste")
        elif lag_echo and "before-paste" in phases:
            self.pump_until(lambda: visible_line() == "prompt", "delayed erases reached the PTY")
        elif lag_echo:
            terminal.feed_child(b"\x7f" * keys.count("BackSpace"))
        self.harness.send_key(KEY_ENTER)
        expected = "привета\n" if success else "ghbdtn"[:6 - expected_erases] + "\n"
        self.pump_until(lambda: received.exists() and received.read_bytes() == expected.encode(),
                        "exact canonical PTY input")
        if new_copy is None:
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                            == "startup clipboard baseline", "terminal attempt restores clipboard")
        else:
            self.wait_event_loop_idle("terminal refusal and clipboard cleanup")
            self.assertEqual(self.external_selection_text(), new_copy)
        self.assertEqual(self.harness.diagnostic().count("Word edit dispatch status="), attempts + 1)

    def test_vte_expired_erase_proof_refreshes_once(self) -> None:
        self.check_vte_counted_proof("erase")

    def test_vte_expired_first_erase_proof_refreshes_once(self) -> None:
        self.check_vte_counted_proof("first-erase")

    def test_vte_expired_first_erase_proof_refuses_changed_echo(self) -> None:
        self.check_vte_counted_proof("first-erase", change_echo=True)

    def test_vte_expired_erase_proof_refuses_observed_caret_reversal(self) -> None:
        self.check_vte_counted_proof("erase", advance_caret=True)

    def test_vte_expired_paste_proof_refreshes_once(self) -> None:
        self.check_vte_counted_proof("paste")

    def test_vte_expired_erase_proof_refuses_changed_echo(self) -> None:
        self.check_vte_counted_proof("erase", change_echo=True)

    def test_vte_fresh_erase_proof_refuses_changed_echo(self) -> None:
        self.check_vte_counted_proof("before-erase", change_echo=True)

    def test_vte_fresh_erase_proof_accepts_legal_lagged_echo(self) -> None:
        self.check_vte_counted_proof("before-paste", lag_echo=True)

    def test_vte_final_paste_wait_refuses_changed_lagged_echo(self) -> None:
        self.check_vte_counted_proof("before-paste", change_echo=True, lag_echo=True)

    def test_vte_fresh_erase_proof_refuses_changed_lagged_echo(self) -> None:
        self.check_vte_counted_proof("before-erase", change_echo=True, lag_echo=True)

    def test_vte_torn_after_metadata_preserves_reduced_caret(self) -> None:
        marker = pathlib.Path("/run/punto-e2e-torn-terminal-caret")
        self.addCleanup(marker.unlink, missing_ok=True)
        marker.touch(mode=0o600)
        self.check_vte_counted_proof("before-erase", advance_caret=True, lag_echo=True)
        self.assertFalse(marker.exists(), "bridge injected the reduced after-caret")

    def test_vte_expiry_before_receipt_activation_refreshes_once(self) -> None:
        self.check_vte_counted_proof("activation")

    def test_vte_expired_erase_and_paste_proofs_refuse_second_refresh(self) -> None:
        self.check_vte_counted_proof("erase", "paste")

    def test_vte_paste_refuses_clipboard_owner_change_after_panel_proof(self) -> None:
        self.check_vte_counted_proof("paste", new_copy="new user copy")

    def test_vte_fresh_paste_proof_accepts_unchanged_boundary(self) -> None:
        self.check_vte_counted_proof("before-paste")

    def test_vte_fresh_paste_proof_refuses_changed_boundary(self) -> None:
        self.check_vte_counted_proof("before-paste", change_boundary=True)

    def test_vte_paste_proof_after_refresh_refuses_changed_boundary(self) -> None:
        self.check_vte_counted_proof("erase", "before-paste", change_boundary=True)

    def test_vte_input_flows_while_clipboard_restore_timestamp_is_lost(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        drop = pathlib.Path("/run/punto-e2e-drop-rollback-timestamp")
        dropped = pathlib.Path("/run/punto-e2e-rollback-timestamp-dropped")
        for marker in (drop, dropped):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)

        def last_line() -> list[str]:
            return terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1:]

        def drop_restore_timestamps() -> bool:
            if not drop.exists():
                drop.touch(mode=0o600, exist_ok=True)
            return dropped.exists()

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: last_line() == ["ghbdtn"], "physical terminal source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: last_line() == ["привет"], "replacement is visible in VTE")
        self.assertFalse(received.exists(), "correction must not submit a command")

        expected = "привета\n".encode()
        try:
            self.pump_until(drop_restore_timestamps,
                            "clipboard restoration loses an actual server timestamp")
            self.harness.type_word("f")
            self.pump_until(
                lambda: drop_restore_timestamps() and last_line() == ["привета"],
                "next key reaches VTE while restoration still loses timestamps",
                timeout=1.5,
            )
            self.harness.send_key(KEY_ENTER)
            self.pump_until(
                lambda: drop_restore_timestamps()
                and received.exists() and received.read_bytes() == expected,
                "one exact canonical PTY line during the timestamp outage",
            )
            dropped.unlink()
            drop.touch(mode=0o600)
            self.pump_until(dropped.exists, "restore still pending after PTY delivery")
        finally:
            drop.unlink(missing_ok=True)

        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline",
                        "original clipboard is restored after timestamps resume")
        self.assertEqual(received.read_bytes(), expected)
        self.assertEqual(self.output_count(KEY_ENTER), 1)

    def test_vte_word_undo_after_single_clipboard_restore_timestamp_loss(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        drop = pathlib.Path("/run/punto-e2e-drop-rollback-timestamp")
        dropped = pathlib.Path("/run/punto-e2e-rollback-timestamp-dropped")
        for marker in (drop, dropped):
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)

        dispatch_start = len(self.harness.stderr)

        def last_line() -> list[str]:
            return terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1:]

        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: last_line() == ["ghbdtn"], "physical terminal source word")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: last_line() == ["привет"], "replacement is visible in VTE")
        fault_started = time.monotonic()
        drop.touch(mode=0o600)
        self.pump_until(dropped.exists, "restore loses one actual server timestamp")
        self.assertFalse(drop.exists())
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "original clipboard restored")
        self.pump_until(lambda: self.harness.stderr.find(b"Word edit dispatch status=", dispatch_start) >= 0,
                        "visible terminal correction returned")
        dispatch = self.harness.stderr[dispatch_start:].decode(errors="replace").splitlines()
        print(f"PTY single fault: recovery_ms={(time.monotonic()-fault_started)*1000:.0f} "
              f"dispatch={[line for line in dispatch if 'Word edit dispatch' in line]}", flush=True)
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: last_line() == ["ghbdtn"] or self.output_count(KEY_Z, 0) > 0,
                        "inverse restores the terminal or unexpectedly reaches the PTY")
        print(f"PTY single fault: line={last_line()!r} Z={self.output_count(KEY_Z)} "
              f"Z_release={self.output_count(KEY_Z, 0)}", flush=True)
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.wait_vte_word_dispatch(terminal, 2, "ghbdtn", "exact inverse after restoration")
        self.assertEqual(self.output_count(KEY_Z, 0), 0)
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"ghbdtn\n",
                        "canonical PTY receives the original line once")
        self.assertEqual(self.output_count(KEY_ENTER), 1)
        print(f"PTY single fault: bytes={received.read_bytes()!r} Z={self.output_count(KEY_Z)}",
              flush=True)

    def test_vte_remapped_insert_refuses_before_delete_and_recovers(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        subprocess.run(["xmodmap", "-display", self.x11.display,
                        "-e", "keycode 118 = F12 F12 F12 F12"],
                       check=True, timeout=3)
        self.harness.type_word("hELLo")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "hELLo",
                        "terminal source with unsupported paste key")
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: "rejection_stage=terminal_paste_keymap" in self.harness.diagnostic(),
                        "terminal-specific Insert admission refuses")
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1], "hELLo")
        self.assertNotIn("BackSpace", keys)
        self.assertFalse(received.exists())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        subprocess.run(["xmodmap", "-display", self.x11.display,
                        "-e", "keycode 118 = Insert Insert Insert Insert"],
                       check=True, timeout=3)
        self.send_chord((KEY_LEFTCTRL,))
        self.wait_vte_word_dispatch(terminal, 1, "HellO",
                                    "restored terminal binding works without daemon restart")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"HellO\n",
                        "exact recovered canonical terminal input")
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def test_vte_keypad_decimal_history_mismatch_refuses_and_recovers(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        self.install_word_test_map(
            'replace key <KPDL> { type[Group1]="KEYPAD", '
            'symbols[Group1]=[ KP_Delete, KP_Separator ], '
            'type[Group2]="KEYPAD", symbols[Group2]=[ KP_Delete, KP_Separator ] };')
        self.keyboard_locks(16)
        self.assertEqual(self.lookup_test_keysym(KEY_KPDOT, 0, 16), "KP_Separator")
        self.harness.type_word("g")
        self.harness.send_key(KEY_KPDOT)
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "g,",
                        "actual terminal keypad comma differs from history's decimal point")
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: "rejection_stage=terminal_history_unavailable" in self.harness.diagnostic(),
                        "unverified terminal physical history refuses before deletion")
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1], "g,")
        self.assertNotIn("BackSpace", keys)
        self.assertNotIn("Insert", keys)
        self.assertFalse(received.exists(), "refused correction must not submit terminal input")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"g,\n",
                        "user submits the unchanged actual terminal source")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "terminal correction recovers with the same custom keypad map")
        self.harness.type_word("f")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.read_bytes() == "g,\nпривета\n".encode(),
                        "exact recovered terminal input and next Russian glyph")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.keyboard_locks(), 16)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_KPDOT, KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_vte_pending_word_lock_drift_refuses_and_recovers(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "ghbdtn",
                        "tracked terminal word before pending lock change")
        ready, release = self.arm_keyboard_observation(hold=True)
        self.pump_until(lambda: ready.exists() and ready.read_text().strip().isdecimal(),
                        "idle keyboard reply holds the existing background worker")
        held_request = int(ready.read_text())
        self.assertGreater(held_request, 0)
        diagnostic_start = len(self.harness.diagnostic())
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
        self.addCleanup(self.harness.send_events,
                        [(EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: "[punto-e2e] origin_reset" in self.harness.diagnostic()[diagnostic_start:],
                        "Pause captured the original terminal history while worker is held")
        prepared = f"[punto-e2e] manual_prepared id={held_request + 1}\n"
        self.assertNotIn(prepared, self.harness.diagnostic())
        self.keyboard_locks(2)
        release.touch(mode=0o600)
        self.pump_until(lambda: prepared in self.harness.diagnostic(),
                        "the pending Pause receives a fresh observation with changed locks")
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: "rejection_stage=terminal_history_unavailable" in self.harness.diagnostic(),
                        "captured terminal history cannot survive changed observation locks")
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1], "ghbdtn")
        self.assertNotIn("BackSpace", keys)
        self.assertNotIn("Insert", keys)
        self.assertFalse(received.exists())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.keyboard_locks(), 2)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"ghbdtn\n",
                        "user submits exact unchanged terminal input after lock drift")
        self.harness.type_word("GHBDTN")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "ghbdtn",
                        "fresh Shift plus Caps Lock word has current physical history")
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "fresh terminal word recovers under the changed locks")
        self.harness.type_word("F")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.read_bytes() == "ghbdtn\nпривета\n".encode(),
                        "recovered terminal word and next glyph reach exact PTY bytes")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.keyboard_locks(), 2)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_vte_case_then_layout_uses_current_physical_key_levels(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon = (self.harness.process.pid, process_start_time(self.harness.process.pid))
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal source before case and layout correction")
        self.send_chord((KEY_LEFTCTRL,))
        self.wait_vte_word_dispatch(terminal, 1, "GHBDTN",
                                    "terminal case correction changes the visible physical levels")
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 2, "ПРИВЕТ",
                                    "layout correction after case change preserves the uppercase word")
        self.assertFalse(received.exists(), "case and layout corrections do not submit terminal input")
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.keyboard_locks(), 0)
        self.harness.type_word("f")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "ПРИВЕТа\n".encode(),
                        "case, layout and the following glyph reach exact PTY bytes")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual((self.harness.process.pid, process_start_time(daemon[0])), daemon)
        self.assertIsNone(self.harness.process.poll())
        for code in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(code))

    def test_vte_repeated_layout_case_and_undo_preserve_visible_history(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal source for repeated correction")
        for number, expected in enumerate(("привет", "ghbdtn", "привет"), 1):
            self.harness.send_key(KEY_PAUSE)
            self.wait_vte_word_dispatch(terminal, number, expected,
                                        f"terminal reversible correction {number}")
        self.send_chord((KEY_LEFTCTRL,))
        self.pump_until(lambda: "ПРИВЕТ" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal case correction uses visible history")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_vte_word_dispatch(terminal, 5, "привет", "terminal exact inverse undo")
        self.assertEqual(self.output_count(KEY_Z), 0,
                         "Punto undo must not send Ctrl+Z to the PTY")
        self.harness.type_word("f")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "привета\n".encode(),
                        "repeated transforms and inverse reach exact PTY bytes")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_vte_function_key_invalidates_history_and_fresh_word_recovers(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal word before function-key invalidation")
        self.harness.send_key(59)  # Physical F1 can change a terminal editor's state.
        self.wait_event_loop_idle("function key committed before stale Pause")
        self.pump_for(0.03)
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        before_keys = list(self.key_events)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=0") > rejected, "stale terminal word refused")
        self.wait_event_loop_idle("stale terminal operation completed")
        self.pump_for(0.03)
        self.assertEqual(self.key_events, before_keys,
                         "stale Pause sends no text or control keys to VTE")
        self.assertFalse(received.exists(), "stale Pause must not submit input")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists(), "invalidated line submitted by the user")
        prefix = received.read_bytes()
        self.assertEqual(prefix, b"ghbdtn\x1bOP\n", "only the native F1 sequence accompanies source input")
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "fresh terminal history correction without restart")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.read_bytes() == prefix + "привет\n".encode(),
                        "fresh terminal correction exact PTY suffix")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_vte_word_rejects_before_backspace_when_layout_shortcut_stalls(
            self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.layout_shortcut.enabled = False
        key_events = []
        terminal.connect(
            "key-press-event",
            lambda _widget, event: key_events.append(
                Gdk.keyval_name(event.keyval)) or False,
        )
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "terminal physical source before stalled layout")
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0") > rejected,
            "terminal stalled layout rejection",
        )
        self.assertIn("ghbdtn", terminal.get_text_format(Vte.Format.TEXT))
        self.assertNotIn("BackSpace", key_events)
        self.assertFalse(received.exists())
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.layout_shortcut.enabled = True
        daemon_pid = self.harness.process.pid
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"ghbdtn\n",
                        "user submits unchanged word after rejected correction")
        self.harness.type_word("ghbdtn")
        self.pump_until(
            lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-2:]
            == ["ghbdtn", "ghbdtn"],
            "fresh PTY echo after submitted word",
        )
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "fresh terminal operation recovers after layout refusal")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.read_bytes() == "ghbdtn\nпривет\n".encode(),
                        "fresh canonical input after layout recovery")
        self.assertEqual(self.harness.process.pid, daemon_pid)

    def test_vte_space_automatic_correction_and_immediate_inverse(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        assert_restored = self.prepare_portable_clipboard()
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.wait_vte_word_dispatch(terminal, 1, "привет", "terminal automatic Space correction")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_vte_word_dispatch(terminal, 2, "ghbdtn", "terminal automatic correction inverse")
        self.assertFalse(received.exists())
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"ghbdtn \n",
                        "terminal inverse restores exact original word and Space")
        assert_restored()

    def test_vte_reverse_space_inverse_restores_exact_utf8_and_layout(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        daemon_pid = self.harness.process.pid
        self.set_desktop_layout(1)
        self.harness.type_word("hello")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "руддщ",
                        "physical RU source before terminal automatic correction")
        self.harness.send_key(KEY_SPACE)
        self.wait_vte_word_dispatch(terminal, 1, "hello", "terminal reverse automatic Space correction")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_vte_word_dispatch(terminal, 2, "руддщ",
                                    "terminal reverse inverse preserves every original UTF-8 character")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertFalse(received.exists(), "inverse must not submit terminal input")
        self.assertEqual(self.output_count(KEY_Z), 0, "inverse must not suspend the PTY child")
        self.harness.type_word("f")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "руддщ а",
                        "next ordinary key uses restored RU layout")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "руддщ а\n".encode(),
                        "exact reverse inverse word, delimiter and subsequent PTY character")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "reverse inverse restores clipboard")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def check_vte_shift_before_first_erase_preserves_word(
        self, modifiers: tuple[int, ...],
    ) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("ghbdtn")

        def visible_line() -> str:
            return terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1]

        self.pump_until(lambda: visible_line() == "ghbdtn", "initial terminal word")
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        pastes = []
        terminal.connect("paste-clipboard", lambda _terminal: pastes.append(True))
        markers = {
            name: pathlib.Path("/run", f"punto-e2e-{name}")
            for name in ("arm-before-paste-receipt", "before-paste-receipt",
                         "release-before-paste-receipt")
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(markers["release-before-paste-receipt"].touch,
                        mode=0o600, exist_ok=True)

        markers["arm-before-paste-receipt"].touch(mode=0o600)
        attempts = self.harness.diagnostic().count("Word edit dispatch status=")
        self.send_chord(modifiers)
        self.pump_until(markers["before-paste-receipt"].exists,
                        "terminal edit held at before-paste-receipt barrier")
        self.assertEqual(visible_line(), "ghbdtn")
        before_shift_release = self.output_count(KEY_LEFTSHIFT, 0)
        self.harness.send_key(KEY_LEFTSHIFT)
        markers["release-before-paste-receipt"].touch(mode=0o600)
        self.pump_until(
            lambda: self.harness.diagnostic().count("Word edit dispatch status=") > attempts
            and self.output_count(KEY_LEFTSHIFT, 0) > before_shift_release
            and not self.key_is_down(KEY_LEFTSHIFT),
            "refused terminal edit returned and Shift frame drained",
        )
        self.assertEqual(visible_line(), "ghbdtn")
        self.assertNotIn("BackSpace", keys)
        self.assertNotIn("Insert", keys)
        self.assertFalse(pastes)
        self.assertFalse(received.exists())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_source_role(), 0)
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline",
                        "refused terminal edit restores clipboard")
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "next Pause corrects the untouched word")
        self.assertEqual(pastes, [True])
        self.assertFalse(received.exists())
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.desktop_source_role(), 1)
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "привет\n".encode(),
                        "exact recovered canonical PTY input")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline",
                        "recovered terminal paste restores clipboard")
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_vte_shift_before_first_erase_preserves_word(self) -> None:
        self.check_vte_shift_before_first_erase_preserves_word((KEY_LEFTCTRL,))

    def test_vte_pause_shift_before_first_erase_preserves_word(self) -> None:
        self.check_vte_shift_before_first_erase_preserves_word(())

    def test_vte_word_paste_receipt_precedes_counted_delete(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == "ghbdtn",
                        "live source before terminal transfer admission")
        markers = {
            name: pathlib.Path("/run", f"punto-e2e-{name}")
            for name in ("arm-after-paste-receipt", "after-paste-receipt",
                         "release-after-paste-receipt")
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(markers["release-after-paste-receipt"].touch,
                        mode=0o600, exist_ok=True)
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        pastes = []
        terminal.connect("paste-clipboard", lambda _terminal: pastes.append(True))
        markers["arm-after-paste-receipt"].touch(mode=0o600)
        self.harness.send_key(KEY_PAUSE)
        self.pump_until(markers["after-paste-receipt"].exists,
                        "terminal replacement has an armed real transfer receipt")
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1], "ghbdtn")
        self.assertNotIn("BackSpace", keys, "no deletion before complete paste admission")
        self.assertFalse(received.exists())
        markers["release-after-paste-receipt"].touch(mode=0o600)
        self.wait_vte_word_dispatch(terminal, 1, "привет",
                                    "admitted UTF-8 paste replaces the counted terminal word")
        self.assertEqual(pastes, [True], "VTE's native CLIPBOARD binding handles the transfer")
        self.assertIn("Insert", keys, "terminal paste uses a layout-independent key")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "привет\n".encode(),
                        "actual terminal reader receives the complete replacement")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "counted terminal paste restores clipboard")

    def type_before_delayed_correction(self, source: str) -> pathlib.Path:
        hold = pathlib.Path("/run/punto-e2e-hold-word-result")
        reached = pathlib.Path("/run/punto-e2e-word-result-held")
        for marker in (hold, reached):
            self.addCleanup(marker.unlink, missing_ok=True)
        hold.touch(mode=0o600)
        self.harness.type_word(source)
        self.harness.send_key(KEY_SPACE)
        self.pump_until(reached.exists, "accepted analysis awaiting dispatch")
        self.harness.type_word("zz")
        return hold

    def prepare_vte_multiword_correction(self, source: str, corrected: str):
        terminal, received = self.prepare_vte_line_editor()
        hold = self.type_before_delayed_correction(source)
        self.pump_until(lambda: source + " zz" in terminal.get_text_format(Vte.Format.TEXT),
                        "the next word arrived after observation")
        hold.unlink()
        self.wait_word_dispatches(1, "automatic correction before live tail")
        self.assertIn(corrected + " zz", terminal.get_text_format(Vte.Format.TEXT))
        return terminal, received

    def prepare_vte_multiword_inverse(self):
        terminal, received = self.prepare_vte_multiword_correction("ghbdtn", "привет")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_word_dispatches(2, "inverse retains live tail")
        self.assertIn("ghbdtn zz", terminal.get_text_format(Vte.Format.TEXT))
        return terminal, received

    def test_vte_tail_after_multiword_inverse(self) -> None:
        _, received = self.prepare_vte_multiword_inverse()
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(3, "manual correction of tail after inverse")
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "ghbdtn яя\n".encode(),
                        "only the tail changed")

    def test_vte_reopen_after_multiword_inverse(self) -> None:
        terminal, received = self.prepare_vte_multiword_inverse()
        self.check_vte_reopen(terminal, received, "ghbdtn", "привет", 3)

    def test_vte_reopen_after_multiword_case_correction(self) -> None:
        terminal, received = self.prepare_vte_multiword_correction("HEllo", "Hello")
        self.check_vte_reopen(terminal, received, "Hello", "Руддщ", 2)

    def check_vte_reopen(self, terminal, received, before: str, after: str, count: int) -> None:
        for _ in range(3):
            self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: terminal.get_text_format(Vte.Format.TEXT).strip().splitlines()[-1] == before,
                        "reopened predecessor after a multiword edit")
        self.harness.send_key(KEY_PAUSE)
        self.wait_word_dispatches(count, "manual correction of the previous word")
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == (after + "\n").encode(),
                        "the reopened predecessor changed")

    def test_vte_selection_undo_cannot_erase_unconfirmed_insert(self) -> None:
        self.check_vte_selection_undo(retired=True)

    def test_vte_selection_undo_during_clipboard_retirement(self) -> None:
        self.check_vte_selection_undo(retired=False)

    def check_vte_selection_undo(self, retired: bool) -> None:
        terminal, received = self.prepare_vte_line_editor("ghbdtn")
        self.harness.type_word("prefix")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: "prefix" in terminal.get_text_format(Vte.Format.TEXT), "live input")
        self.select_vte_source_word(terminal, "ghbdtn", 0)
        self.send_chord((KEY_LEFTSHIFT,))
        self.wait_word_dispatches(1, "insert selection")
        self.pump_until(lambda: "prefix привет" in terminal.get_text_format(Vte.Format.TEXT),
                        "inserted after a boundary")
        if retired:
            self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) ==
                            "startup clipboard baseline", "paste retired")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_for(.15)
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.assertEqual(self.output_count(KEY_BACKSPACE), 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "prefix привет\n".encode(),
                        "unverified selection paste is never erased or suspended")

    def test_vte_automatic_inverse_then_manual_uses_current_history(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.wait_vte_word_dispatch(terminal, 1, "привет", "automatic terminal correction before inverse")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.wait_vte_word_dispatch(terminal, 2, "ghbdtn", "terminal inverse updates visible history")
        self.harness.send_key(KEY_PAUSE)
        self.wait_vte_word_dispatch(terminal, 3, "привет",
                                    "next manual correction uses the inverse's current word")
        self.assertFalse(received.exists())
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == "привет \n".encode(),
                        "exact PTY line after automatic inverse then manual correction")
        self.assertEqual(self.output_count(KEY_Z), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_stats_wait_serves_actual_post_paste_primary_read(self) -> None:
        terminal, received = self.prepare_vte_line_editor("AbC")
        daemon_pid = self.harness.process.pid
        self.select_vte_source_word(terminal, "AbC")
        names = ("arm-completed-primary-read-observation",
                 "observe-completed-primary-read",
                 "completed-primary-read-submitted",
                 "completed-primary-read-replied")
        markers = [pathlib.Path("/run", f"punto-e2e-{name}") for name in names]
        for marker in markers:
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        markers[0].touch(mode=0o600)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "aBc" in terminal.get_text_format(Vte.Format.TEXT),
                        "actual paste before diagnostic owner wait")
        until = time.monotonic() + 0.4
        while not markers[2].exists() and time.monotonic() < until:
            time.sleep(0.001)
        self.assertTrue(markers[2].exists(), "actual post-paste PRIMARY request")
        self.assertFalse(markers[3].exists(), "provider has not replied before STATS")
        owner_thread = threading.get_ident()
        pump_threads = []
        original_pump = self.pump_stats_once

        def observed_pump():
            pump_threads.append(threading.get_ident())
            with self.assertRaisesRegex(RuntimeError, "nested foreground STATS"):
                self.stats_fields()
            original_pump()

        self.pump_stats_once = observed_pump
        started = time.monotonic()
        response, fields = self.stats_fields()
        self.pump_stats_once = original_pump
        self.assertTrue(pump_threads, "foreground wait dispatched the GTK provider")
        self.assertEqual(set(pump_threads), {owner_thread})
        self.assertFalse(self._stats_wait_active)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(markers[3].exists(),
                        "real matching positive reply during the same STATS wait")
        self.assertTrue(response.startswith(b"OK "))
        self.assertEqual(fields["word_dispatches"], "1")
        self.harness.type_word("f")
        self.pump_until(lambda: "aBcf" in terminal.get_text_format(Vte.Format.TEXT),
                        "next physical key after diagnostic completion")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"aBcf\n",
                        "exact PTY bytes after the diagnostic owner wait")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "original clipboard survives")
        self.assertEqual(self.keyboard_group(), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_foreground_ipc_partial_reply_does_not_renew_deadline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="punto-ipc-deadline-") as directory:
            path = str(pathlib.Path(directory, "peer.sock"))
            stop = threading.Event()
            commands = []
            errors = []
            pump_threads = []
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(path)
                listener.listen(2)
                listener.settimeout(1.0)

                def peer():
                    try:
                        with listener.accept()[0] as client:
                            client.settimeout(1.0)
                            command = bytearray()
                            while b"\n" not in command:
                                command.extend(client.recv(512))
                            commands.append(bytes(command))
                            while not stop.wait(0.05):
                                client.sendall(b"x")
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    except Exception as error:
                        errors.append(error)

                worker = threading.Thread(target=peer)
                worker.start()
                started = time.monotonic()
                try:
                    with self.assertRaisesRegex(TimeoutError, "foreground IPC deadline"):
                        ipc_request_at(path, b"STATS\n", timeout=0.5,
                                       pump=lambda: pump_threads.append(threading.get_ident()))
                    elapsed = time.monotonic() - started
                    self.assertGreaterEqual(elapsed, 0.49)
                    self.assertLess(elapsed, 0.65)
                    self.assertEqual(commands, [b"STATS\n"])
                    self.assertTrue(pump_threads)
                    self.assertEqual(set(pump_threads), {threading.get_ident()})
                    self.assertFalse(select.select([listener], [], [], 0)[0],
                                     "no second connection was queued")
                finally:
                    stop.set()
                    worker.join(timeout=1.0)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])

        self.assertEqual(ipc_request(b"SET_STATUS 0\n", timeout=0.5), b"OK DISABLED\n")
        self.assertEqual(self.stats_fields()[1]["enabled"], "0")

    def test_vte_selection_paste_same_layout_needs_no_desktop_toggle(self) -> None:
        terminal, received = self.prepare_vte_line_editor("AbC")
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "AbC")
        self.layout_shortcut.enabled = False
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "aBc" in terminal.get_text_format(Vte.Format.TEXT),
                        "VTE same-layout selection paste")
        self.pump_for(0.35)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "VTE same-layout selection restores clipboard after quiet grace",
        )
        self.assertFalse(received.exists())
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")

    def test_vte_plain_paste_accelerator_keeps_ru_layout(self) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.set_desktop_layout(1)
        self.layout_shortcut.enabled = False
        self.layout_shortcut.reassert_source = True
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "paste probe")
        self.send_chord((KEY_LEFTCTRL, KEY_LEFTSHIFT), KEY_V)
        self.pump_until(lambda: "paste probe" in terminal.get_text_format(Vte.Format.TEXT),
                        "physical Ctrl+Shift+V resolves VTE accelerator in RU")
        self.assertFalse(received.exists(), "paste must not submit terminal input")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.layout_shortcut.activations, 0)
        self.assertEqual(self.layout_shortcut.source_reassertions, 0)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT):
            self.assertFalse(self.key_is_down(key))

    def test_vte_selection_layout_ru_stall_refuses_before_insert(self) -> None:
        terminal, received = self.prepare_vte_line_editor("привет")
        daemon_pid = self.harness.process.pid
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "привет")
        self.layout_shortcut.enabled = False
        before = terminal.get_text_format(Vte.Format.TEXT)
        rejected = self.harness.diagnostic().count("Word edit dispatch status=0")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(
            lambda: self.harness.diagnostic().count(
                "Word edit dispatch status=0") > rejected,
            "VTE RU to EN final layout rejection",
        )
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), before)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "привет")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline",
                        "partial terminal transfer restores baseline after payload lifetime")
        self.assertFalse(received.exists())
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)

        self.layout_shortcut.enabled = True
        self.select_vte_source_word(terminal, "привет")
        self.send_chord((KEY_LEFTSHIFT,))
        self.pump_until(lambda: "ghbdtn" in terminal.get_text_format(Vte.Format.TEXT),
                        "fresh terminal operation after safe layout refusal")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "fresh transfer finalizes its target layout")
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.desktop_source_role(), 0)
        self.harness.type_word("f")
        self.pump_until(lambda: "ghbdtnf" in terminal.get_text_format(Vte.Format.TEXT),
                        "next physical EN key after partial recovery")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"ghbdtnf\n",
                        "exact recovered canonical PTY input")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "terminal recovery restores clipboard")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def assert_vte_selection_inserts(self, source: str, transformed: str,
                                     modifiers: tuple[int, ...], recent_clicks: int = 0,
                                     final_group: int = 0,
                                     next_character: str = "f") -> None:
        terminal, received = self.prepare_vte_line_editor(source)
        daemon_pid = self.harness.process.pid
        self.harness.type_word("prefix")
        self.pump_until(lambda: "prefix" in terminal.get_text_format(Vte.Format.TEXT),
                        "nonempty live terminal input")
        self.pump_until(lambda: all(any(phase == expected and name == "p"
                                       for phase, name, _ in self.key_events)
                                   for expected in ("press", "release")),
                        "positive physical VTE window key recorder witness")
        self.select_vte_source_word(terminal, source, recent_clicks)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), source)
        dispatches = int(self.stats_fields()[1]["word_dispatches"])
        self.send_chord(modifiers)
        self.pump_until(lambda: "prefix" + transformed in terminal.get_text_format(Vte.Format.TEXT),
                        "transformed selection inserted without deleting live input")
        self.assertFalse(received.exists(), "selection insertion must not submit a command")
        self.assertIn(source + "\n", terminal.get_text_format(Vte.Format.TEXT))
        self.assertIn("scrollback sentinel", terminal.get_text_format(Vte.Format.TEXT))
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD) == "startup clipboard baseline",
                        "terminal paste restores clipboard after transfer")
        self.pump_until(
            lambda: int(self.stats_fields()[1]["word_dispatches"]) ==
            dispatches + 1,
            "terminal selection reports a complete dispatch",
        )
        self.assertFalse(any(name in {"BackSpace", "Left", "Right", "Return"}
                             for _, name, _ in self.key_events),
                         "selection insertion sends no deletion, navigation or Enter")
        self.assertEqual(self.desktop_source_role(), final_group)
        self.assertEqual(self.keyboard_group(), final_group)
        self.harness.type_word("f")
        self.pump_until(
            lambda: "prefix" + transformed + next_character
            in terminal.get_text_format(Vte.Format.TEXT),
            "next physical terminal key uses final layout",
        )
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() ==
                        ("prefix" + transformed + next_character + "\n").encode(),
                        "exact canonical PTY selection insertion")
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), source)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_vte_selection_case_inserts_without_deleting_scrollback(self) -> None:
        self.assert_vte_selection_inserts("AbC", "aBc", (KEY_LEFTALT,))

    def test_vte_selection_layout_inserts_without_deleting_scrollback(self) -> None:
        self.assert_vte_selection_inserts("ghbdtn", "привет", (KEY_LEFTSHIFT,),
                                          recent_clicks=1, final_group=1,
                                          next_character="а")

    def test_vte_selection_layout_after_recent_click_preserves_exact_selection(self) -> None:
        self.assert_vte_selection_inserts("ghbdtn", "привет", (KEY_LEFTSHIFT,),
                                          recent_clicks=2, final_group=1,
                                          next_character="а")

    def test_vte_selection_translit_has_full_modifier_priority(self) -> None:
        self.assert_vte_selection_inserts("привет", "privet", (KEY_LEFTCTRL, KEY_LEFTALT, KEY_LEFTSHIFT))

    def test_vte_selection_change_before_paste_preserves_input_and_recovers(self) -> None:
        terminal, received = self.prepare_vte_line_editor("AbC")
        daemon_pid = self.harness.process.pid
        self.harness.type_word("prefix")
        self.pump_until(lambda: "prefix" in terminal.get_text_format(Vte.Format.TEXT),
                        "live PTY input before source change")
        self.select_vte_source_word(terminal, "AbC")
        markers = {
            name: pathlib.Path("/run", f"punto-e2e-{name}")
            for name in ("arm-after-paste-receipt", "after-paste-receipt",
                         "release-after-paste-receipt")
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(markers["release-after-paste-receipt"].touch,
                        mode=0o600, exist_ok=True)
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        refused = self.harness.diagnostic().count("Word edit dispatch status=1")
        markers["arm-after-paste-receipt"].touch(mode=0o600)
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(markers["after-paste-receipt"].exists,
                        "real terminal paste receipt before dispatch")
        self.assertFalse(markers["arm-after-paste-receipt"].exists())
        terminal.select_all()
        self.pump_until(lambda: "\n" in (self.selection_text(Gdk.SELECTION_PRIMARY) or ""),
                        "actual new multiline terminal selection")
        foreign = self.selection_text(Gdk.SELECTION_PRIMARY)
        before = terminal.get_text_format(Vte.Format.TEXT)
        markers["release-after-paste-receipt"].touch(mode=0o600)
        self.pump_until(lambda: self.harness.diagnostic().count(
            "Word edit dispatch status=1") > refused, "terminal source change refuses unsent paste")
        self.assertIn("rejection_stage=paste_context_before_dispatch", self.harness.diagnostic())
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), before)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), foreign)
        self.assertFalse(any(key in {"v", "V", "BackSpace", "Left", "Right", "Return"}
                             for key in keys))
        self.assertFalse(received.exists())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "unsent terminal paste restores clipboard")

        self.select_vte_source_word(terminal, "AbC")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "prefixaBc" in terminal.get_text_format(Vte.Format.TEXT),
                        "fresh terminal selection succeeds without restart")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "fresh terminal paste dispatch completes")
        self.harness.type_word("f")
        self.pump_until(lambda: "prefixaBcf" in terminal.get_text_format(Vte.Format.TEXT),
                        "next physical key after terminal recovery")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"prefixaBcf\n",
                        "exact recovered PTY input, without deletion")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "terminal recovery restores clipboard")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_vte_selection_focused_search_field_rejects_paste(self) -> None:
        search = Gtk.Entry()
        terminal, received = self.prepare_vte_line_editor("AbC", sibling=search)
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "AbC")
        search.grab_focus()
        self.pump_until(search.has_focus, "Find field focused in terminal window")
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "AbC")
        keys = []
        search.connect("key-press-event", lambda _w, e: keys.append(e.keyval) or False)
        start = len(self.harness.diagnostic())
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "Word edit dispatch status=" in self.harness.diagnostic()[start:],
                        "terminal selection command resolved")
        self.assertNotIn(Gdk.KEY_Insert, keys)
        self.assertEqual(search.get_text(), "")
        self.assertFalse(received.exists())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def check_vte_selection_late_receipt(
        self, *, switch_pane: bool, during_paste: bool = False,
        past_busy_budget: bool = False, probe_foreign_reader: bool = False,
        change_primary: Literal["before_press", "after_press"] | None = None,
    ) -> None:
        other = Vte.Terminal()
        terminal, received = self.prepare_vte_line_editor("AbC", sibling=other)
        daemon_pid = self.harness.process.pid
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "AbC")
        self.layout_shortcut.enabled = False
        other_before = other.get_text_format(Vte.Format.TEXT)
        terminal_before = terminal.get_text_format(Vte.Format.TEXT)
        held = []
        sibling_keys = []

        def hold_first_insert(_term, event) -> bool:
            if event.keyval == Gdk.KEY_Insert and not held:
                held.append(True)
                return True
            return False

        terminal.connect("key-press-event", hold_first_insert)
        other.connect(
            "key-press-event",
            lambda _term, event: sibling_keys.append(event.keyval) or False,
        )
        diag_start = len(self.harness.stderr)

        def dispatch_attempts():
            return self.harness.stderr.count(b"Word edit dispatch status=", diag_start)

        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: bool(held), "first Insert held without a receipt")
        if during_paste:
            self.assertTrue(terminal.has_focus())
            self.send_chord((KEY_LEFTALT,))
            self.pump_for(0.035)
            self.assertEqual(dispatch_attempts(), 0)
            if switch_pane:
                other.grab_focus()
                self.pump_until(other.has_focus, "sibling pane while buffered")
            self.pump_for(0.025)
            self.assertEqual(dispatch_attempts(), 0)
            self.pump_until(
                dispatch_attempts,
                "first command returned while still awaiting a receipt",
            )
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "AbC")
            self.assertNotIn("aBc", terminal.get_text_format(Vte.Format.TEXT))
        else:
            self.pump_until(
                dispatch_attempts,
                "first command returned while still awaiting a receipt",
            )
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "AbC")
            self.assertNotIn("aBc", terminal.get_text_format(Vte.Format.TEXT))
            if change_primary == "before_press":
                self.select_vte_source_word(terminal, "Ab", row_text="AbC")
            self.send_chord((KEY_LEFTALT,))
            self.pump_for(0.047)
            self.assertTrue(terminal.has_focus())
            self.assertEqual(dispatch_attempts(), 1)
            if switch_pane:
                other.grab_focus()
                self.pump_until(other.has_focus, "sibling pane")
        if change_primary:
            def selection_queued():
                _, fields = self.stats_fields()
                return fields["pending_words"] == "1" and fields["raw_candidates"] == "0"

            self.pump_until(selection_queued, "second selection deferred behind pending receipt")
            if change_primary == "after_press":
                self.select_vte_source_word(terminal, "Ab", row_text="AbC")
            self.assertTrue(terminal.has_focus())
        if past_busy_budget:
            # Keep the original clipboard receipt open beyond the old 500 ms edit block.
            self.pump_for(.7)
            self.assertNotIn("aBc", terminal.get_text_format(Vte.Format.TEXT))
        if probe_foreign_reader:
            if change_primary == "after_press":
                with self.assertRaisesRegex(AssertionError, "not available"):
                    self.external_selection_text()
            else:
                self.assertEqual(self.external_selection_text(), "aBc")
                # A credited transfer would restore the clipboard after 250 ms of quiet.
                self.pump_for(0.35)
                self.assertEqual(self.external_selection_text(), "aBc")
            self.assertEqual(dispatch_attempts(), 1)
            self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), terminal_before)
        terminal.paste_clipboard()
        if not change_primary:
            self.pump_until(
                lambda: "aBc" in terminal.get_text_format(Vte.Format.TEXT),
                "first terminal received delayed paste content",
            )
        if switch_pane or change_primary == "after_press":
            self.pump_until(
                lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                == "startup clipboard baseline",
                "late receipt retired and restored clipboard",
            )
            if change_primary:
                self.pump_until(lambda: self.stats_fields()[1]["pending_words"] == "0",
                                "selection with changed PRIMARY settled")
                self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), terminal_before)
            else:
                self.pump_for(0.35)
                self.assertEqual(terminal.get_text_format(Vte.Format.TEXT).count("aBc"), 1)
            self.assertTrue((other if switch_pane else terminal).has_focus())
            self.assertEqual(other.get_text_format(Vte.Format.TEXT), other_before)
            self.assertEqual(
                [key for key in sibling_keys if key not in {Gdk.KEY_Alt_L, Gdk.KEY_Alt_R}],
                [],
            )
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY),
                             "Ab" if change_primary else "AbC")
            self.assertEqual(
                self.selection_text(Gdk.SELECTION_CLIPBOARD),
                "startup clipboard baseline",
            )
            self.assertFalse(received.exists())
            self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        if not switch_pane:
            if change_primary == "after_press":
                self.send_chord((KEY_LEFTALT,))
            expected = "aB" if change_primary else "aBcaBc"
            self.pump_until(
                lambda: expected in terminal.get_text_format(Vte.Format.TEXT),
                "second permitted selection reached original terminal pane",
            )
            self.pump_until(
                lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                "queued second terminal selection dispatch completed",
            )
            self.pump_until(
                lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                == "startup clipboard baseline",
                "same-pane queued selection restores clipboard",
            )
            if change_primary == "before_press":
                self.assertNotIn("aBc", terminal.get_text_format(Vte.Format.TEXT))
            self.assertTrue(terminal.has_focus())
            self.assertEqual(other.get_text_format(Vte.Format.TEXT), other_before)
            self.assertEqual(
                [key for key in sibling_keys if key not in {Gdk.KEY_Alt_L, Gdk.KEY_Alt_R}],
                [],
            )
            self.assertFalse(received.exists())
            self.harness.type_word("f")
            self.pump_until(
                lambda: expected + "а" in terminal.get_text_format(Vte.Format.TEXT),
                "normal terminal typing continues after second selection",
            )
            self.harness.send_key(KEY_ENTER)
            self.pump_until(
                lambda: received.exists() and received.read_bytes() == (expected + "а\n").encode(),
                "exact canonical PTY input after late receipt and second selection",
            )
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY),
                             "Ab" if change_primary else "AbC")
            self.assertEqual(
                self.selection_text(Gdk.SELECTION_CLIPBOARD),
                "startup clipboard baseline",
            )
        self.assertIn("AbC\n", terminal.get_text_format(Vte.Format.TEXT))
        self.assertIn("scrollback sentinel", terminal.get_text_format(Vte.Format.TEXT))
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_vte_selection_late_receipt_keeps_queued_pane(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=True)

    def test_vte_selection_late_receipt_same_pane_completes(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=False, probe_foreign_reader=True)

    def test_vte_selection_late_receipt_refuses_changed_primary(self) -> None:
        self.check_vte_selection_late_receipt(
            switch_pane=False, change_primary="after_press", probe_foreign_reader=True)

    def test_vte_selection_late_receipt_accepts_fresh_primary(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=False, change_primary="before_press")

    def test_vte_selection_receipt_after_busy_keeps_queued_pane(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=True, past_busy_budget=True)

    def test_vte_selection_receipt_after_busy_same_pane_completes(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=False, past_busy_budget=True)

    def test_vte_selection_during_paste_keeps_queued_pane(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=True, during_paste=True)

    def test_vte_selection_during_paste_same_pane_completes(self) -> None:
        self.check_vte_selection_late_receipt(switch_pane=False, during_paste=True)

    def delayed_origin_bridge(self):
        return self.stopped_fixture(self.session_bridge_process)

    @contextlib.contextmanager
    def stopped_fixture(self, process):
        namespace = os.readlink("/proc/self/ns/pid")
        self.assertNotEqual(namespace, os.environ["PUNTO_E2E_OUTER_PID_NAMESPACE"])
        self.assertEqual(os.readlink(f"/proc/{process.pid}/ns/pid"), namespace)
        self.assertIsNone(process.poll())
        peer = os.pidfd_open(process.pid)
        try:
            signal.pidfd_send_signal(peer, signal.SIGSTOP)
            yield
        finally:
            try:
                signal.pidfd_send_signal(peer, signal.SIGCONT)
            finally:
                os.close(peer)

    @contextlib.contextmanager
    def pending_pause(self, modifier: int, *, buffered: bool, stop_daemon: bool = True):
        self.harness.send_events([(EV_KEY, modifier, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.output_count(modifier) > 0, "modifier delivered")
        if not buffered:
            self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
            self.pump_for(0.04)
            yield
            return
        # Reading the repeat proves the press was accepted, even without SYN.
        daemon = self.harness.process
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_KEY, KEY_PAUSE, 2)])
        remaining = array.array("i", [1])
        end = time.monotonic() + 0.1
        while remaining[0] and time.monotonic() < end:
            fcntl.ioctl(daemon.stdin.fileno(), termios.FIONREAD, remaining)
        self.assertEqual(remaining[0], 0)
        with self.stopped_fixture(daemon) if stop_daemon else contextlib.nullcontext():
            yield
            self.pump_for(0.02)
            self.harness.send_events([(EV_SYN, SYN_REPORT, 0)])
        self.pump_for(0.12)

    def test_vte_selection_cold_origin_rejects_sibling(self) -> None:
        self.check_vte_selection_origin(delayed=True, restart=True)

    def test_vte_selection_buffered_origin_rejects_sibling(self) -> None:
        self.check_vte_selection_origin(delayed=False, buffered=True)

    def test_vte_selection_delayed_origin_rejects_sibling(self) -> None:
        self.check_vte_selection_origin(delayed=True)

    def test_vte_selection_held_hotkey_keeps_original_pane(self) -> None:
        self.check_vte_selection_origin(delayed=False)

    def check_vte_selection_origin(self, *, delayed: bool, restart: bool = False,
                                   buffered: bool = False) -> None:
        other = Vte.Terminal()
        terminal, _ = self.prepare_vte_line_editor("AbC", sibling=other)
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "AbC")
        self.layout_shortcut.enabled = False
        strikes = []
        other.connect("key-press-event",
                      lambda _term, event: strikes.append(event.keyval) or False)
        if restart:
            # Hold Alt so idle editor preparation cannot warm the new bridge.
            self.harness.send_events([(EV_KEY, KEY_LEFTALT, 1), (EV_SYN, SYN_REPORT, 0)])
            self.pump_until(lambda: self.output_count(KEY_LEFTALT) > 0, "Alt delivered")
            cls = self.__class__
            cls.session_bridge_process.terminate()
            cls.session_bridge_process.wait(timeout=2)
            cls.session_bridge_process = subprocess.Popen(
                [str(SESSION_BRIDGE)], env=cls.session_bridge_environment,
                stdout=subprocess.PIPE, stderr=None, text=True)
            self.pump_until(pathlib.Path("/run/user/0/punto/session-bridge.json").exists,
                            "new session bridge")
            self.pump_for(0.10)
        with contextlib.ExitStack() as stack:
            if delayed:
                stack.enter_context(self.delayed_origin_bridge())
            if restart:
                self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
                self.pump_for(0.018)
            else:
                stack.enter_context(self.pending_pause(KEY_LEFTALT, buffered=buffered))
                if not buffered and not delayed:
                    self.pump_for(0.08)
            other.grab_focus()
            self.pump_until(other.has_focus, "focused sibling pane")
            self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "AbC")
        if delayed:
            self.pump_for(0.14)
        self.harness.send_events([
            (EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0),
            (EV_KEY, KEY_LEFTALT, 0), (EV_SYN, SYN_REPORT, 0),
        ])
        self.pump_until(lambda: self.output_count(KEY_LEFTALT, 0) > 0, "Alt released")
        self.pump_for(0.25)
        self.assertNotIn(Gdk.KEY_Insert, strikes)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        terminal.grab_focus()
        self.pump_until(terminal.has_focus, "original pane active again")
        self.select_vte_source_word(terminal, "AbC")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "aBc" in terminal.get_text_format(Vte.Format.TEXT),
                        "fresh shortcut corrects the original pane")

    def test_vte_selection_sibling_focus_before_paste_refuses(self) -> None:
        other = Vte.Terminal()
        terminal, received = self.prepare_vte_line_editor("AbC", sibling=other)
        daemon_pid = self.harness.process.pid
        self.set_desktop_layout(1)
        self.select_vte_source_word(terminal, "AbC")
        self.layout_shortcut.enabled = False
        strikes = []
        other.connect(
            "key-press-event",
            lambda _term, event: strikes.append(event.keyval) or False,
        )
        terminal_before = terminal.get_text_format(Vte.Format.TEXT)
        other_before = other.get_text_format(Vte.Format.TEXT)
        markers = {
            name: pathlib.Path("/run", f"punto-e2e-{name}")
            for name in (
                "arm-before-paste-chord",
                "before-paste-chord",
                "release-before-paste-chord",
                "paste-chord-without-expiry",
            )
        }
        for marker in markers.values():
            marker.unlink(missing_ok=True)
            self.addCleanup(marker.unlink, missing_ok=True)
        self.addCleanup(
            markers["release-before-paste-chord"].touch,
            mode=0o600,
            exist_ok=True,
        )
        diagnostic_start = len(self.harness.diagnostic())
        markers["paste-chord-without-expiry"].touch(mode=0o600)
        markers["arm-before-paste-chord"].touch(mode=0o600)
        self.send_chord((KEY_LEFTALT,))
        try:
            self.pump_until(
                markers["before-paste-chord"].exists,
                "explicit terminal selection paste held at pre-chord barrier",
            )
            other.grab_focus()
            self.pump_until(other.has_focus, "sibling terminal pane has focus")
            self.pump_for(0.08)
        finally:
            markers["release-before-paste-chord"].touch(
                mode=0o600, exist_ok=True
            )
        self.pump_until(
            lambda: "Word edit dispatch status="
            in self.harness.diagnostic()[diagnostic_start:],
            "explicit terminal selection paste resolved",
        )
        self.pump_for(0.15)
        diagnostic = self.harness.diagnostic()[diagnostic_start:]
        self.assertIn("Word edit dispatch status=1", diagnostic)
        self.assertIn("rejection_stage=paste_submission", diagnostic)
        self.assertTrue(other.has_focus())
        self.assertEqual(strikes, [])
        self.assertEqual(
            terminal.get_text_format(Vte.Format.TEXT), terminal_before
        )
        self.assertEqual(other.get_text_format(Vte.Format.TEXT), other_before)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "AbC")
        self.assertFalse(received.exists())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.desktop_source_role(), 1)
        self.assertEqual(self.keyboard_group(), 1)
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
            == "startup clipboard baseline",
            "refused sibling selection paste restores clipboard",
        )
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def test_terminal_control_and_invalid_utf8_sources_refuse_and_recover(self) -> None:
        import gi

        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11

        terminal, received = self.prepare_vte_line_editor("AbC")
        daemon_pid = self.harness.process.pid
        self.harness.type_word("prefix")
        self.pump_until(lambda: "prefix" in terminal.get_text_format(Vte.Format.TEXT),
                        "live PTY prefix before invalid PRIMARY payloads")
        clipboard_owner = self.selection_owner("CLIPBOARD")
        owner = Gtk.Invisible()
        owner.realize()
        self.addCleanup(owner.destroy)
        utf8 = Gdk.Atom.intern("UTF8_STRING", False)
        Gtk.selection_add_target(owner, Gdk.SELECTION_PRIMARY, utf8, 0)
        payload = {"bytes": b""}
        requests = []

        def provide_bytes(_owner, data, _info, _time):
            requests.append(payload["bytes"])
            data.set(utf8, 8, payload["bytes"])

        owner.connect("selection-get", provide_bytes)
        keys = []
        terminal.connect("key-press-event", lambda _widget, event:
                         keys.append(Gdk.keyval_name(event.keyval)) or False)
        for label, raw in (
            ("tab", b"AbC\t"), ("cr", b"AbC\r"), ("escape", b"AbC\x1b[31m"),
            ("c1", "AbC\u009b".encode()), ("lone-c1-byte", b"AbC\x9b"),
            ("invalid-utf8", b"AbC\xf0(\x8c("), ("nul", b"AbC\x00"),
        ):
            with self.subTest(payload=label):
                payload["bytes"] = raw
                requests.clear()
                timestamp = GdkX11.x11_get_server_time(owner.get_window())
                self.assertTrue(Gtk.selection_owner_set(owner, Gdk.SELECTION_PRIMARY, timestamp))
                Gdk.flush()
                self.assertEqual(self.selection_owner(), owner.get_window().get_xid())
                before = terminal.get_text_format(Vte.Format.TEXT)
                rejected = self.harness.diagnostic().count("rejection_stage=terminal_source_text")
                self.send_chord((KEY_LEFTALT,))
                self.pump_until(lambda: self.harness.diagnostic().count(
                    "rejection_stage=terminal_source_text") > rejected,
                    "actual source encoding/control validation before transformation")
                self.assertIn(raw, requests, "daemon read the actual raw UTF8_STRING payload")
                self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), before)
                self.assertEqual(self.selection_owner(), owner.get_window().get_xid())
                self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
                self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
                self.assertFalse(received.exists())
                self.assertFalse(any(key in {"v", "V", "BackSpace", "Left", "Right", "Return"}
                                     for key in keys))

        owner.destroy()
        self.select_vte_source_word(terminal, "AbC")
        self.send_chord((KEY_LEFTALT,))
        self.pump_until(lambda: "prefixaBc" in terminal.get_text_format(Vte.Format.TEXT),
                        "valid selection after all payload refusals, same daemon")
        self.pump_until(lambda: self.stats_fields()[1]["word_dispatches"] == "1",
                        "valid terminal transfer completes")
        self.harness.type_word("f")
        self.pump_until(lambda: "prefixaBcf" in terminal.get_text_format(Vte.Format.TEXT),
                        "physical key after terminal payload recovery")
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"prefixaBcf\n",
                        "exact recovered canonical PTY bytes")
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_CLIPBOARD)
                        == "startup clipboard baseline", "payload recovery restores clipboard")
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertIsNone(self.harness.process.poll())

    def assert_vte_selection_transform_is_rejected(
        self, missing_class: bool, clipboard_sentinel: str
    ) -> None:
        terminal, received = self.prepare_vte_line_editor()
        self.harness.type_word("prefix")
        self.pump_until(lambda: "prefix" in terminal.get_text_format(Vte.Format.TEXT), "real terminal input before rejected selection")
        xid = self.window.get_window().get_xid()
        if missing_class:
            self.select_vte_source_word(terminal, "AbC")
            subprocess.run(["xprop", "-display", self.x11.display, "-id", str(xid), "-remove", "WM_CLASS"],
                           check=True, timeout=3)
            wm_class = subprocess.run(["xprop", "-display", self.x11.display, "-id", str(xid), "WM_CLASS"],
                                      check=True, capture_output=True, text=True, timeout=3).stdout
            self.assertIn("not found", wm_class)
        else:
            terminal.select_all()
            self.pump_until(terminal.get_has_selection, "real multiline VTE selection")
        primary_before = self.selection_text(Gdk.SELECTION_PRIMARY)
        self.assertIsNotNone(primary_before, "VTE selection must own PRIMARY")
        if missing_class:
            self.assertEqual(primary_before, "AbC")
        else:
            self.assertIn("\n", primary_before)
            self.assertIn("AbC", primary_before)
        terminal_before = terminal.get_text_format(Vte.Format.TEXT)
        key_events = []
        terminal.connect("key-press-event", lambda _widget, event: key_events.append(Gdk.keyval_name(event.keyval)) or False)
        self.set_selection(Gdk.SELECTION_CLIPBOARD, clipboard_sentinel)
        before = self.harness.relay.snapshot()
        self.harness.hotkey(KEY_LEFTALT, repeat=True)
        self.pump_until(lambda: "Word edit dispatch status=0" in self.harness.diagnostic(), "terminal selection pre-dispatch rejection")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(terminal.get_text_format(Vte.Format.TEXT), terminal_before)
        self.assertFalse(received.exists(), "rejected selection must not submit terminal input")
        self.assertFalse(any(key in {"v", "V", "BackSpace", "Left", "Right", "Return"} for key in key_events))
        self.assertEqual(self.output_count(KEY_C), 0)
        self.assertEqual(self.output_count(KEY_V), 0)
        self.assertEqual(self.output_count(KEY_PAUSE), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), primary_before)
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            clipboard_sentinel,
        )
        after = self.harness.relay.snapshot()
        self.assertGreater(len(after), len(before))
        mutating_codes = {KEY_C, KEY_V, KEY_LEFT, KEY_RIGHT, KEY_BACKSPACE, KEY_PAUSE}
        self.assertFalse(
            any(
                event_type == EV_KEY and event_code in mutating_codes
                for _, event_type, event_code, _ in after[len(before) :]
            ),
            "terminal/unknown pre-dispatch skip emitted a mutating key",
        )
        self.harness.send_key(KEY_ENTER)
        self.pump_until(lambda: received.exists() and received.read_bytes() == b"prefix\n",
                        "rejected transformation preserves exact canonical PTY input")

    def test_vte_selection_transform_is_rejected_before_dispatch(self) -> None:
        self.assert_vte_selection_transform_is_rejected(
            False, "vte clipboard sentinel"
        )

    def test_custom_vte_unknown_wm_class_is_rejected_before_dispatch(self) -> None:
        self.assert_vte_selection_transform_is_rejected(
            True, "custom vte clipboard sentinel"
        )

    def test_output_epipe_before_action_leaves_gtk_state_untouched(self) -> None:
        self.entry.set_text("untouched")
        self.entry.set_position(len("untouched"))
        self.entry.select_region(0, len("untouched"))
        self.set_selection(Gdk.SELECTION_CLIPBOARD, "epipe clipboard sentinel")
        self.pump_until(
            lambda: self.selection_text(Gdk.SELECTION_PRIMARY) == "untouched",
            "native PRIMARY before output failure",
        )

        self.harness.send_events([(EV_KEY, KEY_LEFTALT, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(
            lambda: any(
                phase == "press" and name == "Alt_L"
                for phase, name, _ in self.key_events
            ),
            "modifier delivery before output failure",
        )
        self.harness.break_output()

        self.harness.send_events(
            [
                (EV_KEY, KEY_PAUSE, 1),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_PAUSE, 2),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_PAUSE, 0),
                (EV_SYN, SYN_REPORT, 0),
                (EV_KEY, KEY_LEFTALT, 0),
                (EV_SYN, SYN_REPORT, 0),
            ]
        )
        self.pump_until(
            lambda: self.harness.process.poll() is not None,
            "EventLoop fail-closed exit after EPIPE",
        )
        self.assertNotEqual(self.harness.process.returncode, 0)
        self.assertEqual(self.entry.get_text(), "untouched")
        self.assertEqual(self.entry.get_position(), len("untouched"))
        self.assertEqual(self.entry.get_selection_bounds(), (0, len("untouched")))
        self.assertEqual(
            self.selection_text(Gdk.SELECTION_CLIPBOARD),
            "epipe clipboard sentinel",
        )
        self.assertEqual(self.selection_text(Gdk.SELECTION_PRIMARY), "untouched")
        self.assertEqual(self.output_count(KEY_C), 0)
        self.assertEqual(self.output_count(KEY_V), 0)

    def test_stuck_x11_probe_shutdown_exits_without_static_teardown(self) -> None:
        marker = pathlib.Path("/run/punto-e2e-stuck-probe-ready")
        marker.unlink(missing_ok=True)
        environment = os.environ.copy()
        environment["PUNTO_E2E_STUCK_PROBE"] = "1"
        process = subprocess.Popen(
            [str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )

        def stop_stuck_driver() -> None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            marker.unlink(missing_ok=True)

        self.addCleanup(stop_stuck_driver)
        self.pump_until(marker.exists, "stuck X11 probe entry")
        assert process.stdin is not None
        shutdown_started = time.monotonic()
        process.stdin.close()
        self.pump_until(
            lambda: process.poll() is not None,
            "bounded fail-fast shutdown for stuck X11 probe",
            timeout=4.5,
        )
        self.assertEqual(process.returncode, 3)
        self.assertLess(time.monotonic() - shutdown_started, 4.0)


class AccessibleContextGtkE2E(EventLoopGtkE2E):
    def test_accessible_late_keyboard_reply_cannot_revert_manual_layout(self):
        self.prepare_word_editor()
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "source word")
        prepared = self.harness.diagnostic().count("[punto-e2e] manual_prepared id=")
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 1), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.harness.diagnostic().count(
            "[punto-e2e] manual_prepared id=") > prepared,
            "manual candidate prepared before the independent idle read")
        ready, release = self.arm_keyboard_observation(hold=True)
        self.pump_until(lambda: ready.exists()
                        and (marker := ready.read_text()).endswith("\n")
                        and marker.strip().isdecimal(), "held idle keyboard request")
        held_request = int(ready.read_text())
        self.assertGreater(held_request, 0)
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.send_events([(EV_KEY, KEY_PAUSE, 0), (EV_SYN, SYN_REPORT, 0)])
        self.pump_until(lambda: self.entry.get_text() == "привет", "manual RU correction")
        self.assertEqual(self.keyboard_group(), 1)
        release.touch(mode=0o600)
        completed = f"[punto-e2e] keyboard_completed id={held_request} group=0 "
        self.pump_until(lambda: completed in self.harness.diagnostic(),
                        "valid old EN sample delivered after the RU edit")
        self.assertIn(completed + "current=1", self.harness.diagnostic())
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.send_chord((KEY_LEFTCTRL,), KEY_Z)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "same-process exact undo")
        self.assertEqual(self.keyboard_group(), 0)
        self.harness.type_word("f")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtnf", "next EN physical key")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "2")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_PAUSE):
            self.assertFalse(self.key_is_down(key))

    def accessible_call(self, method, parameters, reply_type):
        descriptor = json.loads(pathlib.Path(
            "/run/user/0/punto/session-bridge.json").read_text(encoding="ascii"))
        if not hasattr(self, "accessible_peer"):
            self.accessible_peer = Gio.DBusConnection.new_for_address_sync(
                "unix:path=" + descriptor["socket_path"],
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None)
            self.addCleanup(self.accessible_peer.close_sync, None)
        result = []
        def completed(connection, response, _data):
            try:
                result.append(connection.call_finish(response).unpack())
            except GLib.Error as error:
                result.append(error)
        self.accessible_peer.call(None, "/org/punto/Switcher/SessionBridge1",
            "org.punto.Switcher.SessionBridge1", method, parameters,
            GLib.VariantType(reply_type), Gio.DBusCallFlags.NONE, 300, None, completed, None)
        self.pump_until(lambda: result, method + " actual peer reply", timeout=0.4)
        if isinstance(result[0], GLib.Error):
            raise result[0]
        return result[0]

    def observe_editor(self, token="", exact=(-1, -1, ""), pid=None, expired=False):
        helper = self.real_layout_bridge or self.helper_layout_bridge
        reply = self.accessible_call("ObserveEditor", GLib.Variant("(sutsiis)", (
            helper.bound_helper, pid or os.getpid(),
            GLib.get_monotonic_time() + (-1 if expired else 300_000), token, *exact)),
            "(ustssottuiiiiiss)")
        self.assertEqual(reply[1], helper.bound_helper)
        return reply

    def assert_accessible_initial_selection_readiness(self, change_focus=False):
        self.prepare_word_editor()
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text='other')
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.set_text('before ghbdtn after')
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, 'initial owned entry focus')
        origin = self.ready_editor(os.getpid())
        self.entry.set_position(0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.assertEqual(self.entry.get_selection_bounds(), (), 'initial native selection is collapsed')
        self.assertEqual(self.entry.get_position(), 0)
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        daemon, helper_pid = self.harness.process.pid, self.session_bridge_process.pid
        changed = []
        called = GLib.get_monotonic_time()
        def delayed_selection():
            changed.append(GLib.get_monotonic_time())
            if change_focus:
                other.grab_focus()
                other.select_region(0, 5)
            else:
                self.entry.select_region(7, 13)
            return False
        timer = GLib.timeout_add(15, delayed_selection)
        self.addCleanup(lambda: None if changed else GLib.source_remove(timer))
        helper = self.real_layout_bridge or self.helper_layout_bridge
        def observe():
            return self.accessible_call('ObserveSelection', GLib.Variant('(sutsiiss)', (
                helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000,
                '', -1, -1, '', '')), '(ustssottuiiiiisss)')
        observed = observe()
        self.assertTrue(changed, 'selection changes after the observation has begun')
        self.assertGreater(changed[0], called)
        if change_focus:
            self.assertEqual(observed[0], 2, 'readiness wait must not retarget the other entry')
            self.assertEqual(observed[15], '')
            self.assertTrue(other.has_focus())
        else:
            self.assertEqual(observed[0], 0)
            self.assertEqual(observed[4:7], origin[4:7], 'same provider, child and focus generation')
            self.assertEqual(observed[10:15], (7, 13, 7, 13, hashlib.sha256(b'ghbdtn').hexdigest()))
            self.assertTrue(observed[16], 'native selection identity remains required')
            self.entry.set_position(0)
            empty = observe()
            self.assertEqual(empty[0], 0)
            self.assertEqual(empty[12], empty[13], 'bounded retries never invent a selected range')
            self.assertEqual(empty[14], hashlib.sha256(b'').hexdigest())
        self.assertEqual((self.entry.get_text(), other.get_text()), ('before ghbdtn after', 'other'))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.harness.process.pid, daemon)
        self.assertEqual(self.session_bridge_process.pid, helper_pid)
        self.assertEqual(self.stats_fields()[1]['word_dispatches'], '0')

    def test_accessible_selection_changes_during_metadata(self):
        import gi
        gi.require_version("Atk", "1.0")
        from gi.repository import Atk

        class DelayedSelection(Gtk.EntryAccessible, Atk.Text):
            __gtype_name__ = "PuntoSelectionDuringMetadata"

            def do_get_caret_offset(self):
                entry = self.get_widget()
                if entry is None:
                    return -1
                position = entry.get_position()
                if getattr(entry, "armed", False):
                    entry.armed = False
                    entry.select_region(7, 13)
                return position

        class Entry(Gtk.Entry):
            __gtype_name__ = "PuntoSelectionDuringReadEntry"

        Entry.set_accessible_type(DelayedSelection)
        self.prepare_word_editor()
        self.window.remove(self.entry)
        self.entry = Entry()
        self.entry.set_text("before ghbdtn after")
        self.entry.set_position(0)
        self.window.add(self.entry)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "initial editor focused")
        self.entry.set_position(0)
        origin = self.ready_editor(os.getpid())
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.entry.get_position(), 0)
        helper = self.real_layout_bridge or self.helper_layout_bridge
        self.entry.armed = True
        observed = self.accessible_call('ObserveSelection', GLib.Variant('(sutsiiss)', (
            helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000,
            '', -1, -1, '', '')), '(ustssottuiiiiisss)')
        self.assertFalse(self.entry.armed)
        self.assertEqual(observed[0], 0)
        self.assertEqual(observed[4:7], origin[4:7])
        self.assertEqual(observed[10:15], (7, 13, 7, 13, hashlib.sha256(b'ghbdtn').hexdigest()))
        self.assertTrue(observed[16])
        self.assertEqual(self.entry.get_selection_bounds(), (7, 13))
        self.assertEqual(self.stats_fields()[1]['word_dispatches'], '0')

    def test_accessible_initial_selection_waits_for_native_readiness(self):
        self.assert_accessible_initial_selection_readiness()

    def test_accessible_initial_selection_wait_does_not_retarget_focus(self):
        self.assert_accessible_initial_selection_readiness(change_focus=True)

    def start_accessible_provider(self):
        code = (
            "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk,GdkX11; "
            "Gtk.init([]); w=Gtk.Window(); e=Gtk.Entry(); w.add(e); w.show_all(); e.grab_focus(); "
            "print(w.get_window().get_xid(),flush=True); "
            "e.connect('changed',lambda widget: print(widget.get_text(),flush=True)); Gtk.main()")
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        def stop():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=2)
        self.addCleanup(stop)
        self.pump_until(lambda: select.select([process.stdout], [], [], 0)[0],
                        "real accessibility provider realization")
        xid = process.stdout.readline().strip()
        self.xdo("windowfocus", "--sync", xid)
        self.publish_active_window(int(xid))
        return process

    def ready_editor(self, pid):
        observations = []
        def registered_and_focused():
            observations.append(self.observe_editor(pid=pid))
            return observations[-1][0] == 0
        self.pump_until(registered_and_focused, "provider registration and settled focus",
                        timeout=1.0)
        return observations[-1]

    def test_accessible_more_than_32_applications_corrects_and_recovers(self):
        self.prepare_word_editor()
        daemon_pid, helper_pid = self.harness.process.pid, self.session_bridge_process.pid
        daemon_start, helper_start = process_start_time(daemon_pid), process_start_time(helper_pid)
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        children = []

        def stop_children():
            for child in children:
                if child.poll() is None:
                    child.terminate()
            deadline = time.monotonic() + 3
            while any(child.poll() is None for child in children) and time.monotonic() < deadline:
                time.sleep(.01)
            for child in children:
                if child.poll() is None:
                    child.kill()
            for child in children:
                child.wait(timeout=1)

        self.addCleanup(stop_children)
        code = (
            "import gi;gi.require_version('Gtk','3.0');from gi.repository import Gtk;"
            "Gtk.init([]);w=Gtk.Window();w.set_accept_focus(False);"
            "w.add(Gtk.Entry(text='registry fixture'));w.show_all();Gtk.main()")
        for _ in range(33):
            children.append(subprocess.Popen([sys.executable, '-c', code],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        child_pids = {child.pid for child in children}
        self.assertEqual(len(child_pids), 33)
        self.assertNotIn(os.getpid(), child_pids)
        session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        address = session.call_sync('org.a11y.Bus', '/org/a11y/bus', 'org.a11y.Bus',
            'GetAddress', None, GLib.VariantType('(s)'),
            Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
        bus = Gio.DBusConnection.new_for_address_sync(address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
            Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.addCleanup(bus.close_sync, None)
        registered = []

        def all_children_registered():
            self.assertTrue(all(child.poll() is None for child in children), 'owned GTK child exited')
            applications = bus.call_sync('org.a11y.atspi.Registry',
                '/org/a11y/atspi/accessible/root', 'org.a11y.atspi.Accessible', 'GetChildren',
                None, GLib.VariantType('(a(so))'), Gio.DBusCallFlags.NO_AUTO_START,
                300, None).unpack()[0]
            pids = {bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
                GLib.Variant('(s)', (provider,)), GLib.VariantType('(u)'),
                Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
                for provider, _path in applications}
            registered[:] = [len(applications), pids]
            return child_pids | {os.getpid()} <= pids

        self.pump_until(all_children_registered, '33 real independent GTK applications registered',
                        timeout=20)
        self.assertGreater(registered[0], 32)
        print(f'[punto-e2e] application_registry_count={registered[0]} '
              f'owned_children={len(child_pids)} target_pid={os.getpid()}', flush=True)
        xid = self.window.get_window().get_xid()
        self.xdo('windowfocus', '--sync', str(xid))
        self.publish_active_window(xid)
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, 'original GTK target remains focused')
        origin = self.ready_editor(os.getpid())
        self.assertEqual(origin[8], os.getpid(), 'real target provider, not a registry sibling')
        self.harness.type_word('ghbdtn')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'привет ',
                        'automatic correction with more than 32 native applications')
        self.wait_word_dispatches(1, 'crowded-registry automatic correction dispatched')
        self.assertEqual(self.keyboard_group(), 1)
        self.harness.type_word('f')
        self.pump_until(lambda: self.entry.get_text() == 'привет а', 'next ordinary RU glyph')
        self.send_chord((KEY_LEFTCTRL,), LETTER_CODES['a'])
        self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == '', 'owned entry cleared')
        self.harness.send_key(KEY_PAUSE)
        self.wait_event_loop_idle('empty word refuses without poisoning the next operation')
        self.assertEqual(self.entry.get_text(), '')
        self.assertEqual(self.stats_fields()[1]['word_dispatches'], '1')
        self.harness.type_word('hello')
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == 'hello ',
                        'automatic correction recovers with all registry siblings alive')
        self.wait_word_dispatches(2, 'crowded-registry recovery dispatched')
        self.assertEqual(self.keyboard_group(), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertTrue(all(child.poll() is None for child in children))
        self.assertEqual((self.harness.process.pid, process_start_time(daemon_pid)),
                         (daemon_pid, daemon_start))
        self.assertEqual((self.session_bridge_process.pid, process_start_time(helper_pid)),
                         (helper_pid, helper_start))
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def prepare_accessible_range_probe(self):
        if not hasattr(type(self), "_range_probe_entry_type"):
            import gi
            gi.require_version("Atk", "1.0")
            from gi.repository import Atk

            class RangeProbe(Gtk.EntryAccessible, Atk.Text):
                __gtype_name__ = "PuntoE2ERangeProbeAccessible"

                def do_get_text(self, start, end):
                    widget = self.get_widget()
                    if widget is None:
                        return ""
                    text = widget.get_text()
                    result = text[start:] if end < 0 else text[start:end]
                    if widget.range_probe_mode:
                        widget.range_probe_calls += 1
                        call = widget.range_probe_calls
                        if widget.range_probe_mode == "settle" and call <= 3:
                            widget.select_region((1, 2, 0)[call - 1], 4)
                        elif widget.range_probe_mode == "churn":
                            widget.select_region(1 if call % 2 else 0, 4)
                        elif widget.range_probe_mode == "focus" and call == 1:
                            widget.range_probe_other.grab_focus()
                    return result

            class RangeEntry(Gtk.Entry):
                __gtype_name__ = "PuntoE2ERangeProbeEntry"

            RangeEntry.set_accessible_type(RangeProbe)
            type(self)._range_probe_entry_type = RangeEntry
        self.window.remove(self.entry)
        self.entry = type(self)._range_probe_entry_type()
        self.entry.range_probe_mode = ""
        self.entry.range_probe_calls = 0
        other = Gtk.Entry(text="other")
        self.entry.range_probe_other = other
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.entry.set_text("same")
        self.entry.connect("key-press-event", self._record_key, "press")
        self.entry.connect("key-release-event", self._record_key, "release")
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "range probe actual focus")
        self.entry.select_region(0, 4)
        source = self.ready_editor(os.getpid())
        self.assertEqual(source[10:15], (0, 4, 0, 4, hashlib.sha256(b"same").hexdigest()))
        self.addCleanup(setattr, self.entry, "range_probe_mode", "")
        return source, other

    def assert_accessible_range_probe(self, mode):
        source, other = self.prepare_accessible_range_probe()
        helper = self.real_layout_bridge or self.helper_layout_bridge
        helper_pid = self.session_bridge_process.pid
        helper_start = process_start_time(helper_pid)
        daemon_pid = self.harness.process.pid
        daemon_start = process_start_time(daemon_pid)
        clipboard = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        clipboard_owner = self.selection_owner("CLIPBOARD")
        self.assertIsNotNone(helper_start)
        self.assertIsNotNone(daemon_start)
        self.entry.range_probe_mode = mode
        # The shorter churn deadline remains below the existing 300ms RPC
        # ceiling, so the actual Expired reply can arrive before transport expiry.
        deadline = GLib.get_monotonic_time() + (100_000 if mode == "churn" else 300_000)
        print(f"[punto-e2e] range_probe_begin mode={mode} helper_pid={helper_pid} "
              f"deadline_us={deadline}", flush=True)
        try:
            observed = self.accessible_call("ObserveEditor", GLib.Variant("(sutsiis)", (
                helper.bound_helper, os.getpid(), deadline, source[15], -1, -1, "")),
                "(ustssottuiiiiiss)")
        finally:
            self.entry.range_probe_mode = ""
        print(f"[punto-e2e] range_probe_end mode={mode} helper_pid={helper_pid} "
              f"getter_calls={self.entry.range_probe_calls} status={observed[0]} "
              f"token_match={int(observed[15] == source[15])} "
              f"range_start={observed[12]} range_end={observed[13]} "
              f"range_sha256={observed[14]}", flush=True)
        self.assertEqual(observed[1], helper.bound_helper)
        if mode == "settle":
            self.assertEqual(observed[0], 0)
            self.assertGreaterEqual(self.entry.range_probe_calls, 4)
            self.assertLess(GLib.get_monotonic_time(), deadline)
            self.assertEqual(observed[2:7], source[2:7])
            self.assertEqual(observed[8], source[8])
            self.assertGreaterEqual(observed[7], source[7])
            self.assertLess(observed[7], deadline)
            self.assertEqual(observed[10:15], source[10:15])
            self.assertEqual(observed[15], source[15])
            self.assertEqual(self.entry.get_selection_bounds(), (0, 4))
        elif mode == "churn":
            self.assertEqual((observed[0], observed[15]), (3, ""))
            self.assertGreaterEqual(self.entry.range_probe_calls, 3)
            self.assertGreaterEqual(GLib.get_monotonic_time(), deadline)
        else:
            self.assertIn(observed[0], (2, 3))
            self.assertEqual(observed[15], "")
            self.assertGreaterEqual(self.entry.range_probe_calls, 1)
            self.assertTrue(other.has_focus())
        self.assertEqual((self.entry.get_text(), other.get_text()), ("same", "other"))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)
        self.assertIsNone(self.harness.process.poll())
        self.assertEqual(self.session_bridge_process.pid, helper_pid)
        self.assertEqual(process_start_time(helper_pid), helper_start)
        self.assertIsNone(self.session_bridge_process.poll())
        for key in (KEY_PAUSE, KEY_RIGHT, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
            self.assertEqual(self.output_count(key), 0)
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "range probe fresh recovery focus")
        self.entry.select_region(0, 4)
        fresh = self.ready_editor(os.getpid())
        self.assertEqual(fresh[0], 0)
        self.assertEqual(fresh[10:15], source[10:15])
        self.assertEqual((self.entry.get_text(), other.get_text()), ("same", "other"))
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard)
        self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
        self.assertEqual(process_start_time(helper_pid), helper_start)
        self.assertEqual(process_start_time(daemon_pid), daemon_start)

    def test_accessible_three_range_changes_settle_within_original_deadline(self):
        self.assert_accessible_range_probe("settle")

    def test_accessible_continuous_range_changes_expire_and_recover(self):
        self.assert_accessible_range_probe("churn")

    def test_accessible_range_change_focus_drift_never_mints_authority(self):
        self.assert_accessible_range_probe("focus")

    def test_accessible_two_children_same_toplevel_and_focus_aba(self):
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="destination")
        box.pack_start(self.entry, True, True, 0); box.pack_start(other, True, True, 0)
        self.window.add(box); self.window.show_all()
        self.entry.set_text("source"); self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "source child focus")
        focus = self.xdo("getwindowfocus")
        source = self.ready_editor(os.getpid()); self.assertEqual(source[0], 0)
        self.assertEqual(source[8], os.getpid())
        other.grab_focus(); self.pump_until(other.has_focus, "destination child focus")
        self.assertEqual(self.observe_editor(source[15])[0], 2)
        destination = self.observe_editor(); self.assertEqual(destination[0], 0)
        self.assertNotEqual(destination[5], source[5])
        self.entry.grab_focus(); self.pump_until(self.entry.has_focus, "A/B/A returns to source")
        self.assertEqual(self.observe_editor(source[15])[0], 2)
        fresh = self.observe_editor(); self.assertEqual(fresh[0], 0)
        self.assertEqual(fresh[5], source[5]); self.assertNotEqual(fresh[15], source[15])
        self.assertGreater(fresh[6], source[6]); self.assertEqual(self.xdo("getwindowfocus"), focus)
        other.grab_focus(); self.pump_until(other.has_focus, "unqueried ABA B")
        self.entry.grab_focus(); self.pump_until(self.entry.has_focus, "unqueried ABA A")
        self.assertEqual(self.observe_editor(fresh[15])[0], 2)
        newest = self.observe_editor(); self.assertEqual(newest[0], 0)
        self.assertEqual(newest[5], fresh[5]); self.assertNotEqual(newest[15], fresh[15])
        self.assertEqual((self.entry.get_text(), other.get_text()), ("source", "destination"))

    def test_accessible_exact_native_range_stale_and_expired_are_readonly(self):
        text = "before ghbdtn after"; exact = (7, 13, hashlib.sha256(b"ghbdtn").hexdigest())
        self.entry.set_text(text); self.entry.select_region(7, 13)
        observed = self.ready_editor(os.getpid()); self.assertEqual(observed[0], 0)
        self.assertEqual(observed[9], self.entry.get_position())
        self.assertEqual(observed[10:15], (7, 13, *exact))
        verified = self.observe_editor(observed[15], exact); self.assertEqual(verified[0], 0)
        self.assertEqual(verified[15], observed[15])
        stale = self.observe_editor(observed[15], (7, 13, "00" * 32))
        self.assertEqual((stale[0], stale[15]), (2, ""))
        expired = self.observe_editor(observed[15], exact, expired=True)
        self.assertEqual((expired[0], expired[15]), (3, ""))
        self.assertEqual((self.entry.get_text(), self.entry.get_selection_bounds()), (text, (7, 13)))
        self.assertEqual(self.output_count(KEY_RIGHT), 0)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        self.assertEqual(self.keyboard_locks(), 0)

    def assert_accessible_prebinding_focus(self, bound):
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL); other = Gtk.Entry(text="same")
        for entry in (self.entry, other):
            box.pack_start(entry, True, True, 0)
            entry.set_text("same"); entry.select_region(0, 4)
        self.window.add(box); self.window.show_all(); self.entry.grab_focus()
        source = self.ready_editor(os.getpid()); process = self.harness.process
        selection_before = (self.entry.get_selection_bounds(), other.get_selection_bounds())
        pid, started = process.pid, process_start_time(process.pid)
        self.assertIsNone(process.poll()); self.assertIsNotNone(started); self.assertNotEqual(pid, os.getpid())
        namespace = os.readlink("/proc/self/ns/pid")
        self.assertEqual(os.readlink(f"/proc/{pid}/ns/pid"), namespace)
        self.assertNotEqual(namespace, os.environ["PUNTO_E2E_OUTER_PID_NAMESPACE"])
        def resume():
            if process.poll() is None:
                self.assertEqual(process_start_time(pid), started)
                os.kill(pid, signal.SIGCONT)
        self.addCleanup(resume)
        os.kill(pid, signal.SIGSTOP)
        resume_registry = None
        try:
            def idle_read_retired():
                try:
                    observed = self.observe_editor(source[15])
                except GLib.Error as error:
                    if Gio.DBusError.get_remote_error(error) != "org.punto.Switcher.Error.Busy":
                        raise
                    return False
                if observed[0] == 1:
                    return False
                self.assertEqual(observed[0], 0)
                return True
            self.pump_until(idle_read_retired, "prior idle observation retired", timeout=0.4)
            session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            address = session.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus",
                "GetAddress", None, GLib.VariantType("(s)"),
                Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
            bus = Gio.DBusConnection.new_for_address_sync(address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
                Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
            self.addCleanup(bus.close_sync, None)
            provider, sender = source[4], bus.get_unique_name()
            helper_pid = self.session_bridge_process.pid
            self.assertIsNone(self.session_bridge_process.poll())
            self.assertTrue(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"))
            def registry_bus_call(method, parameters, reply_type):
                return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                    method, parameters, GLib.VariantType(reply_type),
                    Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
            registry_owner = registry_bus_call("GetNameOwner",
                GLib.Variant("(s)", ("org.a11y.atspi.Registry",)), "(s)")
            self.assertEqual(registry_owner, source[3])
            registry_pid = registry_bus_call("GetConnectionUnixProcessID",
                GLib.Variant("(s)", (registry_owner,)), "(u)")
            self.assertGreater(registry_pid, 1); self.assertNotIn(registry_pid, (os.getpid(), helper_pid, pid))
            registry_proc = pathlib.Path("/proc", str(registry_pid)); registry_start = process_start_time(registry_pid)
            self.assertIsNotNone(registry_start)
            registry_pidfd = os.pidfd_open(registry_pid); self.addCleanup(os.close, registry_pidfd)
            self.assertEqual(os.readlink(registry_proc / "ns/pid"), namespace)
            self.assertEqual(os.readlink(registry_proc / "exe"), str(pathlib.Path("/usr/libexec/at-spi2-registryd").resolve(strict=True)))
            self.assertEqual(registry_bus_call("GetConnectionUnixUser",
                GLib.Variant("(s)", (registry_owner,)), "(u)"), os.geteuid())
            uid_line = next(line for line in (registry_proc / "status").read_text().splitlines() if line.startswith("Uid:"))
            self.assertEqual(uid_line.split()[1:], [str(os.geteuid())] * 4)
            self.assertEqual(process_start_time(registry_pid), registry_start)
            def resume_registry(): signal.pidfd_send_signal(registry_pidfd, signal.SIGCONT, None, 0)
            self.addCleanup(resume_registry)
            monitor = subprocess.Popen(["dbus-monitor", "--address", address, "--profile",
                f"type='method_call',destination='{registry_owner}',path='/org/a11y/atspi/accessible/root',interface='org.a11y.atspi.Accessible',member='GetChildren'",
                f"type='method_return',sender='{registry_owner}'",
                f"type='signal',sender='{provider}',path='{source[5]}',interface='org.a11y.atspi.Event.Object',member='StateChanged'",
                f"type='method_call',sender='{sender}',destination='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='GetId'"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            def stop_monitor():
                try:
                    if monitor.poll() is None:
                        monitor.terminate()
                    monitor.wait(timeout=2)
                finally:
                    os.set_blocking(monitor.stderr.fileno(), False)
                    try:
                        diagnostic = os.read(monitor.stderr.fileno(), 2048)
                    except BlockingIOError:
                        diagnostic = b""
                    if diagnostic:
                        print("[punto-e2e] monitor_stderr=" +
                              diagnostic.decode("ascii", errors="backslashreplace"), flush=True)
                    monitor.stdout.close(); monitor.stderr.close()
            self.addCleanup(stop_monitor)
            pending = bytearray()
            def profile_until(deadline, destination, interface, member, expected_sender=None, message_type="mc", path=None, reply_serial=None):
                while GLib.get_monotonic_time() < deadline:
                    while b"\n" in pending:
                        line, _, tail = pending.partition(b"\n"); pending[:] = tail; fields = line.decode("ascii").split("\t")
                        if (reply_serial is not None and len(fields) == 6 and
                                fields[0] == "mr" and fields[3] == expected_sender and
                                fields[5] == str(reply_serial)):
                            return GLib.get_monotonic_time(), fields[3], int(fields[2])
                        # --profile header: type timestamp serial sender destination path interface member.
                        if (len(fields) == 8 and fields[0] == message_type and
                                (fields[6], fields[7]) == (interface, member) and
                                (destination is None or fields[4] == destination) and
                                (path is None or fields[5] == path) and
                                (expected_sender is None or fields[3] == expected_sender)):
                            return GLib.get_monotonic_time(), fields[3], int(fields[2])
                    self.assertIsNone(monitor.poll(), "private AT-SPI monitor exited")
                    remaining = max(0, (deadline - GLib.get_monotonic_time()) / 1e6)
                    if select.select([monitor.stdout], [], [], remaining)[0]:
                        chunk = os.read(monitor.stdout.fileno(), 4096)
                        self.assertTrue(chunk, "private AT-SPI monitor closed")
                        pending.extend(chunk)
                return None
            handshake_deadline = GLib.get_monotonic_time() + 1_000_000; ready = None
            while ready is None and GLib.get_monotonic_time() < handshake_deadline:
                bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                    "org.freedesktop.DBus", "GetId", None, GLib.VariantType("(s)"),
                    Gio.DBusCallFlags.NO_AUTO_START, 300, None)
                ready = profile_until(min(handshake_deadline, GLib.get_monotonic_time() + 20_000),
                                      "org.freedesktop.DBus", "org.freedesktop.DBus", "GetId", sender)
            self.assertIsNotNone(ready, "actual GetId proves installed monitor match")
            helper = self.real_layout_bridge or self.helper_layout_bridge
            signal.pidfd_send_signal(registry_pidfd, signal.SIGSTOP, None, 0)
            self.pump_until(lambda: next(line for line in (registry_proc / "status").read_text().splitlines()
                            if line.startswith("State:")).split()[1] in ("T", "t"),
                            "owned private Registry stopped before measurement", timeout=0.4)
            if bound in ("preparation-priority", "foreground-priority"):
                old = os.environ.get("PUNTO_PREPARATION_OLD_COUNTERFACTUAL") == "1"
                prep_method = "ObserveEditorOrigin" if old else "PrepareEditorOrigin"
                if not old:
                    xml = self.accessible_peer.call_sync(
                        None, "/org/punto/Switcher/SessionBridge1",
                        "org.freedesktop.DBus.Introspectable", "Introspect", None,
                        GLib.VariantType("(s)"), Gio.DBusCallFlags.NONE, 300, None).unpack()[0]
                    self.assertIn('<method name="PrepareEditorOrigin">', xml,
                                  "candidate preparation API must exist; no fallback")
                descriptor = json.loads(pathlib.Path(
                    "/run/user/0/punto/session-bridge.json").read_text(encoding="ascii"))
                peers = [self.accessible_peer]
                for _ in range(2):
                    peer = Gio.DBusConnection.new_for_address_sync(
                        "unix:path=" + descriptor["socket_path"],
                        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None)
                    def close_peer(peer=peer):
                        if not peer.is_closed():
                            peer.close_sync(None)
                    self.addCleanup(close_peer)
                    peers.append(peer)
                clipboard_owner = self.selection_owner("CLIPBOARD")
                helper_start = process_start_time(helper_pid)
                self.assertIsNotNone(helper_start)
                replies = {}
                def submit(peer, label, method, budget):
                    deadline = GLib.get_monotonic_time() + budget
                    def completed(connection, response, _data):
                        try:
                            replies[label] = connection.call_finish(response).unpack()
                            print(f"[punto-e2e] observation_reply label={label} "
                                  f"status={replies[label][0]} at_us={GLib.get_monotonic_time()} "
                                  f"deadline_us={deadline}", flush=True)
                        except GLib.Error as error:
                            replies[label] = error
                    peer.call(None, "/org/punto/Switcher/SessionBridge1",
                        "org.punto.Switcher.SessionBridge1", method,
                        GLib.Variant("(suts)", (helper.bound_helper, os.getpid(), deadline, "")),
                        GLib.VariantType("(ustssottuiiiiiss)"), Gio.DBusCallFlags.NONE,
                        budget // 1000, None, completed, None)
                    return deadline
                def response(label, deadline, status):
                    self.pump_until(lambda: label in replies, label + " actual reply",
                                    timeout=max(0, (deadline - GLib.get_monotonic_time()) / 1e6))
                    self.assertLess(GLib.get_monotonic_time(), deadline)
                    reply = replies[label]
                    if isinstance(reply, GLib.Error):
                        raise reply
                    self.assertEqual((reply[0], reply[1]), (status, helper.bound_helper))
                    if status != 0:
                        self.assertEqual(reply[15], "")
                    return reply
                def arrived(deadline, label):
                    events = []
                    def query_arrived():
                        event = profile_until(min(deadline, GLib.get_monotonic_time() + 2_000),
                            registry_owner, "org.a11y.atspi.Accessible", "GetChildren",
                            path="/org/a11y/atspi/accessible/root")
                        if event is not None:
                            events.append(event)
                        self.assertNotIn(label, replies,
                                         f"{label} replied before Registry admission: {replies.get(label)}")
                        return bool(events)
                    self.pump_until(query_arrived, label + " actual GetChildren at stopped owned Registry",
                        timeout=max(0, (deadline - GLib.get_monotonic_time()) / 1e6))
                    event = events[0]
                    self.assertEqual(registry_bus_call("GetConnectionUnixProcessID",
                        GLib.Variant("(s)", (event[1],)), "(u)"), helper_pid)
                    self.assertLess(GLib.get_monotonic_time(), deadline)
                    print(f"[punto-e2e] observation_admitted label={label} "
                          f"helper_pid={helper_pid} serial={event[2]} at_us={event[0]} "
                          f"deadline_us={deadline}", flush=True)
                    return event
                prep_first = bound == "preparation-priority"
                initial_deadline = submit(peers[1], "initial",
                    prep_method if prep_first else "ObserveEditorOrigin",
                    100_000 if prep_first else 300_000)
                initial = arrived(initial_deadline, "initial")
                self.assertNotIn("initial", replies)
                if prep_first:
                    final_deadline = submit(peers[2], "fresh", "ObserveEditorOrigin", 300_000)
                    successor = arrived(final_deadline, "fresh")
                    self.assertNotEqual(successor[2], initial[2])
                    response("initial", initial_deadline, 2)
                    self.assertNotIn("fresh", replies)
                    peers[1].close_sync(None)
                    label = "fresh"
                else:
                    prep_deadline = submit(peers[0], "preparation", prep_method, 100_000)
                    response("preparation", prep_deadline, 1)
                    refused_deadline = submit(peers[2], "foreground", "ObserveEditorOrigin", 300_000)
                    response("foreground", min(refused_deadline, initial_deadline), 1)
                    self.assertNotIn("initial", replies)
                    final_deadline, label = initial_deadline, "initial"
                self.assertEqual(process_start_time(registry_pid), registry_start)
                resume_registry()
                late = []
                def initial_provider_replied():
                    event = profile_until(min(final_deadline, GLib.get_monotonic_time() + 2_000),
                        None, None, None, registry_owner, reply_serial=initial[2])
                    if event is not None:
                        late.append(event)
                    return bool(late)
                self.pump_until(initial_provider_replied, "actual original Registry reply after resume",
                    timeout=max(0, (final_deadline - GLib.get_monotonic_time()) / 1e6))
                fresh = response(label, final_deadline, 0)
                self.assertEqual((fresh[3], fresh[4], fresh[5], fresh[8]),
                                 (registry_owner, provider, source[5], os.getpid()))
                self.assertEqual(fresh[9:15], (-1, -1, -1, -1, -1, ""))
                self.assertGreaterEqual(fresh[6], source[6])
                self.assertTrue(fresh[15])
                self.assertEqual((self.entry.get_text(), other.get_text()), ("same", "same"))
                self.assertEqual((self.entry.get_selection_bounds(), other.get_selection_bounds()),
                                 selection_before)
                self.assertEqual(self.selection_owner("CLIPBOARD"), clipboard_owner)
                self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
                self.assertEqual(process_start_time(pid), started)
                self.assertEqual(process_start_time(helper_pid), helper_start)
                self.assertIsNone(process.poll()); self.assertIsNone(self.session_bridge_process.poll())
                self.assertEqual(self.output_count(KEY_V), 0)
                for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
                    self.assertFalse(self.key_is_down(key))
                print(f"[punto-e2e] observation_priority mode={bound} old={int(old)} "
                      f"helper_pid={helper_pid} initial_serial={initial[2]} "
                      f"late_serial={late[0][2]} status={fresh[0]}", flush=True)
                return
            called = GLib.get_monotonic_time(); deadline = called + 300_000
            token = source[15] if bound == "token" else ""
            method, signature, values = "ObserveEditorOrigin", "(suts)", (
                helper.bound_helper, os.getpid(), deadline, token)
            if bound == "range":
                method, signature = "ObserveEditor", "(sutsiis)"
                values += (0, 4, hashlib.sha256(b"same").hexdigest())
            result = []
            def completed(connection, response, _data):
                try:
                    result.append(connection.call_finish(response).unpack())
                except GLib.Error as error:
                    result.append(error)
            self.accessible_peer.call(None, "/org/punto/Switcher/SessionBridge1",
                "org.punto.Switcher.SessionBridge1", method, GLib.Variant(signature, values),
                GLib.VariantType("(ustssottuiiiiiss)"), Gio.DBusCallFlags.NONE,
                300, None, completed, None)
            arrived = profile_until(deadline, registry_owner, "org.a11y.atspi.Accessible", "GetChildren",
                                    path="/org/a11y/atspi/accessible/root")
            self.assertIsNotNone(arrived, "bootstrap query arrived at paused private Registry")
            arrived, phase_owner, serial = arrived
            actual_pid = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "GetConnectionUnixProcessID", GLib.Variant("(s)", (phase_owner,)),
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
            self.assertEqual(actual_pid, helper_pid, "GetChildren sender is the owned helper")
            other.grab_focus(); other.select_region(0, 4); focused = GLib.get_monotonic_time()
            self.assertTrue(other.has_focus(), "real B focus established before GTK dispatch")
            focus_events = []
            def focus_emitted():
                event = profile_until(min(deadline, GLib.get_monotonic_time() + 2_000), None,
                    "org.a11y.atspi.Event.Object", "StateChanged", provider, "sig", source[5])
                if event is not None: focus_events.append(event)
                return bool(focus_events)
            self.pump_until(focus_emitted, "real old A state signal before Registry resume",
                            timeout=max(0, (deadline - GLib.get_monotonic_time()) / 1e6))
            self.assertLess(GLib.get_monotonic_time(), deadline); resume_registry()
            self.pump_until(lambda: result, "single prebinding observation reply", timeout=0.4)
            if isinstance(result[0], GLib.Error):
                raise result[0]
            print(f"[punto-e2e] prebinding_phase bound={bound} pid={os.getpid()} "
                  f"helper_pid={helper_pid} serial={serial} called_us={called} bootstrap_us={arrived} focus_us={focused} "
                  f"event_us={focus_events[0][0]} event_serial={focus_events[0][2]} "
                  f"reply_us={GLib.get_monotonic_time()} status={result[0][0]}", flush=True)
            self.assertEqual(result[0][0], 0 if bound == "fresh" else 2)
            if bound == "fresh":
                self.assertEqual((result[0][1], result[0][4], result[0][8]),
                                 (helper.bound_helper, provider, os.getpid()))
                self.assertNotEqual(result[0][5], source[5])
                self.assertGreater(result[0][6], source[6])
            else: self.assertEqual(result[0][15], "")
            self.assertEqual((self.entry.get_text(), other.get_text()), ("same", "same"))
            self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        finally:
            try:
                if resume_registry is not None: resume_registry()
            finally: resume()

    def test_accessible_prebinding_fresh_focus_observation(self):
        self.assert_accessible_prebinding_focus("fresh")

    def test_accessible_prebinding_expected_token_rejects_focus_change(self):
        self.assert_accessible_prebinding_focus("token")

    def test_accessible_prebinding_expected_range_without_token_rejects_focus_change(self):
        self.assert_accessible_prebinding_focus("range")

    def test_accessible_preparation_yields_to_fresh_origin_and_old_peer_close_is_scoped(self):
        self.assert_accessible_prebinding_focus("preparation-priority")

    def test_accessible_foreground_refuses_preparation_and_second_foreground(self):
        self.assert_accessible_prebinding_focus("foreground-priority")

    def test_automatic_history_cannot_cross_identical_child_fields(self):
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="ghbdtn")
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box); self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "origin child before physical typing")
        source = self.observe_editor(); self.assertEqual(source[0], 0)
        x11_focus = self.xdo("getwindowfocus")
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtn")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "physical origin word")
        other.grab_focus(); other.set_position(-1)
        self.pump_until(other.has_focus, "programmatic identical destination")
        self.assertEqual(self.xdo("getwindowfocus"), x11_focus)
        self.assertEqual(self.observe_editor(source[15])[0], 2)
        self.assertEqual(self.observe_editor()[0], 0)
        Gtk.Clipboard.get(Gdk.SELECTION_PRIMARY).clear()
        self.pump_until(lambda: self.selection_text(Gdk.SELECTION_PRIMARY) is None,
                        "no unrelated retained PRIMARY at the origin test seam")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: other.get_text().endswith(" "), "physical Space in destination")
        self.pump_for(0.35)
        self.assertEqual((self.entry.get_text(), other.get_text()), ("ghbdtn", "ghbdtn "))
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "0")
        self.assertEqual((self.output_count(KEY_SPACE, 1), self.output_count(KEY_SPACE, 0)), (1, 1))
        self.harness.type_word("ghbdtn")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: other.get_text() == "ghbdtn привет ", "fresh destination correction")
        self.assertEqual(self.entry.get_text(), "ghbdtn")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_accessible_word_start_is_bounded_to_a_verified_selection(self):
        helper = self.real_layout_bridge or self.helper_layout_bridge
        def observe(token, *, position=False):
            method = "ObserveWordPosition" if position else "ObserveWord"
            return self.accessible_call(method, GLib.Variant("(sutsiis)", (
                helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000,
                token, -1, -1, "")), "(ustssottuiiiiissyi)" if position else "(ustssottuiiiiissy)")
        word = "тест"
        for prefix, expected in (("", 1), ("a ", 1), ("я\t", 1), ("\u00a0", 1),
                                 ("🙂", 0), ("a-", 0), ("пре", 0)):
            with self.subTest(prefix=prefix):
                self.entry.set_text(prefix + word)
                self.entry.select_region(len(prefix), -1)
                token = self.ready_editor(os.getpid())[15]
                reply = observe(token)
                self.assertEqual(reply[0], 0)
                self.assertEqual(reply[12:], (len(prefix), len(prefix) + len(word),
                                 hashlib.sha256(word.encode()).hexdigest(), token, expected))
                span = observe(token, position=True)
                self.assertEqual(span[0], 0)
                self.assertEqual(span[9:], reply[9:] + (len(prefix + word),))
        for invalid in ("", "wrong-token"):
            self.assertNotEqual(observe(invalid)[0], 0)
            self.assertNotEqual(observe(invalid, position=True)[0], 0)
        self.entry.set_position(-1)
        self.assertNotEqual(observe(token)[0], 0)
        self.assertNotEqual(observe(token, position=True)[0], 0)

    def test_accessible_editable_terminal_origin_only_allows_echo_proof(self):
        from gi.repository import Atk
        self.entry.set_text("prompt ghbdtn")
        self.entry.set_position(-1)
        self.ready_editor(os.getpid())
        accessible = self.entry.get_accessible()
        accessible.set_role(Atk.Role.TERMINAL)
        self.assertTrue(accessible.ref_state_set().contains_state(Atk.StateType.EDITABLE))
        helper = self.real_layout_bridge or self.helper_layout_bridge
        origin = self.accessible_call("ObserveEditorOrigin", GLib.Variant("(suts)", (
            helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000, "")),
            "(ustssottuiiiiiss)")
        self.assertEqual(origin[0], 0)
        self.assertEqual(origin[9:15], (-1, -1, -1, -1, -1, ""))
        self.assertNotEqual(self.observe_editor(origin[15])[0], 0)
        def confirm(token: str, suffix: bytes = b"ghbdtn", caret: int = 0):
            return self.accessible_call("ConfirmTerminalWord", GLib.Variant("(sutsiis)", (
                helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000,
                token, caret, caret if not suffix else len(suffix),
                hashlib.sha256(suffix).hexdigest())),
                "(ustssottuiiiiiss)")

        self.assertNotEqual(confirm("")[0], 0)
        self.assertNotEqual(confirm("0" * 64)[0], 0)
        proof = confirm(origin[15])
        self.assertEqual(proof[0], 0)
        self.assertEqual(proof[15], origin[15])
        self.assertNotEqual(confirm(origin[15], b"")[0], 0)
        self.assertNotEqual(confirm(origin[15], b"", self.entry.get_position())[0], 0)
        self.assertEqual(self.entry.get_text(), "prompt ghbdtn")

        def finish_echo():
            self.entry.set_text("prompt ")
            self.entry.set_position(-1)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(35, finish_echo)
        caret = len("prompt ")
        boundary = confirm(origin[15], b"", caret)
        self.assertEqual(boundary[0], 0)
        self.assertEqual(boundary[9:14], (caret,) * 5)
        self.assertEqual(boundary[15], origin[15])
        self.assertEqual(self.entry.get_text(), "prompt ")
        wrong_digest = self.accessible_call("ConfirmTerminalWord", GLib.Variant("(sutsiis)", (
            helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000,
            origin[15], caret, caret, hashlib.sha256(b"other").hexdigest())),
            "(ustssottuiiiiiss)")
        self.assertNotEqual(wrong_digest[0], 0)

    def test_accessible_origin_has_no_range_authority(self):
        self.entry.set_text("before ghbdtn after")
        self.entry.select_region(7, 13)
        source = self.ready_editor(os.getpid())
        helper = self.real_layout_bridge or self.helper_layout_bridge
        origin = self.accessible_call("ObserveEditorOrigin", GLib.Variant("(suts)", (
            helper.bound_helper, os.getpid(), GLib.get_monotonic_time() + 300_000, "")),
            "(ustssottuiiiiiss)")
        self.assertEqual(origin[0], 0)
        self.assertEqual(origin[4:7], source[4:7])
        self.assertEqual(origin[9:15], (-1, -1, -1, -1, -1, ""))
        self.assertEqual(origin[15], source[15])
        verified = self.observe_editor(origin[15], (7, 13, hashlib.sha256(b"ghbdtn").hexdigest()))
        self.assertEqual(verified[0], 0)
        self.assertEqual(self.entry.get_selection_bounds(), (7, 13))
        self.assertEqual(self.entry.get_text(), "before ghbdtn after")
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_automatic_partial_backspace_preserves_word_origin(self):
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        self.ready_editor(os.getpid())
        daemon_pid = self.harness.process.pid
        self.harness.type_word("ghbdtnx")
        self.pump_until(lambda: self.entry.get_text() == "ghbdtnx", "physical partial word")
        self.harness.send_key(KEY_BACKSPACE)
        self.pump_until(lambda: self.entry.get_text() == "ghbdtn", "physical partial Backspace")
        self.harness.send_key(KEY_SPACE)
        self.pump_until(lambda: self.entry.get_text() == "привет ", "correction after partial Backspace")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.harness.process.pid, daemon_pid)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")

    def test_automatic_burst_preserves_distinct_same_child_words(self):
        self.prepare_word_editor()
        self.assertEqual(ipc_request(b"SET_STATUS 1\n"), b"OK ENABLED\n")
        self.ready_editor(os.getpid())
        self.send_text_batch("ghbdtn world ")
        self.pump_until(lambda: self.entry.get_text() == "привет world ", "older correction preserves distinct younger word")
        self.assertEqual(self.stats_fields()[1]["word_dispatches"], "1")
        self.assertEqual(self.entry.get_selection_bounds(), ())
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), "startup clipboard baseline")
        for key in (KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))

    def test_accessible_provider_loss_recovers_without_helper_restart(self):
        helper_pid = self.session_bridge_process.pid
        old = self.start_accessible_provider()
        original = self.ready_editor(old.pid); self.assertEqual(original[0], 0)
        old.terminate(); old.wait(timeout=2)
        refused = self.observe_editor(original[15], pid=old.pid)
        self.assertIn(refused[0], (1, 2)); self.assertEqual(refused[15], "")
        replacement = self.start_accessible_provider()
        fresh = self.ready_editor(replacement.pid); self.assertEqual(fresh[0], 0)
        self.assertEqual(fresh[2], original[2], "provider loss preserves the healthy bus epoch")
        self.assertGreater(fresh[6], original[6], "replacement gets fresh focus authority")
        self.assertEqual(self.observe_editor(original[15], pid=replacement.pid)[0], 2)
        self.assertNotEqual(fresh[15], original[15]); self.assertNotEqual(fresh[4], original[4])
        self.xdo("type", "--clearmodifiers", "f")
        self.pump_until(lambda: select.select([replacement.stdout], [], [], 0)[0], "fresh field input")
        self.assertEqual(replacement.stdout.readline().strip(), "f")
        typed = self.observe_editor(fresh[15], pid=replacement.pid)
        self.assertEqual(typed[0], 0)
        self.assertEqual(typed[9], 1)
        state = self.accessible_call("GetState", GLib.Variant("(st)",
            ("33" * 16, GLib.get_monotonic_time() + 300_000)), "(usssttty)")
        self.assertEqual(state[0], 0); self.assertEqual(self.session_bridge_process.pid, helper_pid)
        self.assertIsNone(self.session_bridge_process.poll())

        self.assertTrue(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                        "registry loss requires PID-pinned signaling")
        inner_namespace = os.readlink("/proc/self/ns/pid")
        self.assertNotEqual(inner_namespace, os.environ["PUNTO_E2E_OUTER_PID_NAMESPACE"])
        session_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        address = session_bus.call_sync(
            "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None,
            GLib.VariantType("(s)"), Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
        self.assertTrue(address.startswith("unix:"))
        bus = Gio.DBusConnection.new_for_address_sync(
            address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.addCleanup(bus.close_sync, None)

        def registry_bus_call(method, parameters, reply_type):
            return bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                method, parameters, GLib.VariantType(reply_type),
                Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]

        registry_name = "org.a11y.atspi.Registry"
        registry_owner = registry_bus_call("GetNameOwner", GLib.Variant("(s)", (registry_name,)), "(s)")
        self.assertEqual(registry_owner, fresh[3])
        registry_pid = registry_bus_call("GetConnectionUnixProcessID",
                                        GLib.Variant("(s)", (registry_owner,)), "(u)")
        self.assertGreater(registry_pid, 1)
        self.assertNotIn(registry_pid, (os.getpid(), helper_pid))
        registry_proc = pathlib.Path("/proc", str(registry_pid))
        registry_exe = pathlib.Path("/usr/libexec/at-spi2-registryd").resolve(strict=True)
        registry_start = process_start_time(registry_pid)
        self.assertIsNotNone(registry_start)
        clipboard_before = self.selection_text(Gdk.SELECTION_CLIPBOARD)
        pidfd = os.pidfd_open(registry_pid)
        try:
            self.assertEqual(os.readlink(registry_proc / "ns/pid"), inner_namespace)
            self.assertEqual(os.readlink(registry_proc / "exe"), str(registry_exe))
            self.assertEqual(process_start_time(registry_pid), registry_start)
            self.assertEqual(registry_bus_call("GetConnectionUnixUser",
                             GLib.Variant("(s)", (registry_owner,)), "(u)"), os.geteuid())
            self.assertEqual(registry_bus_call("GetConnectionUnixProcessID",
                             GLib.Variant("(s)", (registry_owner,)), "(u)"), registry_pid)
            self.assertEqual(registry_bus_call("GetNameOwner",
                             GLib.Variant("(s)", (registry_name,)), "(s)"), registry_owner)
            self.assertEqual(os.readlink(registry_proc / "ns/pid"), inner_namespace)
            self.assertEqual(os.readlink(registry_proc / "exe"), str(registry_exe))
            self.assertEqual(process_start_time(registry_pid), registry_start)
            uid_line = next(line for line in (registry_proc / "status").read_text().splitlines()
                            if line.startswith("Uid:"))
            self.assertEqual(uid_line.split()[1:], [str(os.geteuid())] * 4)
            signal.pidfd_send_signal(pidfd, signal.SIGTERM, None, 0)
        finally:
            os.close(pidfd)
        self.pump_until(lambda: not registry_bus_call("NameHasOwner",
                        GLib.Variant("(s)", (registry_owner,)), "(b)"),
                        "old private registry UNIQUE owner disappeared")
        self.assertIn(registry_bus_call("StartServiceByName",
                      GLib.Variant("(su)", (registry_name, 0)), "(u)"), (1, 2))
        new_registry = registry_bus_call("GetNameOwner", GLib.Variant("(s)", (registry_name,)), "(s)")
        self.assertNotEqual(new_registry, registry_owner)
        third = self.start_accessible_provider()
        restarted = self.ready_editor(third.pid)
        self.assertGreater(restarted[2], fresh[2], "registry loss requires a new bus epoch")
        self.assertEqual(restarted[3], new_registry)
        self.assertNotEqual(restarted[15], fresh[15])
        self.assertEqual(self.observe_editor(fresh[15], pid=third.pid)[0], 2)
        self.xdo("type", "--clearmodifiers", "f")
        self.pump_until(lambda: select.select([third.stdout], [], [], 0)[0],
                        "physical input after actual registry replacement")
        self.assertEqual(third.stdout.readline().strip(), "f")
        typed_after_restart = self.observe_editor(restarted[15], pid=third.pid)
        self.assertEqual(typed_after_restart[0], 0)
        self.assertEqual(typed_after_restart[9], 1)
        self.assertEqual(self.selection_text(Gdk.SELECTION_CLIPBOARD), clipboard_before)
        for key in (KEY_PAUSE, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT):
            self.assertFalse(self.key_is_down(key))
        self.assertEqual(self.session_bridge_process.pid, helper_pid)
        self.assertIsNone(self.session_bridge_process.poll())

    def test_accessible_preparation_coalescing_and_pid_cache(self):
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="second")
        self.entry.set_text("first")
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.pump_until(self.entry.has_focus, "initial entry focused")
        source = self.ready_editor(os.getpid())
        self.assertEqual(source[0], 0)
        process = self.harness.process
        pid, started = process.pid, process_start_time(process.pid)
        self.assertIsNone(process.poll())
        self.assertIsNotNone(started)
        def resume():
            if process.poll() is None:
                self.assertEqual(process_start_time(pid), started)
                os.kill(pid, signal.SIGCONT)
        self.addCleanup(resume)
        os.kill(pid, signal.SIGSTOP)
        helper = self.real_layout_bridge or self.helper_layout_bridge
        helper_pid = self.session_bridge_process.pid
        def idle_retired():
            try:
                observed = self.observe_editor(source[15])
            except GLib.Error as error:
                if Gio.DBusError.get_remote_error(error) != "org.punto.Switcher.Error.Busy":
                    raise
                return False
            return observed[0] == 0
        self.pump_until(idle_retired, "prior daemon warmup retired", timeout=0.4)

        session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        address = session.call_sync(
            "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None,
            GLib.VariantType("(s)"), Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
        bus = Gio.DBusConnection.new_for_address_sync(
            address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.addCleanup(bus.close_sync, None)
        registry_owner = source[3]
        self_sender = bus.get_unique_name()

        def roster_owners():
            children = bus.call_sync(
                registry_owner, "/org/a11y/atspi/accessible/root",
                "org.a11y.atspi.Accessible", "GetChildren", None,
                GLib.VariantType("(a(so))"), Gio.DBusCallFlags.NO_AUTO_START,
                300, None).unpack()[0]
            return {owner for owner, _path in children}

        def refocus_main(widget):
            xid = self.window.get_window().get_xid()
            self.xdo("windowfocus", "--sync", str(xid))
            self.publish_active_window(xid)
            widget.grab_focus()
            self.pump_until(widget.has_focus, "main entry focused")

        baseline_owners = roster_owners()
        p1 = self.start_accessible_provider()
        p2 = self.start_accessible_provider()
        self.pump_until(lambda: len(roster_owners() - baseline_owners) >= 2,
                        "two unrelated providers registered on AT-SPI")
        p1_p2_owners = roster_owners() - baseline_owners
        refocus_main(self.entry)

        monitor = subprocess.Popen(
            ["dbus-monitor", "--address", address, "--profile",
             f"type='method_call',destination='{registry_owner}',path='/org/a11y/atspi/accessible/root',interface='org.a11y.atspi.Accessible',member='GetChildren'",
             "type='method_call',destination='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='GetConnectionUnixProcessID'",
             "type='method_call',destination='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='GetConnectionUnixUser'",
             f"type='method_call',sender='{self_sender}',destination='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='GetId'"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        def stop_monitor():
            try:
                if monitor.poll() is None:
                    monitor.terminate()
                monitor.wait(timeout=2)
            finally:
                monitor.stdout.close()
                monitor.stderr.close()
        self.addCleanup(stop_monitor)

        pending = bytearray()
        def drain_until_barrier(retry_handshake=False):
            events = []
            deadline = GLib.get_monotonic_time() + 1_000_000
            next_probe = 0
            while GLib.get_monotonic_time() < deadline:
                now = GLib.get_monotonic_time()
                if next_probe == 0 or (retry_handshake and now >= next_probe):
                    bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                  "org.freedesktop.DBus", "GetId", None,
                                  GLib.VariantType("(s)"), Gio.DBusCallFlags.NO_AUTO_START,
                                  300, None)
                    next_probe = now + 20_000
                while b"\n" in pending:
                    line, _, tail = pending.partition(b"\n")
                    pending[:] = tail
                    fields = line.decode("ascii").split("\t")
                    if len(fields) == 8 and fields[0] == "mc":
                        if (fields[3], fields[6], fields[7]) == (
                                self_sender, "org.freedesktop.DBus", "GetId"):
                            return events
                        events.append((fields[3], fields[7]))
                wait_until = min(deadline, next_probe) if retry_handshake else deadline
                remaining = max(0, (wait_until - GLib.get_monotonic_time()) / 1e6)
                if select.select([monitor.stdout], [], [], remaining)[0]:
                    chunk = os.read(monitor.stdout.fileno(), 4096)
                    self.assertTrue(chunk, "AT-SPI monitor closed")
                    pending.extend(chunk)
            self.fail("AT-SPI monitor barrier timed out")

        # Establish monitor subscription before measurements.
        drain_until_barrier(retry_handshake=True)

        def call_origin(method, target_pid):
            return self.accessible_call(
                method, GLib.Variant("(suts)", (
                    helper.bound_helper, target_pid,
                    GLib.get_monotonic_time() + 300_000, "")),
                "(ustssottuiiiiiss)")

        # 1. Cold PrepareEditorOrigin queries the two new unrelated providers.
        prep1 = call_origin("PrepareEditorOrigin", os.getpid())
        self.assertEqual(prep1[0], 0)
        self.assertTrue(prep1[15])
        events1 = drain_until_barrier()
        get_children_senders = [s for s, m in events1 if m == "GetChildren"]
        self.assertGreaterEqual(len(get_children_senders), 2)
        helper_atspi_owner = get_children_senders[0]
        self.assertEqual(
            bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                          "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                          GLib.Variant("(s)", (helper_atspi_owner,)),
                          GLib.VariantType("(u)"), Gio.DBusCallFlags.NO_AUTO_START,
                          300, None).unpack()[0],
            helper_pid,
        )
        def helper_counts(events):
            mine = [m for s, m in events if s == helper_atspi_owner]
            return (mine.count("GetChildren"),
                    mine.count("GetConnectionUnixProcessID"),
                    mine.count("GetConnectionUnixUser"))
        children1, pid_calls1, uid_calls1 = helper_counts(events1)
        self.assertGreaterEqual(children1, 2)
        self.assertGreaterEqual(pid_calls1, 2)
        self.assertGreaterEqual(uid_calls1, 1)

        # 2. Redundant same-generation PrepareEditorOrigin is suppressed with no proof.
        prep2 = call_origin("PrepareEditorOrigin", os.getpid())
        self.assertEqual((prep2[0], prep2[15]), (1, ""))
        self.assertEqual(helper_counts(drain_until_barrier()), (0, 0, 0))

        # 3. Failed preparation is never suppressed and confers no authority.
        failed_prep = call_origin("PrepareEditorOrigin", 999999999)
        self.assertEqual((failed_prep[0], failed_prep[15]), (1, ""))
        self.assertGreaterEqual(helper_counts(drain_until_barrier())[0], 1)

        # 4. Real foreground request always runs from scratch, verifies UID, and reuses PID map.
        fg1 = call_origin("ObserveEditorOrigin", os.getpid())
        self.assertEqual(fg1[0], 0)
        self.assertEqual(fg1[15], prep1[15])
        children_fg, pid_calls_fg, uid_calls_fg = helper_counts(drain_until_barrier())
        self.assertGreaterEqual(children_fg, 2)
        self.assertEqual(pid_calls_fg, 0, "unrelated roster PIDs must not be re-queried")
        self.assertGreaterEqual(uid_calls_fg, 1, "target UID must still be verified")

        # 5. Voluntary preparation re-arms and suppresses duplicates until focus changes.
        prep3 = call_origin("PrepareEditorOrigin", os.getpid())
        self.assertEqual(prep3[0], 0)
        self.assertEqual(helper_counts(drain_until_barrier())[1], 0)
        prep4 = call_origin("PrepareEditorOrigin", os.getpid())
        self.assertEqual((prep4[0], prep4[15]), (1, ""))
        self.assertEqual(helper_counts(drain_until_barrier()), (0, 0, 0))

        # 6. Focus change immediately bypasses suppression.
        other.grab_focus()
        self.pump_until(other.has_focus, "second entry focused")
        prep5 = call_origin("PrepareEditorOrigin", os.getpid())
        self.assertEqual(prep5[0], 0)
        self.assertNotEqual(prep5[5], prep1[5])
        self.assertGreater(prep5[6], prep1[6])
        children5, pid_calls5, uid_calls5 = helper_counts(drain_until_barrier())
        self.assertGreaterEqual(children5, 2)
        self.assertEqual(pid_calls5, 0)
        self.assertGreaterEqual(uid_calls5, 1)

        # 7. Owner loss drops old PID entry; a newly registered provider triggers exactly 1 PID query.
        p1.terminate()
        p1.wait(timeout=2)
        self.pump_until(lambda: len(roster_owners() & p1_p2_owners) == 1,
                        "terminated provider left AT-SPI roster")
        before_p3 = roster_owners()
        p3 = self.start_accessible_provider()
        self.pump_until(lambda: len(roster_owners() - before_p3) == 1,
                        "replacement provider joined AT-SPI roster")
        refocus_main(other)
        drain_until_barrier()
        fg2 = call_origin("ObserveEditorOrigin", os.getpid())
        self.assertEqual(fg2[0], 0)
        children2, pid_calls2, uid_calls2 = helper_counts(drain_until_barrier())
        self.assertGreaterEqual(children2, 2)
        self.assertEqual(pid_calls2, 1, "only the newly arrived provider needs a PID query")
        self.assertGreaterEqual(uid_calls2, 1)
        fg3 = call_origin("ObserveEditorOrigin", os.getpid())
        self.assertEqual(fg3[0], 0)
        self.assertEqual(helper_counts(drain_until_barrier())[1], 0)
        self.assertIsNone(p2.poll())
        self.assertIsNone(p3.poll())
        self.assertIsNone(self.session_bridge_process.poll())

    def test_accessible_confirm_inserted_body_contract(self):
        self.window.remove(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        other = Gtk.Entry(text="before привет")
        self.entry.set_text("before привет")
        box.pack_start(self.entry, True, True, 0)
        box.pack_start(other, True, True, 0)
        self.window.add(box)
        self.window.show_all()
        self.entry.grab_focus()
        self.entry.set_position(-1)
        self.pump_until(self.entry.has_focus, "entry focused for inserted body proof")
        origin = self.ready_editor(os.getpid())
        self.assertEqual(origin[0], 0)
        helper = self.real_layout_bridge or self.helper_layout_bridge
        body_sha = hashlib.sha256("привет".encode("utf-8")).hexdigest()
        wrong_sha = hashlib.sha256("другой".encode("utf-8")).hexdigest()

        def confirm(token, start, end, sha, delta_us=300_000):
            return self.accessible_call(
                "ConfirmInsertedBody", GLib.Variant("(sutsiis)", (
                    helper.bound_helper, os.getpid(),
                    GLib.get_monotonic_time() + delta_us,
                    token, start, end, sha)),
                "(ustssottuiiiiiss)")

        # Exact collapsed body at CharacterCount end succeeds.
        ok = confirm(origin[15], 7, 13, body_sha)
        self.assertEqual(ok[0], 0)
        self.assertEqual(ok[5], origin[5])
        self.assertEqual(ok[9:16], (13, 13, 13, 7, 13, body_sha, origin[15]))

        # Wrong digest fails closed with no echoed digest or token.
        bad_sha = confirm(origin[15], 7, 13, wrong_sha)
        self.assertEqual((bad_sha[0], bad_sha[14], bad_sha[15]), (2, "", ""))

        # Caret before an existing trailing space (caret < CharacterCount) fails closed.
        self.entry.set_text("before привет ")
        self.entry.set_position(13)
        self.pump_until(lambda: self.entry.get_position() == 13, "caret before space")
        before_space = confirm(origin[15], 7, 13, body_sha)
        self.assertEqual((before_space[0], before_space[14], before_space[15]), (2, "", ""))

        # Mid-field / non-end text fails closed without reading adjacent text.
        self.entry.set_text("before привет after")
        self.entry.set_position(13)
        self.pump_until(lambda: self.entry.get_position() == 13, "mid-field caret")
        mid_field = confirm(origin[15], 7, 13, body_sha)
        self.assertEqual((mid_field[0], mid_field[14], mid_field[15]), (2, "", ""))

        # Non-collapsed selection fails closed.
        self.entry.set_text("before привет")
        self.entry.select_region(7, 13)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (7, 13), "non-collapsed")
        selected = confirm(origin[15], 7, 13, body_sha)
        self.assertEqual((selected[0], selected[14], selected[15]), (2, "", ""))

        # Restore valid end state and check invalid token / bounds / expired deadline.
        self.entry.set_position(-1)
        self.pump_until(lambda: self.entry.get_selection_bounds() == (), "collapsed at end")
        self.assertEqual(confirm("", 7, 13, body_sha)[0], 2)
        self.assertEqual(confirm("0" * 64, 7, 13, body_sha)[0], 2)
        self.assertEqual(confirm(origin[15], -1, 13, body_sha)[0], 2)
        self.assertEqual(confirm(origin[15], 7, 7, body_sha)[0], 2)
        self.assertEqual(confirm(origin[15], 0, 130, body_sha)[0], 2)
        self.assertEqual(confirm(origin[15], 7, 13, body_sha, delta_us=-1000)[0], 3)

        # Stale focus generation (different field with identical text) fails closed.
        other.grab_focus()
        other.set_position(-1)
        self.pump_until(other.has_focus, "focus moved to identical sibling")
        stale_focus = confirm(origin[15], 7, 13, body_sha)
        self.assertEqual((stale_focus[0], stale_focus[14], stale_focus[15]), (2, "", ""))
        fresh = self.ready_editor(os.getpid())
        self.assertNotEqual(fresh[5], origin[5])
        fresh_ok = confirm(fresh[15], 7, 13, body_sha)
        self.assertEqual(fresh_ok[0], 0)
        self.assertEqual(fresh_ok[5], fresh[5])


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        print("usage: test_event_loop_gtk_e2e.py DRIVER [SESSION_BRIDGE]",
              file=sys.stderr)
        raise SystemExit(2)
    DRIVER = pathlib.Path(sys.argv[1])
    if not DRIVER.is_file():
        print(f"missing EventLoop e2e driver: {DRIVER}", file=sys.stderr)
        raise SystemExit(2)
    SESSION_BRIDGE = pathlib.Path(sys.argv[2]) if len(sys.argv) == 3 else None
    if SESSION_BRIDGE is not None and not SESSION_BRIDGE.is_file():
        print(f"missing session bridge: {SESSION_BRIDGE}", file=sys.stderr)
        raise SystemExit(2)
    if os.environ.get("PUNTO_EVENT_LOOP_E2E_INNER") != "1":
        raise SystemExit(run_in_sandbox(DRIVER, SESSION_BRIDGE))
    require_private_network_namespace()
    test_case = (AccessibleContextGtkE2E if os.environ.get("PUNTO_ACCESSIBLE_CONTEXT_E2E") == "1"
                 else EventLoopGtkE2E)
    names = unittest.defaultTestLoader.getTestCaseNames(test_case)
    if test_case is AccessibleContextGtkE2E:
        names = [name for name in names if name.startswith("test_accessible_")]
    test_name = os.environ.get("PUNTO_EVENT_LOOP_E2E_TEST")
    if test_name:
        names = test_name.split(",")
    else:
        shard = os.environ.get("PUNTO_EVENT_LOOP_E2E_SHARD")
        if shard:
            index, count = (int(part) for part in shard.split("/", 1))
            if count < 1 or index < 0 or index >= count:
                raise SystemExit(f"invalid PUNTO_EVENT_LOOP_E2E_SHARD={shard}")
            names = [name for position, name in enumerate(names)
                     if position % count == index]
    suite = unittest.TestSuite(test_case(name) for name in names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
