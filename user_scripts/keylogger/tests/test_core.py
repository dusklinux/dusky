import asyncio
import errno
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from dusky_keylogger import daemon as dm
from dusky_keylogger import keycodes as kc
from dusky_keylogger import listener as lm
from dusky_keylogger.listener import KeyEventClassifier, KeyPress
from dusky_keylogger.storage import EventWriter, KeyStore, row_from_press


def press(code=kc.KEY_A, ts_us=None):
    return KeyPress(code, kc.key_name(code), kc.char_for(code, False, False),
                    kc.classify_key(code), "Synthetic", ts_us or time.time_ns() // 1000)


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    pytest.fail("condition did not become true before deadline")


def test_classifier_modifiers_and_repeat():
    c = KeyEventClassifier()
    def feed(code, value=1, device="one"):
        return c.handle(device, device, code, value, 1234567)
    assert feed(kc.KEY_A).char == "a"
    assert feed(kc.KEY_A, 2) is None
    assert feed(kc.KEY_A, 0) is None
    assert feed(kc.KEY_LEFTSHIFT).kind == kc.KIND_MODIFIER
    assert feed(kc.KEY_A).char == "A"
    feed(kc.KEY_RIGHTSHIFT)
    feed(kc.KEY_LEFTSHIFT, 0)
    assert feed(kc.KEY_A).char == "A"
    feed(kc.KEY_RIGHTSHIFT, 0)
    feed(kc.KEY_CAPSLOCK)
    assert feed(kc.KEY_A).char == "A"
    feed(kc.KEY_LEFTSHIFT)
    assert feed(kc.KEY_A).char == "a"
    feed(kc.KEY_LEFTCTRL)
    assert feed(kc.KEY_C) is None
    assert feed(kc.KEY_DELETE) is None
    assert feed(kc.KEY_BACKSPACE).kind == kc.KIND_BACKSPACE
    assert feed(kc.KEY_A, device="two").char == "a"
    assert feed(0x110) is None
    feed(kc.KEY_LEFTCTRL, 0)
    c.sync_from_kernel("one", [], False, False)
    assert feed(kc.KEY_KP1).kind == kc.KIND_NAVIGATION
    assert feed(kc.KEY_KPPLUS).char == "+"
    c.handle_led("one", kc.LED_NUML, 1)
    assert feed(kc.KEY_KP1).char == "1"


@pytest.mark.parametrize("code", range(1, 249))
def test_known_codes_agree_with_evdev(code):
    from evdev import ecodes
    name = kc.KEY_NAMES.get(code)
    if name:
        assert getattr(ecodes, name) == code
    for shift in (False, True):
        for caps in (False, True):
            value = kc.char_for(code, shift, caps)
            assert value is None or isinstance(value, str)


@pytest.mark.parametrize("code", range(0x160, 0x2BE))
def test_extended_key_names_match_evdev(code):
    from evdev import ecodes

    name = kc.KEY_NAMES.get(code)
    if code in ecodes.KEY and not kc.is_button(code):
        assert name is not None, hex(code)
    if name is not None:
        assert getattr(ecodes, name) == code


@pytest.mark.parametrize(
    "code,expected",
    [
        (0x109, True), (0x10A, False), (0x10F, False),
        (0x110, True), (0x117, True), (0x118, False),
        (0x12B, True), (0x12C, False), (0x12F, True),
        (0x130, True), (0x13E, True), (0x13F, False),
        (0x140, True), (0x151, True), (0x152, False),
        (0x220, True), (0x224, True), (0x227, True), (0x228, False),
        (0x2C0, True), (0x2E7, True), (0x2E8, False),
    ],
)
def test_is_button_exact_ranges(code, expected):
    assert kc.is_button(code) is expected


@pytest.mark.parametrize("value", [None, [], {}, 123, "", "   "])
def test_malformed_config_paths_use_defaults(tmp_path, value):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"data_dir": value, "transcript_dir": value}), encoding="utf-8")
    config = dm.load_config(path)
    assert dm.get_data_dir(config) == tmp_path / ".config/dusky/settings/keylogger/data"
    assert dm.get_transcript_dir(config) == Path("/tmp")


@pytest.mark.parametrize("interval", [None, "bad", "inf", "nan", -10, 100])
def test_flush_interval_validation(tmp_path, interval):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"flush_interval": interval, "persistent_enabled": "false"}), encoding="utf-8")
    cfg = dm.load_config(path)
    assert 0.05 <= cfg["flush_interval"] <= 5
    assert cfg["persistent_enabled"] is True


def test_config_migration_and_precedence(tmp_path, monkeypatch):
    old = tmp_path / ".config/dusky-keylogger/config.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"data_dir":"relative-data","flush_interval":1}', encoding="utf-8")
    assert dm.load_config()["data_dir"] == str(tmp_path / "relative-data")
    new = tmp_path / ".config/dusky/settings/keylogger/config.json"
    assert new.exists() and old.exists()
    monkeypatch.setenv("DUSKY_KEYLOGGER_DATA_DIR", "$HOME/env-data")
    assert dm.default_data_dir() == tmp_path / "env-data"
    assert new.stat().st_mode & 0o777 == 0o600


def test_store_roundtrip_and_boundaries(store):
    now = datetime.now().replace(second=0, microsecond=0)
    lo = now - timedelta(minutes=1)
    rows = [row_from_press(press(ts_us=int(t.timestamp()*1_000_000)+123))
            for t in (lo, now, now+timedelta(minutes=1))]
    assert store.insert_many(rows) == 3
    assert store.total() == 3
    assert store.count_between(lo, now) == 1
    assert store.count_ranges([(lo, now), (now, now+timedelta(minutes=1))]) == [1, 1]
    assert list(store.iter_between(lo, now)) == rows[:1]
    assert store.active_minutes(lo, now+timedelta(minutes=2)) == 3
    assert store.recent(3) == rows[::-1]
    assert store.path.stat().st_mode & 0o777 == 0o600
    with store._connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM events")


def test_init_refuses_foreign_sqlite_databases(tmp_path):
    foreign = tmp_path / "notes.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match="foreign SQLite database"):
        KeyStore(foreign).init_db()
    conn = sqlite3.connect(foreign)
    try:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("items",)]
    finally:
        conn.close()

    mismatch = tmp_path / "mismatch.db"
    conn = sqlite3.connect(mismatch)
    conn.execute("PRAGMA application_id = 12345")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match="application_id"):
        KeyStore(mismatch).init_db()


def test_init_refuses_wrong_shaped_legacy_events(tmp_path):
    legacy_name = tmp_path / "other-events.db"
    conn = sqlite3.connect(legacy_name)
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, payload TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match="missing"):
        KeyStore(legacy_name).init_db()


def test_v1_migration_preserves_id_and_text(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE events (id INTEGER PRIMARY KEY, ts_ms INTEGER, date TEXT,
          hour INTEGER, minute INTEGER, weekday INTEGER, key_name TEXT,
          keycode INTEGER, char TEXT, kind TEXT, device TEXT);
        INSERT INTO events VALUES (42, 1234567, '1970-01-01', 0, 20, 4,
          'KEY_A', 30, 'a', 'printable', 'Synthetic');
        PRAGMA user_version=1;
    """)
    conn.close()
    store = KeyStore(path)
    store.init_db()
    assert store.max_id() == 42
    row = store.recent(1)[0]
    assert row.ts_us == 1234567000 and row.char == "a"
    assert row.minute_of_day == 20
    assert store.insert_many([row]) == 1
    assert store.max_id() == 43


def test_newer_schema_is_not_overwritten(tmp_path):
    store = KeyStore(tmp_path / "future.db")
    conn = sqlite3.connect(store.path)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match="unsupported schema"):
        store.init_db()
    conn = sqlite3.connect(store.path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
    conn.close()


def test_collector_exclusion(store):
    with (
        store.collector_lock(),
        pytest.raises(RuntimeError, match="already owns"),
        store.collector_lock(),
    ):
        pass
    with store.collector_lock():
        pass


def test_writer_retries_idle_without_duplicate_rows(store, monkeypatch):
    original = store.open_writer
    def open_writer():
        conn = original()
        conn.execute("PRAGMA busy_timeout=20")
        return conn
    monkeypatch.setattr(store, "open_writer", open_writer)
    blocker = original()
    blocker.execute("BEGIN IMMEDIATE")
    writer = EventWriter(store, queue_size=2)
    writer.start()
    rows = [row_from_press(press()) for _ in range(7)]
    try:
        assert writer.submit(rows)
        wait_for(lambda: writer.last_error is not None)
        blocker.rollback()
        wait_for(lambda: writer.written == 7)
    finally:
        blocker.close()
        assert writer.close()
    assert writer.last_error is None
    assert writer.take_pending() == []
    assert store.total() == 7


def test_timed_out_writer_retains_collector_lock(store):
    blocker = store.open_writer()
    blocker.execute("BEGIN IMMEDIATE")
    writer = EventWriter(store)
    try:
        with store.collector_lock() as fd:
            writer.start(ownership_fd=fd)
            assert writer.submit([row_from_press(press())])
            wait_for(lambda: writer._queue.empty())
            assert not writer.close(timeout=0)
        with pytest.raises(RuntimeError, match="already owns"), store.collector_lock():
            pass
        with pytest.raises(RuntimeError, match="still owns"):
            writer.take_pending()
    finally:
        blocker.rollback()
        blocker.close()
        assert writer.close()
    assert store.total() == 1
    with store.collector_lock():
        pass


def test_daemon_backpressure_retries_on_timer(tmp_path):
    d = dm.Daemon(tmp_path, config=dict(dm.DEFAULT_CONFIG))
    class RejectingWriter:
        calls = 0
        def submit(self, rows):
            self.calls += 1
            return False
    d._writer = RejectingWriter()
    for _ in range(1024):
        d._handle_press(press())
    assert d._writer.calls == 1
    assert len(d._buffer) == 1024
    d._kick_flush()
    assert d._writer.calls == 2


def test_backpressure_hard_bound_order_and_recovery(tmp_path, caplog):
    d = dm.Daemon(tmp_path, config=dict(dm.DEFAULT_CONFIG, flush_interval=5))
    class RecoveringWriter:
        accept = False
        calls = 0
        accepted: ClassVar[list] = []
        def submit(self, rows):
            self.calls += 1
            if self.accept:
                self.accepted = rows
            return self.accept
    d._writer = RecoveringWriter()
    start = time.time_ns() // 1000
    for index in range(120_000):
        d._handle_press(press(ts_us=start + index))
    assert len(d._buffer) == dm.MAX_PENDING_ROWS
    assert d._discarded == 100_000
    assert d._writer.calls == 1
    assert d._buffer[0].ts_us == start + 100_000
    assert d._buffer[-1].ts_us == start + 119_999
    d._writer.accept = True
    d._kick_flush()
    assert not d._buffer and d._discarded == 0
    assert len(d._writer.accepted) == dm.MAX_PENDING_ROWS
    assert "discarded 100000 oldest events" in caplog.text
    assert [r.ts_us for r in d._writer.accepted] == list(range(start + 100_000, start + 120_000))


def test_continuously_readable_device_yields_to_other_tasks():
    listener = lm.KeyListener()
    event = SimpleNamespace(type=kc.EV_KEY, code=kc.KEY_A, value=1, sec=1, usec=0)
    class Device:
        reads = 0
        def read(self):
            self.reads += 1
            assert self.reads <= lm.MAX_READ_BATCHES
            return iter([event])
    device = Device()
    listener._devices["test"] = lm._LiveDevice(device, "Synthetic", "test")
    listener.on_key = lambda _: None
    listener._on_readable("test")
    assert device.reads == lm.MAX_READ_BATCHES


@pytest.mark.parametrize("fail_task", [False, True])
def test_daemon_task_supervision_and_shutdown(tmp_path, monkeypatch, fail_task):
    class SyntheticListener:
        stopped = False
        async def start(self):
            self.on_key(press())
        async def stop(self):
            self.stopped = True
    monkeypatch.setattr(dm, "KeyListener", SyntheticListener)
    monkeypatch.setattr(dm, "_setup_logging", lambda *_: None)
    d = dm.Daemon(tmp_path, config=dict(dm.DEFAULT_CONFIG))
    async def failed_flush():
        raise RuntimeError("synthetic background failure")
    async def run():
        if fail_task:
            d._flush_loop = failed_flush
            with pytest.raises(ExceptionGroup, match="TaskGroup"):
                await asyncio.wait_for(d.run(), 2)
        else:
            asyncio.get_running_loop().call_later(0.05, d.stop_sync)
            await asyncio.wait_for(d.run(), 2)
    asyncio.run(run())
    assert d._listener.stopped
    assert not d._writer.is_alive
    assert d._store.total() == 1
    with d._store.collector_lock():
        pass


def test_listener_drains_batches_and_resyncs(monkeypatch):
    listener = lm.KeyListener()
    def event(type_, code, value):
        return SimpleNamespace(type=type_, code=code, value=value, sec=1, usec=23)
    batches = iter([
        [event(kc.EV_KEY, kc.KEY_A, 1)],
        [event(kc.EV_SYN, kc.SYN_DROPPED, 0), event(kc.EV_KEY, kc.KEY_B, 1)],
        [event(kc.EV_SYN, kc.SYN_REPORT, 0), event(kc.EV_KEY, kc.KEY_C, 1)],
    ])
    class Device:
        def read(self):
            try:
                return iter(next(batches))
            except StopIteration:
                raise BlockingIOError(errno.EAGAIN, "empty")
    live = lm._LiveDevice(Device(), "Synthetic", "test")
    listener._devices["test"] = live
    hydration = []
    monkeypatch.setattr(listener, "_hydrate", lambda x: hydration.append(x))
    presses = []
    listener.on_key = presses.append
    listener._on_readable("test")
    assert [p.keycode for p in presses] == [kc.KEY_A, kc.KEY_C]
    assert presses[0].ts_us == 1000023
    assert hydration == [live] and listener.dropped_overruns == 1


def test_inotify_real_create_and_delete(tmp_path):
    fd = lm._open_inotify(str(tmp_path))
    try:
        path = tmp_path / "event-test"
        path.touch()
        path.unlink()
        parsed = lm._parse_inotify(os.read(fd, 65536))
        assert any(mask & lm._IN_CREATE and name == path.name for mask, name in parsed)
        assert any(mask & lm._IN_DELETE and name == path.name for mask, name in parsed)
    finally:
        os.close(fd)


def test_watch_retry_after_missing_directory(tmp_path, monkeypatch):
    directory = tmp_path / "input"
    real_open = lm._open_inotify
    monkeypatch.setattr(lm, "_open_inotify", lambda _: real_open(str(directory)))
    monkeypatch.setattr(lm, "_list_device_paths", list)
    listener = lm.KeyListener()
    async def run():
        await listener.start()
        assert listener._inotify_fd is None
        directory.mkdir()
        listener._rescan()
        assert listener._inotify_fd is not None
        directory.rmdir()
        await asyncio.sleep(0.02)
        assert listener._inotify_fd is None
        directory.mkdir()
        listener._rescan()
        assert listener._inotify_fd is not None
        await listener.stop()
    asyncio.run(run())


def test_repeated_dst_minutes_count_separately(store, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        # The 01:30 minute occurs twice at the November DST transition.
        first = datetime(2026, 11, 1, 1, 30, fold=0)
        second = datetime(2026, 11, 1, 1, 30, fold=1)
        rows = [row_from_press(press(ts_us=int(t.timestamp()*1_000_000)))
                for t in (first, second)]
        assert rows[0].minute_of_day == rows[1].minute_of_day
        store.insert_many(rows)
        assert store.active_minutes(datetime(2026, 11, 1), datetime(2026, 11, 2)) == 2
    finally:
        monkeypatch.undo()
        time.tzset()


def test_read_snapshot_isolates_concurrent_writer(store):
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    ts_us = int(now.timestamp() * 1_000_000) + 5000
    store.insert_many([row_from_press(press(kc.KEY_A, ts_us=ts_us))])
    with store.read_snapshot() as snap_conn:
        before_kinds = store.kind_totals(now, now + timedelta(hours=1), conn=snap_conn)
        before_tx = list(store.iter_transcript(now, now + timedelta(hours=1), conn=snap_conn))
        # Concurrent commit from another connection must not leak into snap_conn.
        store.insert_many([row_from_press(press(kc.KEY_GRAVE, ts_us=ts_us + 1000))])
        after_kinds = store.kind_totals(now, now + timedelta(hours=1), conn=snap_conn)
        after_tx = list(store.iter_transcript(now, now + timedelta(hours=1), conn=snap_conn))
        assert before_kinds == after_kinds == {kc.KIND_PRINTABLE: 1}
        assert len(before_tx) == len(after_tx) == 1
    assert store.total() == 2


def test_hourly_totals_covering_index_matches_hours(store):
    day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [
        row_from_press(press(kc.KEY_A, ts_us=int((day + timedelta(hours=h, minutes=15)).timestamp() * 1_000_000)))
        for h in (0, 5, 5, 13, 23)
    ]
    store.insert_many(rows)
    totals = dict(store.hourly_totals(day.strftime("%Y-%m-%d")))
    assert totals[0] == 1
    assert totals[5] == 2
    assert totals[13] == 1
    assert totals[23] == 1
    assert sum(totals.values()) == 5


@pytest.mark.parametrize("wd_pid,expect_watchdog", [("", True), (str(os.getpid()), True), ("999999999", False), ("bad", False)])
def test_watchdog_pid_handling(tmp_path, monkeypatch, wd_pid, expect_watchdog):
    class SyntheticListener:
        async def start(self): pass
        async def stop(self): pass
    monkeypatch.setattr(dm, "KeyListener", SyntheticListener)
    monkeypatch.setattr(dm, "_setup_logging", lambda *_: None)
    monkeypatch.setenv("WATCHDOG_USEC", "1000000")
    monkeypatch.setenv("WATCHDOG_PID", wd_pid)
    pings = []
    monkeypatch.setattr(dm, "sd_notify", pings.append)
    d = dm.Daemon(tmp_path, config=dict(dm.DEFAULT_CONFIG))
    async def run():
        asyncio.get_running_loop().call_later(0.05, d.stop_sync)
        await asyncio.wait_for(d.run(), 2)
    asyncio.run(run())
    assert ("WATCHDOG=1" in pings) is expect_watchdog
