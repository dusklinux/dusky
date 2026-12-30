"""Private-bus regressions for transient Paused during Next/Previous (Issue #405).

Runnable via `python3 -m unittest` or directly with `python3`.
Requires Python 3.15+, PyGObject, jq, busctl, and dbus-run-session.
"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
ROUTER = Path(os.environ.get("OSD_TEST_ROUTER", ROOT / "osd_router.sh"))
SELECTOR = Path(
    os.environ.get(
        "OSD_TEST_SELECTOR",
        ROOT.parents[1] / "audio/mpris_toggle/mpris_playback_selection.sh",
    )
)
MOCK_BUS_NAME = "org.mpris.MediaPlayer2.spotifast_mock"

MPRIS_XML = """<node><interface name="org.mpris.MediaPlayer2.Player">
  <method name="Play"/>
  <method name="Pause"/>
  <method name="Stop"/>
  <method name="Next"/>
  <method name="Previous"/>
  <property name="PlaybackStatus" type="s" access="read"/>
  <property name="Metadata" type="a{sv}" access="read"/>
  <property name="Position" type="x" access="read"/>
  <property name="CanControl" type="b" access="read"/>
  <property name="CanPlay" type="b" access="read"/>
  <property name="CanPause" type="b" access="read"/>
  <property name="CanGoNext" type="b" access="read"/>
  <property name="CanGoPrevious" type="b" access="read"/>
</interface></node>"""

NOTIFY_SHIM = """import fcntl, json, os, pathlib, sys

args = sys.argv[1:]
icon = ""
title = ""
i = 0
while i < len(args):
    if args[i] == "--":
        title = args[i + 1] if i + 1 < len(args) else ""
        break
    if args[i] in ("-i", "--icon") and i + 1 < len(args):
        icon = args[i + 1]
        i += 2
        continue
    if args[i] in ("-a", "-h", "-u", "-t", "-c") and i + 1 < len(args):
        i += 2
        continue
    i += 1
if not title and args and "--" not in args:
    title = args[-1]

log_path = pathlib.Path(os.environ["TEST_ROOT"]) / "notifications.jsonl"
with log_path.open("a", encoding="utf-8") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    fh.write(json.dumps({"icon": icon, "title": title}) + "\\n")
    fh.flush()
"""


def _bus_keeper() -> None:
    """Keep a private dbus-run-session alive until stdin closes or signaled."""
    def _stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(os.environ["DBUS_SESSION_BUS_ADDRESS"], flush=True)
    try:
        sys.stdin.read()
    except (EOFError, OSError, SystemExit):
        pass


def _mock_player(scenario_path: Path) -> None:
    """Serve a scriptable MPRIS player on the private session bus."""
    from gi.repository import Gio, GLib

    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    state = {
        "status": "Playing",
        "trackid": "/org/mpris/track/1",
        "artist": ["Queen"],
        "title": "Bohemian Rhapsody",
        "length": 354_000_000,
        "position": 10_000_000,
    }
    state.update(scenario.get("initial", {}))
    queues = {k: list(v) for k, v in scenario.get("actions", {}).items()}
    generation = 0
    loop = GLib.MainLoop()
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def _metadata_variant():
        meta = {}
        trackid = state.get("trackid", "")
        if trackid:
            vtype = "o" if trackid.startswith("/") else "s"
            meta["mpris:trackid"] = GLib.Variant(vtype, trackid)
        if state.get("artist") is not None:
            meta["xesam:artist"] = GLib.Variant("as", list(state["artist"]))
        if state.get("title") is not None:
            meta["xesam:title"] = GLib.Variant("s", state["title"])
        if state.get("length") is not None:
            meta["mpris:length"] = GLib.Variant("x", int(state["length"]))
        return GLib.Variant("a{sv}", meta)

    def _apply_step(step: dict) -> None:
        if step.get("exit"):
            os._exit(0)
        for key in ("status", "trackid", "artist", "title", "length", "position"):
            if key in step:
                state[key] = step[key]

    def _get(_conn, _sender, _path, _iface, prop_name):
        if prop_name == "PlaybackStatus":
            return GLib.Variant("s", state["status"])
        if prop_name == "Metadata":
            return _metadata_variant()
        if prop_name == "Position":
            return GLib.Variant("x", int(state["position"]))
        return GLib.Variant("b", True)

    def _command(_conn, _sender, _path, _iface, method_name, _params, invocation):
        nonlocal generation
        generation += 1
        current_gen = generation
        steps = queues.get(method_name, [])
        if steps:
            step_list = steps.pop(0) if len(steps) > 1 else list(steps[0])
        else:
            step_list = []

        for step in step_list:
            delay_ms = int(step.get("delay_ms", 0))
            if delay_ms <= 0:
                _apply_step(step)
            else:
                def _on_timeout(expected_gen=current_gen, payload=step):
                    if expected_gen == generation:
                        _apply_step(payload)
                    return False

                GLib.timeout_add(delay_ms, _on_timeout)

        invocation.return_value(None)

    node = Gio.DBusNodeInfo.new_for_xml(MPRIS_XML)
    connection.register_object(
        "/org/mpris/MediaPlayer2", node.interfaces[0], _command, _get, None
    )
    reply = connection.call_sync(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "RequestName",
        GLib.Variant("(su)", (MOCK_BUS_NAME, 0)),
        None,
        Gio.DBusCallFlags.NONE,
        2000,
        None,
    )
    assert reply.unpack()[0] == 1, f"RequestName failed: {reply}"
    print(connection.get_unique_name(), flush=True)
    loop.run()


class TestMediaTransientPause(unittest.TestCase):
    keeper: subprocess.Popen
    private_bus: str

    @classmethod
    def _stop_keeper(cls) -> None:
        keeper = getattr(cls, "keeper", None)
        if keeper is None:
            return
        if keeper.stdin:
            try:
                keeper.stdin.close()
            except OSError:
                pass
        if keeper.poll() is None:
            try:
                keeper.wait(timeout=3)
            except subprocess.TimeoutExpired:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(keeper.pid, sig)
                    except ProcessLookupError:
                        break
                    try:
                        keeper.wait(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
        for pipe in (keeper.stdout, keeper.stderr):
            if pipe:
                pipe.close()

    @classmethod
    def setUpClass(cls) -> None:
        desktop_bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        cls.keeper = subprocess.Popen(
            ["dbus-run-session", "--", sys.executable, __file__, "--bus-keeper"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        with selectors.DefaultSelector() as sel:
            sel.register(cls.keeper.stdout, selectors.EVENT_READ)
            if not sel.select(5):
                cls._stop_keeper()
                raise RuntimeError("Private D-Bus session failed to start")
        cls.private_bus = cls.keeper.stdout.readline().strip()
        if not cls.private_bus or cls.private_bus == desktop_bus:
            cls._stop_keeper()
            raise RuntimeError(f"Invalid private bus address: {cls.private_bus!r}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._stop_keeper()

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="osd-transient-")
        self.root = Path(self._tmpdir.name)
        self._procs: list[subprocess.Popen] = []

        bin_dir = self.root / "bin"
        bin_dir.mkdir()

        notify_py = self.root / "notify_shim.py"
        notify_py.write_text(NOTIFY_SHIM, encoding="utf-8")

        py_exec = shlex.quote(sys.executable)
        shims = {
            "python3": (
                "if [[ ( ${1:-} == */media_ipc.py || ${1:-} == media_ipc.py )"
                " && ${2:-} == list && $# -eq 2 ]]; then\n"
                "    printf '[]\\n'\n"
                "    exit 0\n"
                "fi\n"
                f'exec {py_exec} "$@"'
            ),
            "hyprctl": "printf '[]\\n'",
            "notify-send": f'exec {py_exec} {shlex.quote(str(notify_py))} "$@"',
        }
        for name, body in shims.items():
            path = bin_dir / name
            path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
            path.chmod(0o755)

        self.env = os.environ | {
            "DBUS_SESSION_BUS_ADDRESS": self.private_bus,
            "XDG_RUNTIME_DIR": str(self.root),
            "TEST_ROOT": str(self.root),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        }

    def tearDown(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
        self._tmpdir.cleanup()

    def start_mock(self, scenario: dict) -> tuple[subprocess.Popen, str]:
        scenario_path = self.root / f"scenario_{len(self._procs)}.json"
        scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, __file__, "--mock-player", str(scenario_path)],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._procs.append(proc)
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            ready = bool(sel.select(5))
        owner = proc.stdout.readline().strip() if ready else ""
        if not ready or not owner.startswith(":"):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            stderr = proc.stderr.read() if proc.stderr else ""
            self.fail(
                f"Mock MPRIS player failed to start (ready={ready}, owner={owner!r}): {stderr}"
            )
        return proc, owner

    def wait_ui_idle(self) -> None:
        lock_path = self.root / "osd_media_ui.lock"
        if not lock_path.exists():
            return
        deadline = time.monotonic() + 2.0
        with lock_path.open("a+", encoding="utf-8") as fh:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                    return
                except BlockingIOError:
                    time.sleep(0.01)

    def read_notifications(self) -> list[dict]:
        self.wait_ui_idle()
        log_path = self.root / "notifications.jsonl"
        if not log_path.exists():
            return []
        return [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def clear_notifications(self) -> None:
        log_path = self.root / "notifications.jsonl"
        if log_path.exists():
            log_path.unlink()

    def read_context(self) -> dict:
        return json.loads(
            (self.root / "osd_media_context.json").read_text(encoding="utf-8")
        )

    def run_router(self, action: str) -> tuple[subprocess.CompletedProcess, float]:
        start = time.monotonic()
        res = subprocess.run(
            [str(ROUTER), action],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res, time.monotonic() - start

    def run_selector_action(self, owner: str, action: str) -> tuple[subprocess.CompletedProcess, float]:
        script = r'''
source "$1"
HAS_MPRIS=1
_update_players
for player in "${players[@]}"; do
    [[ ${player_owners[$player]} == "$2" ]] || continue
    ids=(0)
    apps=(spotifast_mock)
    media=("")
    pids=("")
    corked=(no)
    muted=(no)
    backends=("mpris:$player")
    _perform_action "$3" 0 || exit $?
    unset 'metadata_cache[mpris:'"$player"']'
    _read_metadata 0
    printf '%s\n' "$status"
    exit 0
done
exit 2
'''
        start = time.monotonic()
        res = subprocess.run(
            ["bash", "-c", script, "selector", str(SELECTOR), owner, action],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res, time.monotonic() - start

    # Scenario 1: Playing -> Paused (new/old track, 300 ms) -> Playing (--next & --prev)
    def test_01_transient_pause_next_and_prev(self) -> None:
        _, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Bohemian Rhapsody",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Don't Stop Me Now",
                            },
                            {"delay_ms": 300, "status": "Playing"},
                        ]
                    ],
                    "Previous": [
                        [
                            {"delay_ms": 0, "status": "Paused"},
                            {
                                "delay_ms": 100,
                                "status": "Paused",
                                "trackid": "/track/3",
                                "artist": ["Queen"],
                                "title": "We Will Rock You",
                            },
                            {"delay_ms": 300, "status": "Playing"},
                        ]
                    ],
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 0.95)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Playing: Queen - Don't Stop Me Now")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})

        self.clear_notifications()
        res, elapsed = self.run_router("--prev")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 0.95)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Playing: Queen - We Will Rock You")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})

    # Scenario 2: Playing -> Paused (new track, >1s) hits deadline with actual Paused state
    def test_02_persistent_pause_exceeds_deadline(self) -> None:
        _, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Bohemian Rhapsody",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Slow Load",
                            },
                            {"delay_ms": 1500, "status": "Playing"},
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.95)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Paused: Queen - Slow Load")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-pause")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})

    # Scenario 3: Playing -> Paused -> Stopped and direct Playing -> Stopped exit promptly
    def test_03_playing_to_stopped_exits_immediately(self) -> None:
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "End Track",
                            },
                            {"delay_ms": 150, "status": "Stopped"},
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.10)
        self.assertLess(elapsed, 0.80)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Stopped: Queen - End Track")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-stop")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})

        proc.terminate()
        proc.wait(timeout=3)
        self.clear_notifications()

        _, owner2 = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Stopped",
                                "trackid": "",
                                "artist": [],
                                "title": "",
                            }
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Stopped")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-stop")
        self.assertEqual(self.read_context(), {"selected": owner2, "playing": []})

    # Scenario 4: Paused -> Paused and Paused -> Playing exit immediately with no 1s penalty
    def test_04_paused_transitions_exit_immediately(self) -> None:
        _, owner = self.start_mock(
            {
                "initial": {
                    "status": "Paused",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Paused Track",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Next While Paused",
                            }
                        ],
                        [
                            {
                                "delay_ms": 0,
                                "status": "Playing",
                                "trackid": "/track/3",
                                "artist": ["Queen"],
                                "title": "Auto Play Track",
                            }
                        ],
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Paused: Queen - Next While Paused")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-pause")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})

        self.clear_notifications()
        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Playing: Queen - Auto Play Track")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})

    # Scenario 5: Stopped -> Paused and Stopped -> Playing exit immediately
    def test_05_stopped_transitions_exit_immediately(self) -> None:
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Stopped",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Stopped Track",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Paused From Stopped",
                            }
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Paused: Queen - Paused From Stopped")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-pause")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})

        proc.terminate()
        proc.wait(timeout=3)
        self.clear_notifications()

        _, owner2 = self.start_mock(
            {
                "initial": {
                    "status": "Stopped",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Stopped Track",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Playing",
                                "trackid": "/track/3",
                                "artist": ["Queen"],
                                "title": "Playing From Stopped",
                            }
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Playing: Queen - Playing From Stopped")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner2, "playing": [owner2]})

    # Scenario 6: Rapid double-tap --next serializes cleanly without ever flashing Paused
    def test_06_rapid_double_tap_next_serialization(self) -> None:
        _, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Track Two",
                            },
                            {"delay_ms": 300, "status": "Playing"},
                        ],
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/3",
                                "artist": ["Queen"],
                                "title": "Track Three",
                            },
                            {"delay_ms": 300, "status": "Playing"},
                        ],
                    ]
                },
            }
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(self.run_router, "--next")
            time.sleep(0.05)
            f2 = pool.submit(self.run_router, "--next")
            (r1, _), (r2, _) = f1.result(), f2.result()

        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        notes = self.read_notifications()
        self.assertGreaterEqual(len(notes), 1)
        for note in notes:
            self.assertFalse(note["title"].startswith("Paused:"), f"Unexpected Paused OSD: {notes}")
        self.assertEqual(notes[-1]["title"], "Playing: Queen - Track Three")
        self.assertEqual(Path(notes[-1]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})

    # Scenario 7: Same-track restart (Playing -> Playing) & slow old-track pause (>1s)
    def test_07_same_track_restart_and_slow_old_track_pause(self) -> None:
        _, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Repeat Song",
                },
                "actions": {
                    "Previous": [[]],
                    "Next": [[{"delay_ms": 0, "status": "Paused"}]],
                },
            }
        )

        res, elapsed = self.run_router("--prev")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.95)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Playing: Queen - Repeat Song")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-start")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})

        self.clear_notifications()
        res, elapsed = self.run_router("--next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.95)
        notes = self.read_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "Paused: Queen - Repeat Song")
        self.assertEqual(Path(notes[0]["icon"]).stem, "media-playback-pause")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})

    # Scenario 8: Player crashes mid-wait during transient Paused
    def test_08_player_exits_mid_wait(self) -> None:
        sentinel_player = ":1.999999"
        sentinel_ctx = {"selected": sentinel_player, "playing": [sentinel_player]}
        (self.root / "osd_media_player.txt").write_text(
            sentinel_player + "\n", encoding="utf-8"
        )
        (self.root / "osd_media_context.json").write_text(
            json.dumps(sentinel_ctx), encoding="utf-8"
        )

        self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Crash Track",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Never Finishes",
                            },
                            {"delay_ms": 100, "exit": True},
                        ]
                    ]
                },
            }
        )

        res, elapsed = self.run_router("--next")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Player Unavailable", res.stderr)
        self.assertLess(elapsed, 0.80)
        self.assertEqual(self.read_notifications(), [])
        self.assertEqual(
            (self.root / "osd_media_player.txt").read_text(encoding="utf-8").strip(),
            sentinel_player,
        )
        self.assertEqual(self.read_context(), sentinel_ctx)

    # Scenario 9: mpris_playback_selection.sh _perform_action parity
    def test_09_selector_perform_action_parity(self) -> None:
        # 9a: Playing -> Paused (300 ms, new track) -> Playing
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Don't Stop Me Now",
                            },
                            {"delay_ms": 300, "status": "Playing"},
                        ]
                    ]
                },
            }
        )
        res, elapsed = self.run_selector_action(owner, "next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 0.95)
        self.assertEqual(res.stdout.strip(), "Playing")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": [owner]})
        proc.terminate()
        proc.wait(timeout=3)

        # 9b: Paused -> Paused (immediate)
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Paused",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Paused One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Paused Two",
                            }
                        ]
                    ]
                },
            }
        )
        res, elapsed = self.run_selector_action(owner, "next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 0.60)
        self.assertEqual(res.stdout.strip(), "Paused")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})
        proc.terminate()
        proc.wait(timeout=3)

        # 9c: Playing -> Paused (>1.2 s) preserves Paused in osd_media_context.json
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "Slow Load",
                            },
                            {"delay_ms": 1500, "status": "Playing"},
                        ]
                    ]
                },
            }
        )
        res, elapsed = self.run_selector_action(owner, "next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.95)
        self.assertEqual(res.stdout.strip(), "Paused")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})
        proc.terminate()
        proc.wait(timeout=3)

        # 9d: Playing -> Paused -> Stopped (150 ms) exits promptly
        proc, owner = self.start_mock(
            {
                "initial": {
                    "status": "Playing",
                    "trackid": "/track/1",
                    "artist": ["Queen"],
                    "title": "Track One",
                },
                "actions": {
                    "Next": [
                        [
                            {
                                "delay_ms": 0,
                                "status": "Paused",
                                "trackid": "/track/2",
                                "artist": ["Queen"],
                                "title": "End Track",
                            },
                            {"delay_ms": 150, "status": "Stopped"},
                        ]
                    ]
                },
            }
        )
        res, elapsed = self.run_selector_action(owner, "next")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreaterEqual(elapsed, 0.10)
        self.assertLess(elapsed, 0.80)
        self.assertEqual(res.stdout.strip(), "Stopped")
        self.assertEqual(self.read_context(), {"selected": owner, "playing": []})
        proc.terminate()
        proc.wait(timeout=3)


if __name__ == "__main__":
    if sys.argv[1:] == ["--bus-keeper"]:
        _bus_keeper()
    elif len(sys.argv) == 3 and sys.argv[1] == "--mock-player":
        _mock_player(Path(sys.argv[2]))
    else:
        unittest.main()
