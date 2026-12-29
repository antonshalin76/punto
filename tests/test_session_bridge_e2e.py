#!/usr/bin/python3

import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "protocol" / "punto-dbus-v1.xml"
EXTENSION_PATH = "/org/punto/Switcher/InputSource1"
EXTENSION_IFACE = "org.punto.Switcher.InputSource1"
PEER_PATH = "/org/punto/Switcher/SessionBridge1"
PEER_IFACE = "org.punto.Switcher.SessionBridge1"
OBSERVER_PATH = "/org/punto/Switcher/DesktopObserver1"
OBSERVER_IFACE = "org.punto.Switcher.DesktopObserver1"
EXTENSION_ID = "11" * 16
LEASE_ID = "44" * 16
CLIENT_ID = "33" * 16
DIGEST = "55" * 32


def monotonic_us() -> int:
    return GLib.get_monotonic_time()


def acquire_name(connection: Gio.DBusConnection, name: str) -> None:
    reply = connection.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus",
        "org.freedesktop.DBus", "RequestName",
        GLib.Variant("(su)", (name, 4)), GLib.VariantType("(u)"),
        Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
    if reply.unpack()[0] != 1:
        raise RuntimeError(f"could not acquire {name}")


def release_name(connection: Gio.DBusConnection, name: str) -> None:
    reply = connection.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus",
        "org.freedesktop.DBus", "ReleaseName",
        GLib.Variant("(s)", (name,)), GLib.VariantType("(u)"),
        Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
    if reply.unpack()[0] != 1:
        raise RuntimeError(f"could not release {name}")


def new_message_bus_connection() -> Gio.DBusConnection:
    return Gio.DBusConnection.new_for_address_sync(
        os.environ["DBUS_SESSION_BUS_ADDRESS"],
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
        Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None)


class FakeAccessibilityStatus:
    def __init__(self) -> None:
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        acquire_name(self.connection, "org.a11y.Bus")
        node = Gio.DBusNodeInfo.new_for_xml(
            '<node><interface name="org.a11y.Status">'
            '<property name="IsEnabled" type="b" access="readwrite"/>'
            '<property name="ScreenReaderEnabled" type="b" access="readwrite"/>'
            '</interface></node>')
        self.registration = self.connection.register_object(
            "/org/a11y/bus", node.interfaces[0], None, self._get, self._set)
        self.reset()

    def reset(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.calls = []
        self.fault = ""
        self.marker = None
        self.invalidate_session = None
        self.marker_at_set = False
        self.errors = []

    def _get(self, _connection, _sender, _path, _interface, name):
        self.calls.append(("Get", name))
        if name != "IsEnabled":
            self.errors.append("screen reader property read")
            return GLib.Variant("b", False)
        if self.invalidate_session is not None:
            self.invalidate_session.write_text("zero\n", encoding="ascii")
            self.invalidate_session = None
        if self.fault == "get-timeout":
            time.sleep(1.2)
        if self.fault == "shared-budget" and not any(call[0] == "Set" for call in self.calls):
            time.sleep(0.6)
        if self.fault == "get-error":
            raise GLib.Error.new_literal(Gio.dbus_error_quark(),
                                        "status read denied", Gio.DBusError.ACCESS_DENIED)
        if self.fault == "readback-timeout" and any(call[0] == "Set" for call in self.calls):
            time.sleep(1.2)
        if self.fault == "readback-false" and any(call[0] == "Set" for call in self.calls):
            return GLib.Variant("b", False)
        return GLib.Variant("b", self.enabled)

    def _set(self, _connection, _sender, _path, _interface, name, value):
        enabled = value.unpack()
        self.calls.append(("Set", name, enabled))
        if name != "IsEnabled" or not enabled:
            self.errors.append("forbidden status mutation")
            return False
        self.marker_at_set = secure_enrollment_marker(self.marker)
        if not self.marker_at_set:
            self.errors.append("Set preceded secure enrollment marker")
            return False
        if self.fault == "set-denied":
            return False
        self.enabled = True
        if self.fault == "set-timeout":
            time.sleep(1.2)
        if self.fault == "shared-budget":
            time.sleep(0.6)
        return True

    def close(self) -> None:
        self.connection.unregister_object(self.registration)
        release_name(self.connection, "org.a11y.Bus")


def secure_enrollment_marker(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        info = path.lstat()
        parent = path.parent.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.getuid() and info.st_size == 0 and info.st_nlink == 1
            and stat.S_ISDIR(parent.st_mode) and stat.S_IMODE(parent.st_mode) == 0o700
            and parent.st_uid == os.getuid())


class FakeExtension:
    def __init__(self) -> None:
        self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        acquire_name(self.connection, "org.gnome.Shell")
        node = Gio.DBusNodeInfo.new_for_xml(PROTOCOL.read_text(encoding="ascii"))
        interface = node.lookup_interface(EXTENSION_IFACE)
        if interface is None:
            raise RuntimeError("extension interface missing")
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.role = 0
        self.state_generation = 8
        self.malformed_switch = False
        self.switch_outcome: int | None = None
        self.cancel_marker: Path | None = None
        self.flood_marker: Path | None = None
        self.replace_event: threading.Event | None = None
        self.operation_result: tuple[object, ...] | None = None
        self.operation_key: tuple[object, ...] | None = None
        self.drop_switch_reply = False
        self.bind_state_file: Path | None = None
        self.bind_state_value = "zero"
        self.switch_state_file: Path | None = None
        self.delay_state_once_ms = 0
        self.delay_state_attempts = 0
        self.bound_helper: str | None = None
        self.extension_id = EXTENSION_ID
        self.require_bound_helper = False
        self.bind_override: tuple[int, str] | None = None
        self.bind_hold = False
        self.bind_held = threading.Event()
        self.pending_binds: list[tuple[object, str]] = []
        self.pending_invocations: list[object] = []
        self.state_override = None
        self.state_hold_client = None
        self.state_held = threading.Event()
        self.state_revoke_file = None
        self.state_private_delay_ms = 0
        self.registration = self.connection.register_object(
            EXTENSION_PATH, interface, self._call, None, None)

    def _call(self, _connection, _sender, _path, _interface, method,
              parameters, invocation) -> None:
        values = parameters.unpack()
        self.calls.append((method, values))
        if method == "BindHelper":
            if self.bind_state_file is not None:
                self.bind_state_file.write_text(
                    self.bind_state_value + "\n", encoding="ascii")
            if self.bind_override is not None:
                invocation.return_value(GLib.Variant("(us)", self.bind_override))
                return
            self.bound_helper = values[0]
            if self.bind_hold:
                self.pending_binds.append((invocation, self.extension_id))
                self.bind_held.set()
                return
            invocation.return_value(GLib.Variant("(us)", (0, self.extension_id)))
        elif method == "GetState":
            if self.state_revoke_file is not None:
                self.state_revoke_file.write_text("inactive\n", encoding="ascii")
            if values[1] == self.state_hold_client:
                self.pending_invocations.append(invocation)
                self.state_held.set()
                return
            def reply_state() -> bool:
                if self.require_bound_helper and values[0] != self.bound_helper:
                    invocation.return_value(GLib.Variant(
                        "(ussttty)", (20, self.extension_id, "", 0, 7,
                                      self.state_generation, 255)))
                    return GLib.SOURCE_REMOVE
                invocation.return_value(GLib.Variant(
                    "(ussttty)",
                    self.state_override or (0, self.extension_id, LEASE_ID,
                     monotonic_us() + 30_000_000, 7,
                     self.state_generation, self.role)))
                return GLib.SOURCE_REMOVE

            if values[1] == CLIENT_ID and self.state_private_delay_ms > 0:
                GLib.timeout_add(self.state_private_delay_ms, reply_state)
            elif self.delay_state_once_ms > 0 and self.delay_state_attempts > 0:
                delay_ms = self.delay_state_once_ms
                self.delay_state_attempts -= 1
                GLib.timeout_add(delay_ms, reply_state)
            else:
                reply_state()
        elif method == "Switch":
            if self.switch_state_file is not None:
                self.switch_state_file.write_text(
                    "ambiguous\n", encoding="ascii")
            if self.flood_marker is not None:
                self.flood_marker.touch(mode=0o600, exist_ok=False)
            if self.drop_switch_reply:
                self.role = values[10]
                self.state_generation += 1
                self.operation_key = values[1:6]
                self.operation_result = (
                    1, self.extension_id, values[5], 7,
                    self.state_generation, self.role)
                self.pending_invocations.append(invocation)
                return
            if self.cancel_marker is not None:
                self.cancel_marker.touch(mode=0o600, exist_ok=False)
                self.pending_invocations.append(invocation)
                return
            if self.replace_event is not None:
                self.role = values[10]
                self.state_generation += 1
                self.operation_key = values[1:6]
                self.operation_result = (
                    1, self.extension_id, values[5], 7,
                    self.state_generation, self.role)
                self.pending_invocations.append(invocation)
                self.replace_event.set()
                return
            result_digest = ("66" * 32 if values[4] == 2 or
                             self.malformed_switch else values[5])
            if (values[4] != 2 and
                    self.switch_outcome in (None, 18)):
                self.role = values[10]
                self.state_generation += 1
            self.operation_key = values[1:6]
            self.operation_result = (
                1, self.extension_id, values[5], 7,
                self.state_generation, self.role)
            invocation.return_value(GLib.Variant(
                "(usstty)", (self.switch_outcome or 1, self.extension_id,
                              result_digest, 7,
                              self.state_generation, self.role)))
        elif method == "GetOperation":
            if (values[0] != self.bound_helper or
                    values[1:6] != self.operation_key):
                invocation.return_value(GLib.Variant(
                    "(usstty)", (22, self.extension_id, values[5], 7,
                                  self.state_generation, self.role)))
                return
            invocation.return_value(GLib.Variant(
                "(usstty)", self.operation_result or
                (1, self.extension_id, values[5], 7, 9, 1)))
        else:
            invocation.return_dbus_error(
                "org.punto.Test.UnknownMethod", "unknown method")

    def release_name(self) -> None:
        release_name(self.connection, "org.gnome.Shell")

    def acquire_name(self) -> None:
        acquire_name(self.connection, "org.gnome.Shell")


def peer_connection(socket_path: str) -> Gio.DBusConnection:
    return Gio.DBusConnection.new_for_address_sync(
        f"unix:path={socket_path}",
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None)


def peer_client(socket_path: str, helper_id: str, observe: bool = False) -> int:
    connection = peer_connection(socket_path)
    state = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None)
    values = state.unpack()
    if values[0] != 0 or values[1] != helper_id or values[2] != EXTENSION_ID:
        raise RuntimeError(f"unexpected state reply: {values!r}")
    if observe:
        print("ObserveEditor: authenticated GetState control passed", flush=True)
        for deadline, expected in ((monotonic_us() + 300_000, 1),
                                   (monotonic_us() - 1, 3)):
            result = connection.call_sync(
                None, PEER_PATH, PEER_IFACE, "ObserveEditor",
                GLib.Variant("(sutsiis)",
                             (helper_id, os.getpid(), deadline, "", -1, -1, "")),
                GLib.VariantType("(ustssottuiiiiiss)"),
                Gio.DBusCallFlags.NONE, 300, None).unpack()
            if result[0] != expected or result[1] != helper_id or result[15]:
                raise RuntimeError(f"unavailable/expired observation gained authority: {result!r}")
    switch = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "Switch",
        GLib.Variant("(sssststttyy)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, values[3], 1,
                      DIGEST, monotonic_us() + 500_000, values[5], values[6],
                      values[7], 1)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None)
    switched = switch.unpack()
    if switched != (1, EXTENSION_ID, DIGEST, 7, 9, 1):
        raise RuntimeError(f"unexpected Switch reply: {switched!r}")
    operation = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetOperation",
        GLib.Variant("(sssstst)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, values[3], 1,
                      DIGEST, monotonic_us() + 500_000)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if operation.unpack() != switched:
        raise RuntimeError("GetOperation did not preserve the terminal reply")
    malformed = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "Switch",
        GLib.Variant("(sssststttyy)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, values[3], 2,
                      DIGEST, monotonic_us() + 500_000, values[5], values[6],
                      values[7], 1)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if malformed.unpack()[0] != 22:
        raise RuntimeError("malformed post-dispatch reply lost uncertainty")
    recovered = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetOperation",
        GLib.Variant("(sssstst)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, values[3], 2,
                      DIGEST, monotonic_us() + 500_000)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if recovered.unpack() != (1, EXTENSION_ID, DIGEST, 7, 9, 1):
        raise RuntimeError("malformed Switch reply was not recoverable by query")
    expired = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() - 1)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if expired.unpack()[0] != 21:
        raise RuntimeError("expired request was not rejected before forwarding")
    oversized = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", ("a" * 2048, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if oversized.unpack()[0] != 17:
        raise RuntimeError("oversized request was not rejected before forwarding")
    print(json.dumps({"state": values, "switch": switched}))
    return 0


def hold_peer(socket_path: str) -> int:
    connection = peer_connection(socket_path)
    print("READY", flush=True)
    sys.stdin.readline()
    connection.close_sync(None)
    return 0


def observer_read(connection, deadline=None):
    return connection.call_sync(
        "org.punto.Switcher.SessionBridge1", OBSERVER_PATH, OBSERVER_IFACE,
        "ReadState", GLib.Variant("(t)", (deadline if deadline is not None
                                          else monotonic_us() + 100_000,)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NO_AUTO_START,
        300, None).unpack()


def observer_private_four(socket_path: str) -> int:
    peers = [peer_connection(socket_path) for _ in range(4)]
    print("READY", flush=True)
    sys.stdin.readline()
    loop = GLib.MainLoop()
    results = []

    def received(peer, result):
        try:
            results.append(peer.call_finish(result).unpack())
        except GLib.Error as error:
            results.append(str(error))
        if len(results) == 4:
            loop.quit()

    for peer in peers:
        peer.call(
            None, PEER_PATH, PEER_IFACE, "GetState",
            GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 100_000)),
            GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE,
            250, None, received)
    bound = GLib.timeout_add(300, lambda: (loop.quit(), GLib.SOURCE_REMOVE)[1])
    loop.run()
    if len(results) != 4 or any(not isinstance(value, tuple) or value[0] != 0
                                for value in results):
        raise RuntimeError(f"private concurrent capacity blocked: {results!r}")
    GLib.source_remove(bound)
    print(f"FOUR_PRIVATE_STATES {monotonic_us()}", flush=True)
    for peer in peers:
        peer.close_sync(None)
    return 0


def run_desktop_observer_contract(helper: Path) -> int:
    extension = FakeExtension()
    status = FakeAccessibilityStatus()
    loop = GLib.MainLoop()
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    process = None
    descriptor = None
    try:
        with tempfile.TemporaryDirectory(prefix="punto-desktop-observer-") as root_value:
            root = Path(root_value)
            root.chmod(0o700)
            state = root / "state"
            state.mkdir(mode=0o700)
            session_state = root / "session"
            session_state.write_text("user-manager\n", encoding="ascii")
            env = os.environ.copy()
            env.update(XDG_RUNTIME_DIR=str(root), STATE_DIRECTORY=str(state),
                       PUNTO_TEST_SESSION_STATE_FILE=str(session_state))
            status.marker = state / "accessibility-enrolled"
            process = subprocess.Popen([str(helper)], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
            connection = new_message_bus_connection()
            # A GNOME unlock can recreate this exact extension under the same shell PID.
            original = extension.bound_helper
            extension.bound_helper = None
            extension.connection.emit_signal(
                None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
                "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                    "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
            deadline = time.monotonic() + 0.8
            while extension.bound_helper is None and time.monotonic() < deadline:
                time.sleep(0.01)
            if not original or extension.bound_helper != original:
                raise RuntimeError("unlock did not rebind the existing helper before the first GetState")
            print("REBOUND before first GetState", flush=True)
            for role in (0, 1):
                extension.role = role
                before = len(extension.calls)
                probe = subprocess.run([str(helper), "--check-ready"], env=env,
                                       capture_output=True, text=True, timeout=1)
                if probe.returncode != 0:
                    raise RuntimeError(f"desktop readiness probe refused ready role{role}: {probe.stderr!r}")
                if [method for method, _ in extension.calls[before:]] != ["GetState"]:
                    raise RuntimeError("desktop readiness probe changed helper/control state")
            extension.role = 0
            for outcome, extension_id, role in ((15, EXTENSION_ID, 0),
                                                (0, "invalid", 0),
                                                (0, EXTENSION_ID, 255)):
                extension.state_override = (outcome, extension_id, LEASE_ID,
                                            monotonic_us() + 30_000_000, 7, 8, role)
                probe = subprocess.run([str(helper), "--check-ready"], env=env,
                                       capture_output=True, text=True, timeout=1)
                if probe.returncode != 75:
                    raise RuntimeError("desktop readiness probe accepted unavailable state")
            extension.state_override = None
            extension.delay_state_once_ms = 150
            extension.delay_state_attempts = 1
            probe = subprocess.run([str(helper), "--check-ready"], env=env,
                                   capture_output=True, text=True, timeout=1)
            if probe.returncode != 75:
                raise RuntimeError("desktop readiness probe accepted a late response")
            time.sleep(0.06)
            from test_cli_contract import CliHarness
            harness = CliHarness()
            try:
                started = harness.run("start", PUNTO_SESSION_BRIDGE=str(helper),
                                      PUNTO_START_TIMEOUT_MS="500",
                                      PUNTO_IPC_TIMEOUT_MS="200")
                if started.returncode != 0 or harness.service_state.read_text() != "active\n":
                    raise RuntimeError(f"CLI did not admit the real desktop probe: {started.stdout!r} {started.stderr!r}")
            finally:
                harness.cleanup()
            before = len(extension.calls)
            for _ in range(3):
                value = observer_read(connection)
                if value != (0, descriptor["helper_instance"], EXTENSION_ID, 7, 8, 0):
                    raise RuntimeError(f"public projection gained/lost fields: {value!r}")
            calls = extension.calls[before:]
            clients = {values[1] for method, values in calls if method == "GetState"}
            if len(clients) != 1 or [method for method, _ in calls] != ["GetState"] * 3:
                raise RuntimeError("public reads changed control state or allocated caller identities")
            internal_client = clients.pop()
            if internal_client == CLIENT_ID:
                raise RuntimeError("public observation reused private client identity")
            for deadline in (monotonic_us() - 1, monotonic_us() + 200_000):
                before = len(extension.calls)
                if observer_read(connection, deadline)[0] != 21 or len(extension.calls) != before:
                    raise RuntimeError("invalid observer deadline forwarded")
            for budget in (100, 500, 1_000, 2_000):
                short = observer_read(connection, monotonic_us() + budget)
                if short[0] not in (0, 21) or process.poll() is not None:
                    raise RuntimeError(f"expiry was mistaken for helper authority drift: {short!r}")
                if observer_read(connection)[0] != 0 or process.poll() is not None:
                    raise RuntimeError("same helper did not recover after short deadline")
            before = len(extension.calls)
            try:
                connection.call_sync(
                    "org.punto.Switcher.SessionBridge1", OBSERVER_PATH, OBSERVER_IFACE,
                    "ReadState", GLib.Variant("(s)", ("invalid",)), None,
                    Gio.DBusCallFlags.NONE, 300, None)
                raise RuntimeError("wrong wire signature admitted")
            except GLib.Error:
                pass
            if len(extension.calls) != before:
                raise RuntimeError("malformed observation reached upstream")
            before = len(extension.calls)
            foreign = subprocess.run(
                ["sudo", "-n", "env", "DBUS_SESSION_BUS_ADDRESS=" +
                 os.environ["DBUS_SESSION_BUS_ADDRESS"], "/usr/bin/python3",
                 str(Path(__file__).resolve()), "--observer-foreign"],
                capture_output=True, text=True, timeout=2)
            if foreign.returncode != 0 or len(extension.calls) != before:
                raise RuntimeError(f"foreign observer reached upstream: {foreign.stderr!r}")
            for reply, expected in (
                    ((14, EXTENSION_ID, "", 0, 7, 8, 255), 14),
                    ((0, EXTENSION_ID, "bad", monotonic_us() + 30_000_000, 7, 8, 0), 17),
                    ((0, EXTENSION_ID, LEASE_ID, monotonic_us() - 1, 7, 8, 0), 17),
                    ((0, EXTENSION_ID, LEASE_ID, monotonic_us() + 30_000_000, 7, 8, 2), 17)):
                extension.state_override = reply
                result = observer_read(connection)
                if result[0] != expected or result[5] != 255:
                    raise RuntimeError(f"bad upstream state exposed authority: {result!r}")
            extension.state_override = None
            if observer_read(connection)[0] != 0:
                raise RuntimeError("safe refusal poisoned next observer read")
            private = subprocess.Popen(
                ["sudo", "-n", "/usr/bin/python3", str(Path(__file__).resolve()),
                 "--observer-private-four", str(descriptor["socket_path"])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                ready, _, _ = select.select([private.stdout], [], [], 2)
                if not ready or private.stdout.readline().strip() != "READY":
                    raise RuntimeError("private four-slot control did not preconnect")
                extension.state_hold_client = internal_client
                extension.state_private_delay_ms = 20
                held_result = []
                held_deadline = monotonic_us() + 100_000
                held = threading.Thread(target=lambda: held_result.append(observer_read(connection, held_deadline)))
                held.start()
                if not extension.state_held.wait(0.05):
                    raise RuntimeError("public upstream barrier not reached")
                busy_connection = new_message_bus_connection()
                try:
                    observer_read(busy_connection)
                    raise RuntimeError("second public read bypassed single-flight")
                except GLib.Error as error:
                    if "Busy" not in str(error):
                        raise
                finally:
                    busy_connection.close_sync(None)
                output, error = private.communicate("GO\n", timeout=1)
                held.join(timeout=1)
                if (private.returncode != 0 or "FOUR_PRIVATE_STATES" not in output
                        or int(output.split("FOUR_PRIVATE_STATES ")[1].split()[0]) >= held_deadline
                        or held.is_alive() or not held_result or held_result[0][0] != 21):
                    raise RuntimeError(f"public/private deadline-capacity control failed: {output!r} {error!r}")
                extension.state_hold_client = None
                extension.state_private_delay_ms = 0
                if observer_read(connection)[0] != 0:
                    raise RuntimeError("timeout prevented recovery")
            finally:
                if private.poll() is None:
                    private.terminate()
                    private.communicate(timeout=2)
            extension.state_held.clear()
            extension.state_hold_client = internal_client
            disconnected = new_message_bus_connection()
            disconnected.call(
                "org.punto.Switcher.SessionBridge1", OBSERVER_PATH, OBSERVER_IFACE,
                "ReadState", GLib.Variant("(t)", (monotonic_us() + 100_000,)),
                GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 300, None, None)
            if not extension.state_held.wait(0.05):
                raise RuntimeError("disconnect barrier missing")
            disconnected.close_sync(None)
            time.sleep(0.02)
            extension.state_hold_client = None
            if observer_read(connection)[0] != 0:
                raise RuntimeError("disconnected caller retained public slot")
            extension.state_revoke_file = session_state
            before = len(extension.calls)
            try:
                revoked = observer_read(connection)
            except GLib.Error:
                revoked = None
            if ((revoked is not None and revoked[0] == 0) or
                    session_state.read_text(encoding="ascii") != "inactive\n" or
                    [method for method, _ in extension.calls[before:]] != ["GetState"]):
                raise RuntimeError("post-forward session revocation returned fresh observation")
            process.wait(timeout=2)
            if process.returncode != 1:
                raise RuntimeError("session drift retained stale helper")
            extension.state_revoke_file = None
            session_state.write_text("user-manager\n", encoding="ascii")
            process = subprocess.Popen([str(helper)], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
            ready = observer_read(connection)
            if ready[0] != 0 or ready[1] != descriptor["helper_instance"]:
                raise RuntimeError(f"published helper observer is not ready: {ready!r}")
            before = len(extension.calls)
            session_state.write_text("inactive\n", encoding="ascii")
            try:
                revoked = observer_read(connection)
            except GLib.Error:
                revoked = None
            if (revoked is not None and revoked[0] == 0) or len(extension.calls) != before:
                raise RuntimeError("pre-forward session revocation crossed upstream admission")
            process.wait(timeout=2)
            if process.returncode != 1:
                raise RuntimeError("pre-forward session drift retained helper")
            for termination in ("owner", "shutdown"):
                session_state.write_text("user-manager\n", encoding="ascii")
                process = subprocess.Popen([str(helper)], env=env,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
                ready = observer_read(connection)
                if ready[0] != 0 or ready[1] != descriptor["helper_instance"]:
                    raise RuntimeError(f"published helper observer is not ready: {ready!r}")
                extension.state_hold_client = extension.calls[-1][1][1]
                extension.state_held.clear()
                results = []

                def receive_terminated_read():
                    try:
                        results.append(observer_read(connection))
                    except GLib.Error:
                        results.append("DBusError")

                receiver = threading.Thread(target=receive_terminated_read)
                receiver.start()
                if not extension.state_held.wait(0.05):
                    raise RuntimeError(f"{termination} callback barrier missing")
                if termination == "owner":
                    replacement = new_message_bus_connection()
                    extension.release_name()
                    acquire_name(replacement, "org.gnome.Shell")
                    try:
                        process.wait(timeout=2)
                        if process.returncode != 1:
                            raise RuntimeError("Shell replacement did not retire pinned helper")
                    finally:
                        release_name(replacement, "org.gnome.Shell")
                        replacement.close_sync(None)
                        extension.acquire_name()
                else:
                    process.send_signal(signal.SIGTERM)
                    process.wait(timeout=2)
                    if process.returncode != 0:
                        raise RuntimeError("shutdown failed to retire public callback")
                receiver.join(timeout=1)
                if receiver.is_alive() or not results or (
                        results[0] != "DBusError" and results[0][0] == 0):
                    raise RuntimeError(f"{termination} returned late public success")
                extension.state_hold_client = None
            connection.close_sync(None)
            probe = subprocess.run([str(helper), "--check-ready"], env=env,
                                   capture_output=True, text=True, timeout=1)
            if probe.returncode != 75:
                raise RuntimeError("desktop readiness probe accepted absent helper")
            check_extension_lifecycle_rebind(helper, extension, env, root, session_state)
    except BaseException:
        diagnostic = {"helper_pid": process.pid if process is not None else None,
                      "process_poll": process.poll() if process is not None else None,
                      "descriptor": descriptor}
        try:
            diagnostic["bus_owner"] = extension.connection.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "GetNameOwner",
                GLib.Variant("(s)", ("org.punto.Switcher.SessionBridge1",)),
                GLib.VariantType("(s)"), Gio.DBusCallFlags.NO_AUTO_START,
                100, None).unpack()[0]
        except GLib.Error as error:
            diagnostic["bus_owner_error"] = str(error)
        print("observer_failure_context=" + json.dumps(diagnostic), file=sys.stderr)
        raise
    finally:
        if process is not None:
            before_cleanup = process.poll()
            if before_cleanup is None:
                process.terminate()
            output, error = process.communicate(timeout=2)
            print("observer_helper_terminal=" + json.dumps({
                "pid": process.pid, "before_cleanup": before_cleanup,
                "exit_code": process.returncode, "stdout": output, "stderr": error}),
                file=sys.stderr)
        status.close()
        extension.connection.unregister_object(extension.registration)
        extension.release_name()
        loop.quit()
        thread.join(timeout=2)
    print("test_desktop_observer_isolated_gdbus: OK")
    return 0


def peer_rebind_and_body_check(socket_path: str, helper_id: str,
                               old_ext: str, new_ext: str) -> int:
    c1 = peer_connection(socket_path)
    c2 = peer_connection(socket_path)
    c3 = peer_connection(socket_path)
    initial = c1.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if initial[0] != 0 or initial[1] != helper_id or initial[2] != old_ext:
        raise RuntimeError(f"pre-rebind private GetState failed: {initial!r}")
    print("READY", flush=True)
    if sys.stdin.readline().strip() != "GO":
        raise RuntimeError("peer rebind check did not receive GO")

    # During in-flight rebind: mutations/queries for old extension must be
    # rejected immediately, and shorter GetState deadlines must expire on time.
    mid_switch = c2.call_sync(
        None, PEER_PATH, PEER_IFACE, "Switch",
        GLib.Variant("(sssststttyy)",
                     (helper_id, old_ext, CLIENT_ID, initial[3], 1,
                      DIGEST, monotonic_us() + 500_000, initial[5], initial[6],
                      initial[7], 1)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if mid_switch[0] != 11 or mid_switch[1] != "":
        raise RuntimeError(f"in-flight Switch was not rejected: {mid_switch!r}")
    mid_op = c2.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetOperation",
        GLib.Variant("(sssstst)",
                     (helper_id, old_ext, CLIENT_ID, initial[3], 1,
                      DIGEST, monotonic_us() + 500_000)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if mid_op[0] != 11 or mid_op[1] != "":
        raise RuntimeError(f"in-flight GetOperation was not rejected: {mid_op!r}")
    short_started = monotonic_us()
    short_state = c2.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, short_started + 20_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if short_state[0] != 21 or short_state[1] != helper_id:
        raise RuntimeError(f"short private deadline during rebind failed: {short_state!r}")

    loop = GLib.MainLoop()
    held_results = []

    def received(peer, result):
        try:
            held_results.append(peer.call_finish(result).unpack())
        except GLib.Error as error:
            held_results.append(str(error))
        loop.quit()

    c1.call(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None,
        received)
    c1.flush_sync(None)
    c3.call(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None,
        None)
    c3.flush_sync(None)
    time.sleep(0.01)
    c3.close_sync(None)
    print("INFLIGHT", flush=True)
    bound = GLib.timeout_add(1000, lambda: (loop.quit(), GLib.SOURCE_REMOVE)[1])
    loop.run()
    GLib.source_remove(bound)
    if (len(held_results) != 1 or not isinstance(held_results[0], tuple) or
            held_results[0][0] != 0 or held_results[0][1] != helper_id or
            held_results[0][2] != new_ext):
        raise RuntimeError(f"first private GetState during rebind failed: {held_results!r}")
    state = held_results[0]
    stale_switch = c1.call_sync(
        None, PEER_PATH, PEER_IFACE, "Switch",
        GLib.Variant("(sssststttyy)",
                     (helper_id, old_ext, CLIENT_ID, state[3], 1,
                      DIGEST, monotonic_us() + 500_000, state[5], state[6],
                      state[7], 1)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if stale_switch[0] != 11 or stale_switch[1] != new_ext:
        raise RuntimeError(f"old-extension Switch crossed rebind: {stale_switch!r}")
    stale_op = c1.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetOperation",
        GLib.Variant("(sssstst)",
                     (helper_id, old_ext, CLIENT_ID, state[3], 1,
                      DIGEST, monotonic_us() + 500_000)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if stale_op[0] != 11 or stale_op[1] != new_ext:
        raise RuntimeError(f"old-extension GetOperation crossed rebind: {stale_op!r}")

    token = "ab" * 32
    sha = "cd" * 32
    for args, expected in (
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 0, 4, sha), 1),
            ((helper_id, os.getpid(), monotonic_us() - 1, token, 0, 4, sha), 3),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, "", 0, 4, sha), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, -1, -1, ""), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 4, 4, sha), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 0, 130, sha), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 0, 4, "bad"), 2)):
        reply = c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ConfirmInsertedBody",
            GLib.Variant("(sutsiis)", args),
            GLib.VariantType("(ustssottuiiiiiss)"),
            Gio.DBusCallFlags.NONE, 300, None).unpack()
        if reply[0] != expected or reply[1] != helper_id or reply[14] or reply[15]:
            raise RuntimeError(f"ConfirmInsertedBody mismatch for {args!r}: {reply!r}")
    try:
        c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ConfirmInsertedBody",
            GLib.Variant("(suts)", (helper_id, os.getpid(), monotonic_us() + 300_000, token)),
            None, Gio.DBusCallFlags.NONE, 300, None)
        raise RuntimeError("ConfirmInsertedBody accepted wrong wire signature")
    except GLib.Error:
        pass
    for args, expected in (
            ((helper_id, os.getpid(), monotonic_us() + 300_000, "", -1, -1, ""), 1),
            ((helper_id, os.getpid(), monotonic_us() - 1, token, -1, -1, ""), 3),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, "bad", -1, -1, ""), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 0, 4, "bad"), 2)):
        reply = c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ObserveTypingPosition",
            GLib.Variant("(sutsiis)", args),
            GLib.VariantType("(ustssottuiiiiissii)"),
            Gio.DBusCallFlags.NONE, 300, None).unpack()
        if (reply[0] != expected or reply[1] != helper_id or
                reply[14] or reply[15] or reply[16] != -1 or reply[17] != -1):
            raise RuntimeError(f"ObserveTypingPosition mismatch for {args!r}: {reply!r}")
        span = c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ObserveTypingSpan",
            GLib.Variant("(sutsiis)", args),
            GLib.VariantType("(ustssottuiiiiissiiiy)"),
            Gio.DBusCallFlags.NONE, 300, None).unpack()
        if (span[0] != expected or span[1] != helper_id or
                span[14] or span[15] or span[16] != -1 or span[17] != -1 or
                span[18] != -1 or span[19] != 0):
            raise RuntimeError(f"ObserveTypingSpan mismatch for {args!r}: {span!r}")
    for method in ("ObserveTypingPosition", "ObserveTypingSpan"):
        try:
            c1.call_sync(
                None, PEER_PATH, PEER_IFACE, method,
                GLib.Variant("(suts)", (helper_id, os.getpid(), monotonic_us() + 300_000, token)),
                None, Gio.DBusCallFlags.NONE, 300, None)
            raise RuntimeError(f"{method} accepted wrong wire signature")
        except GLib.Error:
            pass
    identity = "ef" * 32
    for args, expected in (
            ((helper_id, os.getpid(), monotonic_us() + 300_000, "", -1, -1, "", ""), 1),
            ((helper_id, os.getpid(), monotonic_us() - 1, token, -1, -1, "", ""), 3),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, "bad", -1, -1, "", ""), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, 0, 4, sha, "bad"), 2),
            ((helper_id, os.getpid(), monotonic_us() + 300_000, token, -1, -1, "", identity), 2)):
        legacy = c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ObserveSelection",
            GLib.Variant("(sutsiiss)", args),
            GLib.VariantType("(ustssottuiiiiisss)"),
            Gio.DBusCallFlags.NONE, 300, None).unpack()
        if (legacy[0] != expected or legacy[1] != helper_id or
                legacy[14] or legacy[15] or legacy[16]):
            raise RuntimeError(f"ObserveSelection mismatch for {args!r}: {legacy!r}")
        reply = c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ObserveSelectionPosition",
            GLib.Variant("(sutsiiss)", args),
            GLib.VariantType("(ustssottuiiiiisssoi)"),
            Gio.DBusCallFlags.NONE, 300, None).unpack()
        if (reply[0] != expected or reply[1] != helper_id or
                reply[14] or reply[15] or reply[16] or
                reply[17] != "/" or reply[18] != -1):
            raise RuntimeError(f"ObserveSelectionPosition mismatch for {args!r}: {reply!r}")
    try:
        c1.call_sync(
            None, PEER_PATH, PEER_IFACE, "ObserveSelectionPosition",
            GLib.Variant("(sutsiis)", (helper_id, os.getpid(), monotonic_us() + 300_000, token, -1, -1, "")),
            None, Gio.DBusCallFlags.NONE, 300, None)
        raise RuntimeError("ObserveSelectionPosition accepted wrong wire signature")
    except GLib.Error:
        pass
    c2.close_sync(None)
    c1.close_sync(None)
    return 0


def check_extension_lifecycle_rebind(helper: Path, extension: FakeExtension,
                                     env: dict[str, str], root: Path,
                                     session_state: Path) -> None:
    new_ext = "22" * 16
    private_ext = "88" * 16
    superseded_ext = "99" * 16
    final_ext = "aa" * 16
    stale_ext = "cc" * 16
    shutdown_ext = "dd" * 16
    third_ext = "66" * 16
    fourth_ext = "77" * 16
    connection = new_message_bus_connection()
    foreign_connection = new_message_bus_connection()
    process = None
    try:
        session_state.write_text("user-manager\n", encoding="ascii")
        extension.extension_id = EXTENSION_ID
        extension.require_bound_helper = True
        extension.bind_override = None
        extension.bind_hold = False
        extension.bind_held.clear()
        extension.pending_binds.clear()
        extension.bind_state_file = None
        extension.state_hold_client = None
        process = subprocess.Popen(
            [str(helper)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
        original = descriptor["helper_instance"]
        if extension.bound_helper != original:
            raise RuntimeError("lifecycle test helper did not bind at startup")

        before = len(extension.calls)
        foreign_connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        for path, iface, uuid, state_dict in (
                ("/org/gnome/Shell", "org.gnome.Shell.Extensions",
                 "other-extension@example.org", {"state": GLib.Variant("d", 1.0)}),
                ("/org/gnome/Shell/Other", "org.gnome.Shell.Extensions",
                 "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)}),
                ("/org/gnome/Shell", "org.gnome.Shell.Other",
                 "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)}),
                ("/org/gnome/Shell", "org.gnome.Shell.Extensions",
                 "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 2.0)}),
                ("/org/gnome/Shell", "org.gnome.Shell.Extensions",
                 "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 6.0)}),
                ("/org/gnome/Shell", "org.gnome.Shell.Extensions",
                 "punto-input-source@antonshalin76", {"state": GLib.Variant("i", 1)}),
                ("/org/gnome/Shell", "org.gnome.Shell.Extensions",
                 "punto-input-source@antonshalin76", {})):
            extension.connection.emit_signal(
                None, path, iface, "ExtensionStateChanged",
                GLib.Variant("(sa{sv})", (uuid, state_dict)))
        foreign_connection.flush_sync(None)
        extension.connection.flush_sync(None)
        time.sleep(0.05)
        steady = observer_read(connection)
        if (steady != (0, original, EXTENSION_ID, 7, 8, 0) or
                any(m == "BindHelper" for m, _ in extension.calls[before:]) or
                process.poll() is not None):
            raise RuntimeError(f"inapplicable signals triggered rebind: {steady!r} {extension.calls[before:]!r}")

        # Deterministic in-flight BindHelper hold: shorter observer deadline
        # expires without cancelling rebind, and in-flight observer GetState
        # completes with the fresh extension identity without helper restart.
        before = len(extension.calls)
        extension.extension_id = new_ext
        extension.bound_helper = None
        extension.bind_hold = True
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8) or extension.bound_helper != original:
            raise RuntimeError("activation with new EXTENSION_ID did not start BindHelper")
        short_observer = observer_read(connection, monotonic_us() + 20_000)
        if short_observer[0] != 21 or process.poll() is not None:
            raise RuntimeError(f"short observer deadline during rebind failed: {short_observer!r}")
        obs_out = []

        def run_observer():
            try:
                obs_out.append(observer_read(connection))
            except GLib.Error as err:
                obs_out.append(str(err))

        obs_thread = threading.Thread(target=run_observer)
        obs_thread.start()
        time.sleep(0.015)
        if [m for m, _ in extension.calls[before:]] != ["BindHelper"]:
            raise RuntimeError(f"observer GetState crossed before BindHelper reply: {extension.calls[before:]!r}")
        bind_inv, bind_ext = extension.pending_binds.pop(0)
        bind_inv.return_value(GLib.Variant("(us)", (0, bind_ext)))
        obs_thread.join(timeout=1)
        if (obs_thread.is_alive() or obs_out != [(0, original, new_ext, 7, 8, 0)] or
                [m for m, _ in extension.calls[before:]] != ["BindHelper", "GetState"] or
                process.poll() is not None):
            raise RuntimeError(
                f"in-flight observer GetState after new EXTENSION_ID failed: "
                f"{obs_out!r} calls={extension.calls[before:]!r}")

        # Deterministic in-flight BindHelper hold for private peer: old-instance
        # Switch/GetOperation rejected, shorter deadline expires, disconnected
        # held peer cancelled, live held GetState succeeds with new identity.
        peer_proc = subprocess.Popen(
            ["sudo", "-n", "/usr/bin/python3", str(Path(__file__).resolve()),
             "--peer-rebind-check", str(descriptor["socket_path"]),
             str(original), new_ext, private_ext],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            ready, _unused, _errors = select.select([peer_proc.stdout], [], [], 3)
            if not ready or peer_proc.stdout.readline().strip() != "READY":
                raise RuntimeError("private rebind peer did not reach READY")
            before = len(extension.calls)
            extension.extension_id = private_ext
            extension.bound_helper = None
            extension.bind_hold = True
            extension.bind_held.clear()
            extension.connection.emit_signal(
                None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
                "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                    "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
            if not extension.bind_held.wait(0.8) or extension.bound_helper != original:
                raise RuntimeError("private rebind activation did not start BindHelper")
            peer_proc.stdin.write("GO\n")
            peer_proc.stdin.flush()
            inflight, _unused, _errors = select.select([peer_proc.stdout], [], [], 2)
            if not inflight or peer_proc.stdout.readline().strip() != "INFLIGHT":
                raise RuntimeError("private rebind peer did not reach INFLIGHT")
            time.sleep(0.015)
            if [m for m, _ in extension.calls[before:]] != ["BindHelper"]:
                raise RuntimeError(
                    f"private call crossed before BindHelper reply: {extension.calls[before:]!r}")
            bind_inv, bind_ext = extension.pending_binds.pop(0)
            bind_inv.return_value(GLib.Variant("(us)", (0, bind_ext)))
            peer_out, peer_err = peer_proc.communicate(timeout=3)
            if peer_proc.returncode != 0:
                raise RuntimeError(f"private rebind/body check failed: {peer_out!r} {peer_err!r}")
            if ([m for m, _ in extension.calls[before:]] != ["BindHelper", "GetState"] or
                    process.poll() is not None):
                raise RuntimeError(
                    f"private rebind emitted unexpected calls: {extension.calls[before:]!r}")
        finally:
            if peer_proc.poll() is None:
                peer_proc.terminate()
                peer_proc.communicate(timeout=2)

        # Superseded rebind: first BindHelper is cancelled and ignored; held
        # observer read receives the second BindHelper's identity.
        before = len(extension.calls)
        extension.extension_id = superseded_ext
        extension.bound_helper = None
        extension.bind_hold = True
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8):
            raise RuntimeError("superseded rebind R1 did not start")
        sup_out = []

        def run_superseded_observer():
            try:
                sup_out.append(observer_read(connection))
            except GLib.Error as err:
                sup_out.append(str(err))

        sup_thread = threading.Thread(target=run_superseded_observer)
        sup_thread.start()
        time.sleep(0.01)
        extension.extension_id = final_ext
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8) or len(extension.pending_binds) != 2:
            raise RuntimeError("superseded rebind R2 did not start")
        r1_inv, r1_ext = extension.pending_binds.pop(0)
        r1_inv.return_value(GLib.Variant("(us)", (0, r1_ext)))
        time.sleep(0.015)
        if sup_out or [m for m, _ in extension.calls[before:]] != ["BindHelper", "BindHelper"]:
            raise RuntimeError(
                f"superseded R1 released read or applied stale bind: "
                f"{sup_out!r} calls={extension.calls[before:]!r}")
        r2_inv, r2_ext = extension.pending_binds.pop(0)
        r2_inv.return_value(GLib.Variant("(us)", (0, r2_ext)))
        sup_thread.join(timeout=1)
        if (sup_thread.is_alive() or sup_out != [(0, original, final_ext, 7, 8, 0)] or
                process.poll() is not None):
            raise RuntimeError(f"superseded rebind R2 did not complete observer read: {sup_out!r}")

        # Inactive signal cancels pending rebind, releases held read promptly,
        # and ignores late reply from the cancelled BindHelper.
        extension.extension_id = final_ext
        extension.bind_hold = True
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8):
            raise RuntimeError("inactive-cancel rebind did not start")
        inactive_out = []

        def run_inactive_observer():
            try:
                inactive_out.append(observer_read(connection))
            except GLib.Error as err:
                inactive_out.append(str(err))

        inactive_thread = threading.Thread(target=run_inactive_observer)
        inactive_thread.start()
        time.sleep(0.01)
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 2.0)})))
        inactive_thread.join(timeout=1)
        if inactive_thread.is_alive() or inactive_out != [(0, original, final_ext, 7, 8, 0)]:
            raise RuntimeError(f"inactive signal did not release held observer read: {inactive_out!r}")
        r3_inv, _ = extension.pending_binds.pop(0)
        r3_inv.return_value(GLib.Variant("(us)", (0, "bb" * 16)))
        time.sleep(0.015)
        if observer_read(connection) != (0, original, final_ext, 7, 8, 0) or process.poll() is not None:
            raise RuntimeError("cancelled BindHelper late reply corrupted extension identity")

        # Disconnected observer during held rebind releases the public slot.
        extension.bind_hold = True
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8):
            raise RuntimeError("observer-disconnect rebind did not start")
        disconnected = new_message_bus_connection()
        disconnected.call(
            "org.punto.Switcher.SessionBridge1", OBSERVER_PATH, OBSERVER_IFACE,
            "ReadState", GLib.Variant("(t)", (monotonic_us() + 100_000,)),
            GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 300, None, None)
        disconnected.flush_sync(None)
        time.sleep(0.01)
        disconnected.close_sync(None)
        time.sleep(0.015)
        r4_inv, r4_ext = extension.pending_binds.pop(0)
        r4_inv.return_value(GLib.Variant("(us)", (0, r4_ext)))
        time.sleep(0.015)
        extension.bind_hold = False
        if observer_read(connection) != (0, original, final_ext, 7, 8, 0) or process.poll() is not None:
            raise RuntimeError("disconnected held observer retained public slot")

        before = len(extension.calls)
        extension.bind_override = (0, "not-a-valid-extension-id")
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        deadline = time.monotonic() + 0.5
        while len(extension.calls) == before and time.monotonic() < deadline:
            time.sleep(0.01)
        extension.bind_override = None
        time.sleep(0.02)
        still_valid = observer_read(connection)
        if still_valid != (0, original, final_ext, 7, 8, 0) or process.poll() is not None:
            raise RuntimeError(f"malformed BindHelper reply corrupted binding: {still_valid!r}")

        before = len(extension.calls)
        session_state.write_text("inactive\n", encoding="ascii")
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        _, errors = process.communicate(timeout=2)
        if "Sanitizer:" in errors or "runtime error:" in errors:
            raise RuntimeError(f"observer shutdown diagnostics: {errors[:1200]}")
        if process.returncode != 1 or len(extension.calls) != before:
            raise RuntimeError(
                f"pre-bind authority drift bound or retained helper: "
                f"rc={process.returncode} calls={extension.calls[before:]!r}")
        process = None

        session_state.write_text("user-manager\n", encoding="ascii")
        extension.extension_id = EXTENSION_ID
        extension.bound_helper = None
        process = subprocess.Popen(
            [str(helper)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
        extension.extension_id = third_ext
        extension.bound_helper = None
        extension.bind_state_file = session_state
        extension.bind_state_value = "inactive"
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        process.wait(timeout=2)
        extension.bind_state_file = None
        if process.returncode != 1:
            raise RuntimeError(f"post-bind authority drift accepted rebind: rc={process.returncode}")
        process = None

        # Genuine stale binding without ExtensionStateChanged must never adopt
        # an unexpected extension identity from GetState.
        session_state.write_text("user-manager\n", encoding="ascii")
        extension.extension_id = EXTENSION_ID
        extension.bound_helper = None
        process = subprocess.Popen(
            [str(helper)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
        extension.extension_id = stale_ext
        try:
            stale_reply = observer_read(connection)
        except GLib.Error:
            stale_reply = None
        process.wait(timeout=2)
        if (stale_reply is not None and stale_reply[0] == 0) or process.returncode != 1:
            raise RuntimeError(
                f"unexpected GetState identity was accepted: {stale_reply!r} rc={process.returncode}")
        process = None

        # Shutdown during held rebind cleanly cancels held reads and exits 0.
        session_state.write_text("user-manager\n", encoding="ascii")
        extension.extension_id = EXTENSION_ID
        extension.bound_helper = None
        process = subprocess.Popen(
            [str(helper)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
        extension.extension_id = shutdown_ext
        extension.bind_hold = True
        extension.bind_held.clear()
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        if not extension.bind_held.wait(0.8):
            raise RuntimeError("shutdown-during-rebind BindHelper did not start")
        shut_out = []

        def run_shutdown_observer():
            try:
                shut_out.append(observer_read(connection))
            except GLib.Error:
                shut_out.append("DBusError")

        shut_thread = threading.Thread(target=run_shutdown_observer)
        shut_thread.start()
        time.sleep(0.015)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=2)
        shut_thread.join(timeout=1)
        extension.pending_binds.clear()
        extension.bind_hold = False
        if (shut_thread.is_alive() or process.returncode != 0 or
                (shut_out and shut_out[0] != "DBusError" and shut_out[0][0] == 0)):
            raise RuntimeError(
                f"shutdown during held rebind failed: {shut_out!r} rc={process.returncode}")
        process = None

        session_state.write_text("user-manager\n", encoding="ascii")
        extension.extension_id = EXTENSION_ID
        extension.bound_helper = None
        process = subprocess.Popen(
            [str(helper)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        descriptor = wait_for_descriptor(root / "punto/session-bridge.json", process)
        initial = observer_read(connection)
        if initial[0] != 0 or initial[2] != EXTENSION_ID:
            raise RuntimeError(f"outstanding-work setup failed: {initial!r}")
        extension.state_hold_client = extension.calls[-1][1][1]
        extension.state_held.clear()
        held_out = []

        def run_held():
            try:
                held_out.append(observer_read(connection))
            except GLib.Error:
                held_out.append("DBusError")

        held_thread = threading.Thread(target=run_held)
        held_thread.start()
        if not extension.state_held.wait(0.2):
            raise RuntimeError("outstanding-work barrier was not reached")
        before = len(extension.calls)
        extension.extension_id = fourth_ext
        extension.bound_helper = None
        extension.connection.emit_signal(
            None, "/org/gnome/Shell", "org.gnome.Shell.Extensions",
            "ExtensionStateChanged", GLib.Variant("(sa{sv})", (
                "punto-input-source@antonshalin76", {"state": GLib.Variant("d", 1.0)})))
        extension.connection.flush_sync(None)
        time.sleep(0.03)
        if any(m == "BindHelper" for m, _ in extension.calls[before:]):
            raise RuntimeError("activation rebound while upstream work was outstanding")
        held_invocation = extension.pending_invocations.pop()
        held_invocation.return_value(GLib.Variant(
            "(ussttty)", (20, fourth_ext, "", 0, 7, extension.state_generation, 255)))
        held_thread.join(timeout=1)
        process.wait(timeout=2)
        if (held_thread.is_alive() or process.returncode != 1 or
                (held_out and held_out[0] != "DBusError" and held_out[0][0] == 0)):
            raise RuntimeError(f"outstanding work did not keep restart semantics: {held_out!r} rc={process.returncode}")
        process = None
        print("LIFECYCLE_REBIND_AND_INSERTED_BODY_WIRE: OK", flush=True)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.communicate(timeout=2)
        extension.extension_id = EXTENSION_ID
        extension.require_bound_helper = False
        extension.bind_override = None
        extension.bind_hold = False
        extension.bind_held.clear()
        extension.pending_binds.clear()
        extension.bind_state_file = None
        extension.state_hold_client = None
        foreign_connection.close_sync(None)
        connection.close_sync(None)


def probe_peer(socket_path: str, helper_id: str) -> int:
    deadline = monotonic_us() + 100_000
    try:
        connection = peer_connection(socket_path)
        state = connection.call_sync(
            None, PEER_PATH, PEER_IFACE, "GetState",
            GLib.Variant("(st)", (CLIENT_ID, deadline)),
            GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 250, None
        ).unpack()
        observed = monotonic_us()
        connection.close_sync(None)
        if (observed >= deadline or state[0] != 0 or
                state[1] != helper_id or state[2] != EXTENSION_ID or
                state[3] != LEASE_ID or state[4] <= observed or
                state[7] not in (0, 1)):
            return 2
    except GLib.Error:
        return 2
    return 0


def peer_state_outcome(socket_path: str, expected: int) -> int:
    connection = peer_connection(socket_path)
    state = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None)
    if state.unpack()[0] != expected:
        raise RuntimeError(f"unexpected state outcome: {state.unpack()!r}")
    try:
        connection.close_sync(None)
    except GLib.Error:
        pass
    return 0


def peer_switch_then_revocation(socket_path: str, helper_id: str) -> int:
    connection = peer_connection(socket_path)
    state = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetState",
        GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 500_000)),
        GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    switched = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "Switch",
        GLib.Variant("(sssststttyy)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, state[3], 1,
                      DIGEST, monotonic_us() + 500_000, state[5], state[6],
                      state[7], 1)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if switched[0] != 1:
        raise RuntimeError(f"attempted Switch lost terminal result: {switched!r}")
    operation = connection.call_sync(
        None, PEER_PATH, PEER_IFACE, "GetOperation",
        GLib.Variant("(sssstst)",
                     (helper_id, EXTENSION_ID, CLIENT_ID, state[3], 1,
                      DIGEST, monotonic_us() + 500_000)),
        GLib.VariantType("(usstty)"), Gio.DBusCallFlags.NONE, 1000, None
    ).unpack()
    if operation[0] != 15:
        raise RuntimeError(f"revoked follow-up was forwarded: {operation!r}")
    return 0


def _write_proc_file(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    if isinstance(data, str):
        path.write_text(data, encoding="ascii")
    else:
        path.write_bytes(data)
    path.chmod(0o444)


def _uid_map_line(ns_uid: int, host_uid: int, count: int) -> str:
    return f"{ns_uid:10d}{host_uid:11d}{count:11d}\n"


def _authorization_environment(proc_root: Path, daemon_exe: Path | None) -> dict[str, str]:
    environment = os.environ.copy()
    environment["PUNTO_TEST_PROC_ROOT"] = str(proc_root)
    if daemon_exe is not None:
        environment["PUNTO_TEST_DAEMON_EXE"] = str(daemon_exe)
    else:
        environment.pop("PUNTO_TEST_DAEMON_EXE", None)
    return environment


def _protected_daemon_exe(root: Path) -> Path:
    daemon = root / "punto-daemon"
    daemon.write_bytes(b"\x7fELF")
    daemon.chmod(0o755)
    return daemon


def _daemon_peer_tree(proc_root: Path, pid: int, *, cgroup: str,
                      cmdline: bytes, comm: str, daemon_exe: Path) -> None:
    peer = proc_root / str(pid)
    peer.mkdir(parents=True, exist_ok=True)
    _write_proc_file(peer / "cgroup", cgroup)
    _write_proc_file(peer / "cmdline", cmdline)
    _write_proc_file(peer / "comm", comm)
    exe = peer / "exe"
    if exe.exists() or exe.is_symlink():
        exe.unlink()
    exe.symlink_to(daemon_exe)


def probe_authorize_peer(helper: Path, peer_uid: int, peer_pid: int,
                         environment: dict[str, str]) -> tuple[int, str]:
    result = subprocess.run(
        [str(helper), "--authorize-peer", str(peer_uid), str(peer_pid)],
        env=environment, check=False, capture_output=True, text=True, timeout=2)
    return result.returncode, result.stdout.strip()


def expect_authorize_peer(helper: Path, peer_uid: int, peer_pid: int,
                          environment: dict[str, str], accepted: bool,
                          label: str) -> None:
    code, output = probe_authorize_peer(helper, peer_uid, peer_pid, environment)
    expected = "accepted=1" if accepted else "accepted=0"
    if output != expected or (code == 0) != accepted:
        raise RuntimeError(
            f"{label}: output={output!r} code={code}, expected {expected}")


def check_authorization_seam(helper: Path) -> None:
    overflow_uid = 65534
    self_uid = os.getuid()
    peer_pid = 4242
    with tempfile.TemporaryDirectory(prefix="punto-bridge-auth-") as root_name:
        root = Path(root_name)
        proc_root = root / "proc"
        daemon_exe = _protected_daemon_exe(root)
        _write_proc_file(proc_root / "sys" / "kernel" / "overflowuid",
                         f"{overflow_uid}\n")
        host_root_env = _authorization_environment(proc_root, daemon_exe)
        _write_proc_file(proc_root / "self" / "uid_map",
                         _uid_map_line(0, 0, 4294967295))
        expect_authorize_peer(helper, 0, 1, host_root_env, True,
                              "literal UID 0 in the host-root UID namespace")

        _write_proc_file(proc_root / "self" / "uid_map",
                         _uid_map_line(self_uid, self_uid, 1))
        expect_authorize_peer(
            helper, 0, 1, host_root_env, False,
            "literal UID 0 without a host-root namespace mapping")
        _daemon_peer_tree(
            proc_root, peer_pid,
            cgroup="0::/system.slice/udevmon.service\n",
            cmdline=os.fsencode(daemon_exe) + b"\x00",
            comm="punto-daemon\n", daemon_exe=daemon_exe)
        mapped_env = _authorization_environment(proc_root, daemon_exe)
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, mapped_env, True,
            "overflow UID with namespace-mapped genuine daemon provenance")
        expect_authorize_peer(
            helper, self_uid, peer_pid, mapped_env, False,
            "same-user peer with daemon provenance")
        expect_authorize_peer(
            helper, overflow_uid, 0, mapped_env, False,
            "overflow UID without peer PID provenance")

        _write_proc_file(proc_root / "self" / "uid_map",
                         _uid_map_line(self_uid, self_uid, 1) +
                         _uid_map_line(0, 0, 1))
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, mapped_env, False,
            "overflow UID with a non-singleton helper mapping")
        _write_proc_file(proc_root / "self" / "uid_map",
                         _uid_map_line(self_uid, self_uid, 1))

        _write_proc_file(proc_root / str(peer_pid) / "comm", "not-punto\n")
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, mapped_env, False,
            "overflow UID with wrong process name")
        _write_proc_file(proc_root / str(peer_pid) / "comm", "punto-daemon\n")

        _write_proc_file(proc_root / str(peer_pid) / "cmdline",
                         os.fsencode(daemon_exe) + b"\x00--other\x00")
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, mapped_env, False,
            "overflow UID with extra daemon arguments")
        _write_proc_file(proc_root / str(peer_pid) / "cmdline",
                         os.fsencode(daemon_exe) + b"\x00")

        daemon_exe.chmod(0o777)
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, mapped_env, False,
            "overflow UID with writable daemon executable")
        daemon_exe.chmod(0o755)

        _write_proc_file(proc_root / str(peer_pid) / "cgroup",
                         "0::/system.slice/ssh.service\n")
        unproven_env = _authorization_environment(proc_root, daemon_exe)
        expect_authorize_peer(
            helper, overflow_uid, peer_pid, unproven_env, False,
            "overflow UID without genuine daemon cgroup provenance")


def wait_for_descriptor(path: Path, process: subprocess.Popen,
                        timeout: float = 3.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and not path.is_symlink():
            value = json.loads(path.read_text(encoding="ascii"))
            if value.get("pid") == process.pid:
                return value
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"helper exited {process.returncode}: {stdout!r} {stderr!r}")
        time.sleep(0.02)
    raise RuntimeError("helper descriptor was not published")


def check_accessibility_contract(helper: Path, status: FakeAccessibilityStatus) -> None:
    with tempfile.TemporaryDirectory(prefix="punto-accessibility-") as root_value:
        root = Path(root_value)
        root.chmod(0o700)
        environment = os.environ.copy()
        environment["XDG_RUNTIME_DIR"] = str(root)
        environment["PUNTO_TEST_SESSION_MODE"] = "user-manager"
        environment.pop("PUNTO_TEST_SESSION_STATE_FILE", None)
        descriptor = root / "punto" / "session-bridge.json"

        def state_case(name: str, enabled: bool = False):
            state = root / name
            state.mkdir(mode=0o700)
            status.reset(enabled)
            status.marker = state / "accessibility-enrolled"
            env = environment.copy()
            env["STATE_DIRECTORY"] = str(state)
            return state, env

        def launch(env, ready: bool):
            started = time.monotonic()
            process = subprocess.Popen([str(helper)], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                if ready:
                    wait_for_descriptor(descriptor, process)
                    process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=3)
                expected = 0 if ready else 75
                if process.returncode != expected or descriptor.exists():
                    raise RuntimeError(f"accessibility startup expected {expected}: "
                                       f"exit={process.returncode} stderr={stderr!r}")
                if status.errors:
                    raise RuntimeError(f"accessibility fixture contract: {status.errors!r}")
                return stderr, time.monotonic() - started
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=3)

        state, env = state_case("first-false")
        launch(env, True)
        if (not secure_enrollment_marker(status.marker) or not status.marker_at_set
                or status.calls != [("Get", "IsEnabled"), ("Set", "IsEnabled", True),
                                    ("Get", "IsEnabled")] or not status.enabled):
            raise RuntimeError("first false startup did not durably enroll before one true Set/readback")
        enrollment = status.marker.stat()
        status.calls.clear()
        launch(env, True)
        if (status.calls != [("Get", "IsEnabled")] or
                status.marker.stat().st_ino != enrollment.st_ino):
            raise RuntimeError("restart/update rewrote enrollment or repeated Set")
        status.enabled = False
        status.calls.clear()
        warning, _elapsed = launch(env, True)
        if (status.calls != [("Get", "IsEnabled")] or status.enabled
                or "accessibility-disabled" not in warning):
            raise RuntimeError("explicit disable after enrollment was overridden or hidden")
        print("A11Y first-false/restart/update/explicit-disable PASS", flush=True)

        _state, env = state_case("already-true", True)
        launch(env, True)
        if not secure_enrollment_marker(status.marker) or status.calls != [("Get", "IsEnabled")]:
            raise RuntimeError("already-true startup failed enrollment or issued Set")
        print("A11Y already-true/no-exit-reset PASS", flush=True)

        for fault in ("get-error", "get-timeout", "set-denied", "set-timeout",
                      "readback-false", "readback-timeout", "shared-budget"):
            _state, env = state_case(fault)
            status.fault = fault
            _stderr, elapsed = launch(env, False)
            if elapsed > 1.6:
                raise RuntimeError(f"{fault} exceeded shared startup bound: {elapsed:.3f}s")
            premarker = fault.startswith("get-")
            if status.marker.exists() == premarker:
                raise RuntimeError(f"{fault} violated enrollment effect boundary")
            if premarker and any(call[0] == "Set" for call in status.calls):
                raise RuntimeError(f"{fault} wrote status after failed initial read")
            # A late public reply cannot make the failed helper publish later.
            time.sleep(0.25)
            if descriptor.exists():
                raise RuntimeError(f"{fault} published after startup failure")
            if not premarker:
                status.enabled = False
                status.fault = ""
                status.calls.clear()
                warning, _elapsed = launch(env, True)
                if any(call[0] == "Set" for call in status.calls) or "accessibility-disabled" not in warning:
                    raise RuntimeError(f"{fault} retried mutation after durable enrollment")
            print(f"A11Y {fault} PASS", flush=True)

        state, env = state_case("session-revoked-at-get")
        authority = root / "a11y-session-state"
        authority.write_text("user-manager\n", encoding="ascii")
        env["PUNTO_TEST_SESSION_STATE_FILE"] = str(authority)
        status.invalidate_session = authority
        launch(env, False)
        if status.marker.exists() or any(call[0] == "Set" for call in status.calls):
            raise RuntimeError("authority lost during initial Get crossed enrollment/Set boundary")
        print("A11Y initial-Get-session-revocation PASS", flush=True)

        for kind in ("missing-state", "absent-state", "unsafe-state", "state-symlink", "marker-symlink",
                     "marker-mode", "marker-nonempty", "marker-fifo", "marker-hardlink"):
            state, env = state_case(kind)
            if kind == "missing-state":
                env.pop("STATE_DIRECTORY")
            elif kind == "absent-state":
                env["STATE_DIRECTORY"] = str(root / "does-not-exist")
            elif kind == "unsafe-state":
                state.chmod(0o755)
            elif kind == "state-symlink":
                link = root / "linked-state"
                link.symlink_to(state, target_is_directory=True)
                env["STATE_DIRECTORY"] = str(link)
            elif kind == "marker-symlink":
                target = root / "marker-target"
                target.touch(mode=0o600)
                status.marker.symlink_to(target)
            elif kind == "marker-fifo":
                os.mkfifo(status.marker, mode=0o600)
            elif kind == "marker-hardlink":
                target = root / "hardlinked-marker-target"
                target.touch(mode=0o600)
                os.link(target, status.marker)
            else:
                status.marker.touch(mode=0o600)
                if kind == "marker-mode":
                    status.marker.chmod(0o644)
                else:
                    status.marker.write_text("not empty", encoding="ascii")
            _stderr, elapsed = launch(env, False)
            if elapsed > 1.6:
                raise RuntimeError(f"{kind} blocked startup: {elapsed:.3f}s")
            if any(call[0] == "Set" for call in status.calls):
                raise RuntimeError(f"{kind} reached status mutation")
            print(f"A11Y {kind} PASS", flush=True)

        for mode in ("wrong-uid", "inactive", "remote", "wrong-seat"):
            _state, env = state_case("foreign-" + mode)
            env["PUNTO_TEST_SESSION_MODE"] = mode
            launch(env, False)
            if status.marker.exists() or any(call[0] == "Set" for call in status.calls):
                raise RuntimeError(f"foreign session {mode} changed accessibility/enrollment")
        print("A11Y foreign-session/no-screen-reader-access PASS", flush=True)


def run_accessibility_contract(helper: Path) -> int:
    extension = FakeExtension()
    status = FakeAccessibilityStatus()
    loop = GLib.MainLoop()
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    try:
        check_accessibility_contract(helper, status)
    finally:
        status.close()
        extension.connection.unregister_object(extension.registration)
        extension.release_name()
        loop.quit()
        thread.join(timeout=2)
    print("test_session_bridge_accessibility_contract: OK")
    return 0


def run_contract(helper: Path, client: Path) -> int:
    check_authorization_seam(helper)
    extension = FakeExtension()
    status = FakeAccessibilityStatus()
    loop = GLib.MainLoop()
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    check_accessibility_contract(helper, status)
    status.reset(True)
    with tempfile.TemporaryDirectory(prefix="punto-session-bridge-") as root:
        runtime = Path(root)
        runtime.chmod(0o700)
        environment = os.environ.copy()
        environment["XDG_RUNTIME_DIR"] = str(runtime)
        state_directory = runtime / "accessibility-state"
        state_directory.mkdir(mode=0o700)
        environment["STATE_DIRECTORY"] = str(state_directory)
        status.marker = state_directory / "accessibility-enrolled"
        environment.pop("PUNTO_TEST_SESSION_MODE", None)
        expected_exit = {
            "inactive": 75,
            "zero": 75,
            "ambiguous": 75,
            "inventory-error": 75,
            "metadata-error": 75,
            "wrong-uid": 75,
            "wayland": 75,
            "remote": 75,
            "greeter": 75,
            "wrong-seat": 75,
            "lookup-error": 75,
            "direct-contradictory": 64,
        }
        for mode, exit_status in expected_exit.items():
            rejected_environment = environment.copy()
            rejected_environment["PUNTO_TEST_SESSION_MODE"] = mode
            rejected = subprocess.run(
                [str(helper)], env=rejected_environment, check=False,
                capture_output=True, text=True, timeout=3)
            if rejected.returncode != exit_status:
                raise RuntimeError(
                    f"session mode {mode} returned {rejected.returncode}, "
                    f"expected {exit_status}")
        extension.release_name()
        shell_absent = subprocess.run(
            [str(helper)], env=environment, check=False,
            capture_output=True, text=True, timeout=3)
        extension.acquire_name()
        if shell_absent.returncode != 75:
            raise RuntimeError("temporary Shell absence was not retryable")

        punto_runtime = runtime / "punto"
        punto_runtime.mkdir(mode=0o755)
        invalid_runtime = subprocess.run(
            [str(helper)], env=environment, check=False,
            capture_output=True, text=True, timeout=3)
        punto_runtime.chmod(0o700)
        if invalid_runtime.returncode != 64:
            raise RuntimeError("invalid runtime permissions were not permanent")

        state_file = runtime / "session-state"
        state_file.write_text("user-manager\n", encoding="ascii")
        state_environment = environment.copy()
        state_environment["PUNTO_TEST_SESSION_STATE_FILE"] = str(state_file)

        extension.bind_state_file = state_file
        startup_race = subprocess.run(
            [str(helper)], env=state_environment, check=False,
            capture_output=True, text=True, timeout=3)
        extension.bind_state_file = None
        if startup_race.returncode != 75:
            raise RuntimeError(
                f"startup session race returned {startup_race.returncode}, "
                "expected retryable rejection")
        descriptor_path = runtime / "punto" / "session-bridge.json"
        if descriptor_path.exists():
            raise RuntimeError("startup session race published a descriptor")

        state_file.write_text("user-manager\n", encoding="ascii")
        barrier_ready = runtime / "pre-publish-ready"
        barrier_release = runtime / "pre-publish-release"
        barrier_environment = state_environment.copy()
        barrier_environment["PUNTO_TEST_PRE_PUBLISH_READY"] = str(barrier_ready)
        barrier_environment["PUNTO_TEST_PRE_PUBLISH_RELEASE"] = str(
            barrier_release)
        publication_race = subprocess.Popen(
            [str(helper)], env=barrier_environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        barrier_deadline = time.monotonic() + 2
        while time.monotonic() < barrier_deadline and not barrier_ready.exists():
            if publication_race.poll() is not None:
                stdout, stderr = publication_race.communicate()
                raise RuntimeError(
                    f"pre-publication helper exited early: {stdout!r} {stderr!r}")
            time.sleep(0.005)
        if not barrier_ready.exists():
            publication_race.kill()
            raise RuntimeError("pre-publication barrier was not reached")
        state_file.write_text("ambiguous\n", encoding="ascii")
        barrier_release.write_text("release\n", encoding="ascii")
        publication_race.wait(timeout=3)
        if publication_race.returncode != 75 or descriptor_path.exists():
            raise RuntimeError("stale authority crossed descriptor publication")
        if list((runtime / "punto").glob("session-bridge-*.sock")):
            raise RuntimeError("pre-publication rejection retained its socket")

        state_file.write_text("user-manager\n", encoding="ascii")
        owner_barrier_ready = runtime / "owner-pre-publish-ready"
        owner_barrier_release = runtime / "owner-pre-publish-release"
        owner_barrier_environment = state_environment.copy()
        owner_barrier_environment["PUNTO_TEST_PRE_PUBLISH_READY"] = str(
            owner_barrier_ready)
        owner_barrier_environment["PUNTO_TEST_PRE_PUBLISH_RELEASE"] = str(
            owner_barrier_release)
        owner_race = subprocess.Popen(
            [str(helper)], env=owner_barrier_environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        owner_deadline = time.monotonic() + 2
        while time.monotonic() < owner_deadline and not owner_barrier_ready.exists():
            if owner_race.poll() is not None:
                stdout, stderr = owner_race.communicate()
                raise RuntimeError(
                    f"owner-race helper exited early: {stdout!r} {stderr!r}")
            time.sleep(0.005)
        if not owner_barrier_ready.exists():
            owner_race.kill()
            raise RuntimeError("owner-race barrier was not reached")
        replacement_owner = new_message_bus_connection()
        extension.release_name()
        acquire_name(replacement_owner, "org.gnome.Shell")
        owner_barrier_release.write_text("release\n", encoding="ascii")
        owner_race.wait(timeout=3)
        release_name(replacement_owner, "org.gnome.Shell")
        replacement_owner.close_sync(None)
        extension.acquire_name()
        if owner_race.returncode != 75 or descriptor_path.exists():
            raise RuntimeError("replaced Shell owner crossed descriptor publication")
        if list((runtime / "punto").glob("session-bridge-*.sock")):
            raise RuntimeError("owner-race rejection retained its socket")

        revoked_descriptor = None
        for revocation_mode in ("ambiguous", "inactive", "disappeared"):
            state_file.write_text("user-manager\n", encoding="ascii")
            revoked_process = subprocess.Popen(
                [str(helper)], env=state_environment, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            revoked_descriptor = wait_for_descriptor(
                descriptor_path, revoked_process)
            revoked_socket = str(revoked_descriptor["socket_path"])
            before_revocation = len(extension.calls)
            state_file.write_text(revocation_mode + "\n", encoding="ascii")
            revoked_call = subprocess.run(
                ["sudo", "-n", "/usr/bin/python3",
                 str(Path(__file__).resolve()), "--peer-state-outcome",
                 revoked_socket, "15"], check=False, capture_output=True,
                text=True, timeout=3)
            if revoked_call.returncode != 0:
                raise RuntimeError(
                    f"runtime {revocation_mode} did not fail closed: "
                    f"{revoked_call.stdout!r} {revoked_call.stderr!r}")
            revoked_process.wait(timeout=3)
            if (revoked_process.returncode != 1 or
                    len(extension.calls) != before_revocation):
                raise RuntimeError(
                    f"runtime {revocation_mode} forwarded work or retained helper")

        state_file.write_text("user-manager\n", encoding="ascii")
        uncertain_process = subprocess.Popen(
            [str(helper)], env=state_environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        uncertain_descriptor = wait_for_descriptor(
            descriptor_path, uncertain_process)
        extension.switch_state_file = state_file
        before_uncertain = len(extension.calls)
        uncertain_call = subprocess.run(
            ["sudo", "-n", "/usr/bin/python3", str(Path(__file__).resolve()),
             "--peer-switch-revocation",
             str(uncertain_descriptor["socket_path"]),
             str(uncertain_descriptor["helper_instance"])],
            check=False, capture_output=True, text=True, timeout=3)
        extension.switch_state_file = None
        if uncertain_call.returncode != 0:
            raise RuntimeError(
                f"post-dispatch revocation lost uncertainty semantics: "
                f"{uncertain_call.stdout!r} {uncertain_call.stderr!r}")
        uncertain_process.wait(timeout=3)
        uncertain_methods = [method for method, _ in
                             extension.calls[before_uncertain:]]
        if uncertain_process.returncode != 1 or uncertain_methods != [
                "GetState", "Switch"]:
            raise RuntimeError(
                f"revoked attempted Switch was replayed: {uncertain_methods!r}")

        state_file.write_text("user-manager\n", encoding="ascii")
        recovered_process = subprocess.Popen(
            [str(helper)], env=state_environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        recovered_descriptor = wait_for_descriptor(
            descriptor_path, recovered_process)
        if (revoked_descriptor is None or
                recovered_descriptor["helper_instance"] ==
                revoked_descriptor["helper_instance"]):
            raise RuntimeError("fresh helper reused a revoked identity")
        recovered_process.send_signal(signal.SIGTERM)
        recovered_process.wait(timeout=3)
        if recovered_process.returncode != 0:
            raise RuntimeError("fresh helper did not recover after transient ambiguity")

        extension.role = 0
        extension.state_generation = 8
        extension.operation_key = None
        extension.operation_result = None
        environment["PUNTO_TEST_SESSION_MODE"] = "direct"
        functional_calls_start = len(extension.calls)
        process = subprocess.Popen(
            [str(helper)], env=environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        root_helper = subprocess.run(
            ["sudo", "-n", str(helper)], env=environment, check=False,
            capture_output=True, text=True, timeout=3)
        if root_helper.returncode != 64:
            raise RuntimeError("helper did not reject UID 0 permanently")
        descriptor_path = runtime / "punto" / "session-bridge.json"
        descriptor = wait_for_descriptor(descriptor_path, process)
        expected_keys = {
            "protocol_version", "socket_path", "helper_instance", "pid",
            "start_time",
        }
        if set(descriptor) != expected_keys or descriptor["protocol_version"] != 1:
            raise RuntimeError(f"invalid descriptor: {descriptor!r}")
        if descriptor["pid"] != process.pid:
            raise RuntimeError("descriptor PID does not identify helper")
        socket_path = Path(str(descriptor["socket_path"]))
        if socket_path.parent != descriptor_path.parent or not socket_path.exists():
            raise RuntimeError("descriptor socket escaped its runtime directory")
        if socket_path.stat().st_mode & 0o777 != 0o600:
            raise RuntimeError("helper socket mode is not 0600")

        descriptor_json = descriptor_path.read_text(encoding="ascii")
        for field, invalid in (
                ("pid", int(descriptor["pid"]) + 1),
                ("start_time", int(descriptor["start_time"]) + 1)):
            invalid_descriptor = dict(descriptor)
            invalid_descriptor[field] = invalid
            descriptor_path.write_text(
                json.dumps(invalid_descriptor, separators=(",", ":")) + "\n",
                encoding="ascii")
            before = len(extension.calls)
            rejected_identity = subprocess.run(
                ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
                 "0", "0", "reject"], check=False, capture_output=True,
                text=True, timeout=2)
            if (rejected_identity.returncode != 0 or
                    len(extension.calls) != before):
                raise RuntimeError(
                    f"descriptor {field} mismatch crossed the client boundary")
        descriptor_path.write_text(descriptor_json, encoding="ascii")
        descriptor_path.write_text(
            "protocol_version: 1\n"
            f"socket_path: {descriptor['socket_path']}\n"
            f"helper_instance: {descriptor['helper_instance']}\n"
            f"pid: {descriptor['pid']}\n"
            f"start_time: {descriptor['start_time']}\n",
            encoding="ascii")
        before = len(extension.calls)
        yaml_descriptor = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "0", "reject"], check=False, capture_output=True,
            text=True, timeout=2)
        descriptor_path.write_text(descriptor_json, encoding="ascii")
        if yaml_descriptor.returncode != 0 or len(extension.calls) != before:
            raise RuntimeError("non-JSON descriptor crossed the client boundary")

        before = len(extension.calls)
        fifo_replacement = descriptor_path.with_suffix(".fifo")
        fifo_replacement.unlink(missing_ok=True)
        os.mkfifo(fifo_replacement, mode=0o600)
        os.replace(fifo_replacement, descriptor_path)
        fifo_client = subprocess.Popen(
            ["sudo", "-n", "timeout", "--signal=KILL", "3s",
             str(client), str(runtime), str(os.getuid()), "0", "0",
             "fifo-recovery"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            ready, _unused, _errors = select.select(
                [fifo_client.stdout], [], [], 2)
            line = fifo_client.stdout.readline().strip() if ready else ""
            if line != "FIFO_REJECTED":
                status = fifo_client.poll()
                stderr = (fifo_client.stderr.read()
                          if status is not None else "still running")
                raise RuntimeError(
                    "FIFO descriptor read did not reject boundedly: "
                    f"status={status} line={line!r} stderr={stderr!r}")
            if len(extension.calls) != before:
                raise RuntimeError("FIFO descriptor reached the extension")
            restored = descriptor_path.with_suffix(".restored")
            restored.write_text(descriptor_json, encoding="ascii")
            restored.chmod(0o600)
            os.replace(restored, descriptor_path)
            stdout, stderr = fifo_client.communicate(timeout=3)
            if fifo_client.returncode != 0 or "layout_bridge_verified" not in stdout:
                raise RuntimeError(
                    f"same client did not recover after descriptor restore: "
                    f"{stdout!r} {stderr!r}")
        finally:
            if fifo_client.poll() is None:
                fifo_client.communicate(timeout=4)
            if not descriptor_path.is_file():
                restored = descriptor_path.with_suffix(".cleanup")
                restored.write_text(descriptor_json, encoding="ascii")
                restored.chmod(0o600)
                os.replace(restored, descriptor_path)

        before = len(extension.calls)
        stalled_connect = subprocess.run(
            ["sudo", "-n", "env", "PUNTO_TEST_STALLED_CONNECT=1",
             str(client), str(runtime), str(os.getuid()), "0", "0",
             "connect-cancel"], check=False, capture_output=True, text=True,
            timeout=2)
        if stalled_connect.returncode != 0 or len(extension.calls) != before:
            raise RuntimeError(
                f"stalled connect was not cooperatively cancelled: "
                f"{stalled_connect.stdout!r} {stalled_connect.stderr!r}")

        unauthorized = False
        try:
            connection = peer_connection(str(socket_path))
            connection.call_sync(
                None, PEER_PATH, PEER_IFACE, "GetState",
                GLib.Variant("(st)", (CLIENT_ID, monotonic_us() + 100_000)),
                GLib.VariantType("(usssttty)"), Gio.DBusCallFlags.NONE,
                250, None)
        except GLib.Error:
            unauthorized = True
        if not unauthorized:
            raise RuntimeError("same-UID peer bypassed root-only admission")

        root_result = subprocess.run(
            ["sudo", "-n", "/usr/bin/python3", str(Path(__file__).resolve()),
             ("--peer-observe-client" if os.environ.get("PUNTO_OBSERVE_EDITOR_E2E") == "1"
              else "--peer-client"), str(socket_path),
             str(descriptor["helper_instance"])],
            check=False, capture_output=True, text=True, timeout=5)
        if root_result.returncode != 0:
            raise RuntimeError(
                f"root peer failed: {root_result.stdout!r} {root_result.stderr!r}")
        time.sleep(0.2)

        extension.role = 0
        extension.state_generation = 8
        extension.malformed_switch = True
        layout_result = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "1"], check=False, capture_output=True, text=True,
            timeout=5)
        if layout_result.returncode != 0:
            raise RuntimeError(
                f"desktop layout client failed: {layout_result.stdout!r} "
                f"{layout_result.stderr!r}")
        extension.malformed_switch = False
        verify_result = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "1", "1"], check=False, capture_output=True, text=True,
            timeout=5)
        if verify_result.returncode != 0:
            raise RuntimeError(
                f"desktop layout verification failed: "
                f"{verify_result.stdout!r} {verify_result.stderr!r}")
        time.sleep(0.1)

        before = len(extension.calls)
        extension.role = 0
        extension.state_generation = 8
        extension.delay_state_once_ms = 950
        extension.delay_state_attempts = 2
        recovered_state = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "1"], check=False, capture_output=True, text=True,
            timeout=5)
        if recovered_state.returncode != 0:
            raise RuntimeError(
                "desktop layout client did not recover a lost preflight "
                f"GetState: {recovered_state.stdout!r} "
                f"{recovered_state.stderr!r}")
        recovered_state_methods = [
            method for method, _values in extension.calls[before:]
        ]
        if recovered_state_methods != [
                "GetState", "GetState", "GetState", "Switch", "GetState"]:
            raise RuntimeError(
                "preflight recovery duplicated or skipped layout work: "
                f"{recovered_state_methods!r}")
        time.sleep(0.1)

        before = len(extension.calls)
        extension.role = 0
        extension.switch_outcome = 2
        rejected = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "1", "reject"], check=False, capture_output=True,
            text=True, timeout=5)
        if rejected.returncode != 0:
            raise RuntimeError(
                f"AlreadyCurrent was accepted: {rejected.stdout!r} "
                f"{rejected.stderr!r}")
        rejected_methods = [method for method, _values in extension.calls[before:]]
        if rejected_methods != ["GetState", "Switch"]:
            raise RuntimeError(
                f"terminal rejection triggered more work: {rejected_methods!r}")
        extension.switch_outcome = None

        before = len(extension.calls)
        extension.role = 0
        extension.switch_outcome = 18
        recovered_not_found = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "1"], check=False, capture_output=True, text=True,
            timeout=5)
        if recovered_not_found.returncode != 0:
            raise RuntimeError(
                f"Switch NotFound was not recovered through the journal: "
                f"{recovered_not_found.stdout!r} "
                f"{recovered_not_found.stderr!r}")
        not_found_methods = [method for method, _values
                             in extension.calls[before:]]
        if not_found_methods != ["GetState", "Switch", "GetOperation",
                                 "GetState"]:
            raise RuntimeError(
                f"Switch NotFound recovery was not exact: "
                f"{not_found_methods!r}")
        extension.switch_outcome = None

        cancel_marker = runtime / "cancel-after-switch"
        extension.role = 0
        extension.cancel_marker = cancel_marker
        cancel_environment = environment.copy()
        cancel_environment["PUNTO_TEST_CANCEL_MARKER"] = str(cancel_marker)
        before = len(extension.calls)
        cancelled = subprocess.run(
            ["sudo", "-n", "env",
             f"PUNTO_TEST_CANCEL_MARKER={cancel_marker}",
             str(client), str(runtime), str(os.getuid()),
             "0", "1", "cancel"], env=cancel_environment, check=False,
            capture_output=True, text=True, timeout=5)
        if cancelled.returncode != 0:
            raise RuntimeError(
                f"post-dispatch cancellation failed: {cancelled.stdout!r} "
                f"{cancelled.stderr!r}")
        cancelled_methods = [method for method, _values in extension.calls[before:]]
        if cancelled_methods != ["GetState", "Switch"]:
            raise RuntimeError(
                f"cancelled call queried operation: {cancelled_methods!r}")
        switch_deadline = extension.calls[before + 1][1][6]
        held_receivers = len(extension.pending_invocations)
        if not cancel_marker.exists() or held_receivers == 0:
            raise RuntimeError("cancelled Switch was not held at the extension")
        concurrent_state = subprocess.run(
            ["sudo", "-n", "/usr/bin/python3", str(Path(__file__).resolve()),
             "--probe-peer", str(socket_path),
             str(descriptor["helper_instance"])], check=False,
            capture_output=True, text=True, timeout=1)
        if (concurrent_state.returncode != 0 or
                monotonic_us() >= switch_deadline or
                len(extension.pending_invocations) != held_receivers or
                [method for method, _ in extension.calls[before:]] !=
                ["GetState", "Switch", "GetState"]):
            raise RuntimeError(
                "held Switch blocked another peer's fresh State: "
                f"status={concurrent_state.returncode} "
                f"stdout={concurrent_state.stdout!r} "
                f"stderr={concurrent_state.stderr!r}")
        extension.cancel_marker = None
        time.sleep(1.0)

        poison = runtime / "pump-after-completion"
        callback = runtime / "switch-callback-completed"
        flood = runtime / "flood-switch-pump"
        r3_failures: list[str] = []
        for marker in (poison, callback, flood):
            marker.unlink(missing_ok=True)
        flood_environment = environment.copy()
        flood_environment["PUNTO_TEST_FLOOD_MARKER"] = str(flood)
        flood_environment["PUNTO_TEST_POISON_MARKER"] = str(poison)
        flood_environment["PUNTO_TEST_CALLBACK_MARKER"] = str(callback)
        before = len(extension.calls)
        extension.role = 0
        extension.flood_marker = flood
        flooded_reply = subprocess.run(
            ["sudo", "-n", "timeout", "--signal=KILL", "3s", "env",
             f"PUNTO_TEST_FLOOD_MARKER={flood}",
             f"PUNTO_TEST_POISON_MARKER={poison}",
             f"PUNTO_TEST_CALLBACK_MARKER={callback}",
             str(client), str(runtime), str(os.getuid()), "0", "1"],
            env=flood_environment, check=False, capture_output=True,
            text=True, timeout=4)
        flooded_methods = [method for method, _values in extension.calls[before:]]
        if (flooded_reply.returncode != 0 or poison.exists() or
                not callback.exists() or flooded_methods != [
                    "GetState", "Switch", "GetState"]):
            r3_failures.append(
                "terminal Switch callback did not stop its flooded pump: "
                f"returncode={flooded_reply.returncode} methods={flooded_methods!r} "
                f"callback={callback.exists()} poison={poison.exists()}")

        for marker in (poison, callback, flood):
            marker.unlink(missing_ok=True)
        before = len(extension.calls)
        extension.role = 0
        extension.malformed_switch = True
        malformed_flood = subprocess.run(
            ["sudo", "-n", "timeout", "--signal=KILL", "3s", "env",
             f"PUNTO_TEST_FLOOD_MARKER={flood}",
             f"PUNTO_TEST_POISON_MARKER={poison}",
             f"PUNTO_TEST_CALLBACK_MARKER={callback}",
             str(client), str(runtime), str(os.getuid()), "0", "1"],
            env=flood_environment, check=False, capture_output=True,
            text=True, timeout=4)
        extension.malformed_switch = False
        malformed_methods = [
            method for method, _values in extension.calls[before:]]
        if (malformed_flood.returncode != 0 or poison.exists() or
                not callback.exists() or malformed_methods != [
                    "GetState", "Switch", "GetOperation", "GetState"] or
                malformed_methods.count("Switch") != 1):
            r3_failures.append(
                "foreign terminal reply was accepted or replayed under flood: "
                f"returncode={malformed_flood.returncode} "
                f"methods={malformed_methods!r} callback={callback.exists()} "
                f"poison={poison.exists()}")

        cancel_marker = runtime / "cancel-flood-after-switch"
        for marker in (poison, callback, flood, cancel_marker):
            marker.unlink(missing_ok=True)
        extension.role = 0
        extension.cancel_marker = cancel_marker
        before = len(extension.calls)
        cancelled_flood = subprocess.run(
            ["sudo", "-n", "timeout", "--signal=KILL", "3s", "env",
             f"PUNTO_TEST_FLOOD_MARKER={flood}",
             f"PUNTO_TEST_POISON_MARKER={poison}",
             f"PUNTO_TEST_CANCEL_MARKER={cancel_marker}",
             str(client), str(runtime), str(os.getuid()),
             "0", "1", "cancel"], env=flood_environment, check=False,
            capture_output=True, text=True, timeout=4)
        cancelled_methods = [
            method for method, _values in extension.calls[before:]]
        if (cancelled_flood.returncode != 0 or not flood.exists() or
                cancelled_methods != ["GetState", "Switch"] or
                cancelled_methods.count("Switch") != 1):
            r3_failures.append(
                "flooded sent Switch ignored cooperative cancellation: "
                f"returncode={cancelled_flood.returncode} "
                f"methods={cancelled_methods!r} flood={flood.exists()}")
        extension.cancel_marker = None
        time.sleep(1.0)

        for marker in (poison, callback, flood):
            marker.unlink(missing_ok=True)
        extension.role = 0
        extension.drop_switch_reply = True
        before = len(extension.calls)
        deadline_recovery = subprocess.run(
            ["sudo", "-n", "timeout", "--signal=KILL", "3s", "env",
             f"PUNTO_TEST_FLOOD_MARKER={flood}",
             f"PUNTO_TEST_POISON_MARKER={poison}",
             str(client), str(runtime), str(os.getuid()), "0", "1"],
            env=flood_environment, check=False, capture_output=True,
            text=True, timeout=4)
        extension.drop_switch_reply = False
        recovered_calls = extension.calls[before:]
        recovered_methods = [method for method, _values in recovered_calls]
        if (deadline_recovery.returncode != 0 or not flood.exists() or
                recovered_methods != [
                    "GetState", "Switch", "GetOperation", "GetState"] or
                recovered_methods.count("Switch") != 1):
            r3_failures.append(
                "flooded sent Switch did not enter identity recovery: "
                f"returncode={deadline_recovery.returncode} "
                f"methods={recovered_methods!r} flood={flood.exists()}")
        elif recovered_calls[2][1][1:6] != recovered_calls[1][1][1:6]:
            r3_failures.append("GetOperation changed original operation identity")
        extension.flood_marker = None
        if r3_failures:
            raise RuntimeError("; ".join(r3_failures))

        replacement_started = threading.Event()
        replacement_data: dict[str, object] = {}
        replacement_errors: list[BaseException] = []
        extension.replace_event = threading.Event()

        def replace_helper_after_journal() -> None:
            try:
                if not extension.replace_event.wait(timeout=2):
                    raise RuntimeError("replacement Switch was not journaled")
                process.kill()
                process.wait(timeout=2)
                # Leave the now-stale descriptor visible briefly. The root
                # client must keep pumping and bind only to the new helper.
                time.sleep(0.15)
                new_process = subprocess.Popen(
                    [str(helper)], env=environment, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                new_descriptor = wait_for_descriptor(
                    descriptor_path, new_process)
                replacement_data["process"] = new_process
                replacement_data["descriptor"] = new_descriptor
                replacement_started.set()
            except BaseException as error:
                replacement_errors.append(error)
                replacement_started.set()

        replacement_thread = threading.Thread(
            target=replace_helper_after_journal, daemon=True)
        replacement_thread.start()
        before = len(extension.calls)
        extension.role = 0
        recovered = subprocess.run(
            ["sudo", "-n", str(client), str(runtime), str(os.getuid()),
             "0", "1"], check=False, capture_output=True, text=True,
            timeout=5)
        replacement_thread.join(timeout=3)
        if replacement_thread.is_alive() or replacement_errors:
            raise RuntimeError(
                f"helper replacement failed: {replacement_errors!r}")
        if recovered.returncode != 0:
            raise RuntimeError(
                f"client did not recover through replacement helper: "
                f"{recovered.stdout!r} {recovered.stderr!r}")
        recovered_methods = [method for method, _values in extension.calls[before:]]
        if recovered_methods != ["GetState", "Switch", "BindHelper",
                                 "GetOperation", "GetState"]:
            raise RuntimeError(
                f"replacement recovery replayed or reordered calls: "
                f"{recovered_methods!r}")
        switch_values = extension.calls[before + 1][1]
        operation_values = extension.calls[before + 3][1]
        new_descriptor = replacement_data["descriptor"]
        if operation_values[:6] != (
                new_descriptor["helper_instance"], *switch_values[1:6]):
            raise RuntimeError(
                "replacement recovery changed operation identity or used "
                "the stale helper identity")
        process = replacement_data["process"]
        descriptor = replacement_data["descriptor"]
        socket_path = Path(str(descriptor["socket_path"]))
        extension.replace_event = None
        extension.operation_result = None

        held_peers: list[subprocess.Popen] = []
        try:
            for _index in range(4):
                held = subprocess.Popen(
                    ["sudo", "-n", "/usr/bin/python3",
                     str(Path(__file__).resolve()), "--hold-peer",
                     str(socket_path)], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                ready, _unused, _errors = select.select(
                    [held.stdout], [], [], 2)
                if not ready or held.stdout.readline().strip() != "READY":
                    raise RuntimeError("root peer did not reach held state")
                held_peers.append(held)
            fifth = subprocess.run(
                ["sudo", "-n", "/usr/bin/python3",
                 str(Path(__file__).resolve()), "--probe-peer",
                 str(socket_path), str(descriptor["helper_instance"])],
                check=False, capture_output=True,
                text=True, timeout=3)
            if fifth.returncode == 0:
                raise RuntimeError("fifth peer bypassed connection limit")
        finally:
            for held in held_peers:
                if held.stdin is not None:
                    held.stdin.close()
                held.wait(timeout=2)
        time.sleep(0.1)

        duplicate = subprocess.run(
            [str(helper)], env=environment, check=False,
            capture_output=True, text=True, timeout=3)
        if duplicate.returncode == 0:
            raise RuntimeError("duplicate helper acquired the active name")
        if json.loads(descriptor_path.read_text(encoding="ascii")) != descriptor:
            raise RuntimeError("duplicate helper replaced the active descriptor")

        replacement = descriptor_path.with_suffix(".replacement")
        replacement.write_text('{"newer":true}\n', encoding="ascii")
        replacement.chmod(0o600)
        os.replace(replacement, descriptor_path)
        extension.release_name()
        process.wait(timeout=3)
        if process.returncode != 1:
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"helper owner-loss exit was {process.returncode}: "
                f"{stdout!r} {stderr!r}")
        if not descriptor_path.exists():
            raise RuntimeError("helper teardown removed a rebound descriptor")
        if socket_path.exists():
            raise RuntimeError("helper teardown retained its owned socket")

        extension.acquire_name()
        replacement_process = subprocess.Popen(
            [str(helper)], env=environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        replacement_descriptor = wait_for_descriptor(
            descriptor_path, replacement_process)
        replacement_socket = Path(str(replacement_descriptor["socket_path"]))
        replacement_process.send_signal(signal.SIGTERM)
        replacement_process.wait(timeout=3)
        if replacement_process.returncode != 0:
            stdout, stderr = replacement_process.communicate()
            raise RuntimeError(
                f"replacement helper SIGTERM exit was "
                f"{replacement_process.returncode}: {stdout!r} {stderr!r}")
        if descriptor_path.exists() or replacement_socket.exists():
            raise RuntimeError("replacement helper retained its owned endpoint")
        if not secure_enrollment_marker(status.marker) or status.errors or any(
                call[0] == "Set" for call in status.calls):
            raise RuntimeError("session contract failed already-true enrollment or touched accessibility settings")
    status.close()
    loop.quit()
    thread.join(timeout=2)
    methods = [method for method, _values
               in extension.calls[functional_calls_start:]]
    if methods.count("BindHelper") != 3 or methods[2:7] != [
            "GetState", "Switch", "GetOperation", "Switch",
            "GetOperation"] or methods[7:12] != [
                "GetState", "Switch", "GetOperation", "GetState",
                "GetState"] or any(method not in {
                    "BindHelper", "GetState", "Switch", "GetOperation"
                } for method in methods):
        raise RuntimeError(f"unexpected extension call sequence: {methods!r}")
    print("test_session_bridge_e2e: OK")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--desktop-observer-contract":
        raise SystemExit(run_desktop_observer_contract(Path(sys.argv[2]).resolve()))
    if len(sys.argv) == 3 and sys.argv[1] == "--observer-private-four":
        raise SystemExit(observer_private_four(sys.argv[2]))
    if len(sys.argv) == 2 and sys.argv[1] == "--observer-foreign":
        try:
            observer_read(new_message_bus_connection())
        except GLib.Error:
            raise SystemExit(0)
        raise SystemExit("foreign observer was admitted")
    if len(sys.argv) == 3 and sys.argv[1] == "--accessibility-contract":
        raise SystemExit(run_accessibility_contract(Path(sys.argv[2]).resolve()))
    if len(sys.argv) == 4 and sys.argv[1] == "--peer-observe-client":
        raise SystemExit(peer_client(sys.argv[2], sys.argv[3], observe=True))
    if len(sys.argv) == 4 and sys.argv[1] == "--peer-client":
        raise SystemExit(peer_client(sys.argv[2], sys.argv[3]))
    if len(sys.argv) == 3 and sys.argv[1] == "--hold-peer":
        raise SystemExit(hold_peer(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "--probe-peer":
        raise SystemExit(probe_peer(sys.argv[2], sys.argv[3]))
    if len(sys.argv) == 4 and sys.argv[1] == "--peer-state-outcome":
        raise SystemExit(peer_state_outcome(sys.argv[2], int(sys.argv[3])))
    if len(sys.argv) == 6 and sys.argv[1] == "--peer-rebind-check":
        raise SystemExit(peer_rebind_and_body_check(
            sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]))
    if len(sys.argv) == 4 and sys.argv[1] == "--peer-switch-revocation":
        raise SystemExit(peer_switch_then_revocation(sys.argv[2], sys.argv[3]))
    if len(sys.argv) != 3:
        raise SystemExit("usage: test_session_bridge_e2e.py HELPER CLIENT")
    raise SystemExit(run_contract(Path(sys.argv[1]).resolve(),
                                  Path(sys.argv[2]).resolve()))
