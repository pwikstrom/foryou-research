"""The backlog annotator gives back the models' memory while it has nothing to do.

On the Mac Studio the two Qwen copies hold about 83 GB and the extraction
tools about 4 GB, loaded on the first chunk and, until 2026-12-10, held until
the service stopped, so an empty backlog left the Mac with about 15 GB for
everything else. These tests check that after ``unload_after`` seconds without
a chunk the copies and the tools are stopped once, that a chunk (or the drift
check) starts the idle time again, that a long outage counts as idle, and that
the copy pool and the tool process really stop and start again by themselves.
"""

import os
import subprocess
import sys
import threading

import pytest

import fyp.core.data_io as data_io
from fyp.annotation.backends import qwen_copies
from fyp.annotation.extraction import runner
from fyp.core import network_wait
from fyp.scrape import connectivity
from web_interface.services import annotation_backlog as backlog
from web_interface.workers import backlog_annotator as worker


@pytest.fixture
def local_backlog(tmp_path, monkeypatch):
    def _resolve(storage_location="cache", filename=""):
        return (os.path.join(tmp_path, filename), None, "local", None)

    monkeypatch.setattr(data_io, "resolve_paths", _resolve)
    monkeypatch.setattr(
        backlog, "eligible_ids", lambda ids=None, retry_ids=(), **_: list(ids or [])
    )
    return tmp_path


def _ids(n, start=0):
    return [f"70000000000000{i:05d}" for i in range(start, start + n)]


class Clock:
    """Seconds that pass only when the run sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = 0
        self.at_sleep = {}  # sleep number -> action

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds
        action = self.at_sleep.get(self.sleeps)
        if action:
            action()


def _run(clock, stop_after, **kwargs):
    lines, unloads = [], []

    def unload():
        unloads.append(clock.now)
        return ["2 model copies", "the extraction tools"]

    kwargs.setdefault("unload", unload)
    out = worker.run(
        chunk=5,
        sleep=clock.sleep,
        clock=clock,
        wait_when_empty=True,
        stop_requested=lambda: clock.sleeps >= stop_after,
        log=lines.append,
        **kwargs,
    )
    return out, lines, unloads


# ---------------------------------------------------------------- the run loop


def test_the_models_are_unloaded_once_after_the_idle_time(local_backlog):
    backlog.set_backlog([])
    clock = Clock()
    out, lines, unloads = _run(clock, stop_after=20, unload_after=900)
    # Looks every 120 s: 960 s is the first look past 900 s; then never again.
    assert unloads == [960.0]
    assert out["reason"] == "stopped by request"
    said = [line for line in lines if "give back their memory" in line]
    assert said == [
        "Nothing to annotate for 15 min: stopped 2 model copies and the extraction tools "
        "to give back their memory; the next chunk starts them again."
    ]


def test_a_chunk_starts_the_idle_time_again(local_backlog):
    backlog.set_backlog([])
    clock = Clock()
    chunks = []

    def annotate(ids):
        chunks.append(clock.now)
        return list(ids), []

    # New videos arrive after the first unload (at the 10th look, 1200 s).
    clock.at_sleep[10] = lambda: backlog.add(_ids(3))
    out, _lines, unloads = _run(clock, stop_after=30, unload_after=900, annotate=annotate)
    assert out["ok"] == 3 and chunks == [1200.0]
    # Unloaded at 960 s, loaded again by the chunk at 1200 s, unloaded again
    # 900 s after it (at the first look past 2100 s).
    assert unloads == [960.0, 2160.0]


def test_the_drift_check_counts_as_use(local_backlog, tmp_path, monkeypatch):
    from web_interface.services import backlog_drift

    backlog.set_backlog([])
    clock = Clock()
    due = {"now": False}
    monkeypatch.setattr(backlog_drift, "due", lambda d: due["now"])
    monkeypatch.setattr(backlog_drift, "summaries", lambda d: [])
    monkeypatch.setattr(backlog_drift, "describe", lambda s: "fine")

    def drift_check():
        due["now"] = False
        return {"drifted": False, "failed": False}

    clock.at_sleep[3] = lambda: due.update(now=True)  # due at 360 s
    _out, _lines, unloads = _run(
        clock,
        stop_after=20,
        unload_after=900,
        drift_dir=str(tmp_path),
        drift_check=drift_check,
    )
    # Idle from the drift check at 360 s: unloaded at the first look past 1260 s.
    assert unloads == [1320.0]


@pytest.mark.parametrize("unload_after", [None, 0])
def test_unloading_can_be_turned_off(local_backlog, unload_after):
    backlog.set_backlog([])
    clock = Clock()
    _out, _lines, unloads = _run(clock, stop_after=20, unload_after=unload_after)
    assert unloads == []


def test_an_unload_that_fails_is_said_and_not_repeated(local_backlog):
    backlog.set_backlog([])
    clock = Clock()
    calls = []

    def unload():
        calls.append(clock.now)
        raise RuntimeError("no such process")

    out, lines, _ = _run(clock, stop_after=20, unload_after=900, unload=unload)
    assert calls == [960.0] and out["reason"] == "stopped by request"
    assert any("Could not unload the models" in line for line in lines)


def test_nothing_is_said_when_nothing_was_loaded(local_backlog):
    backlog.set_backlog([])
    clock = Clock()
    out, lines, _ = _run(clock, stop_after=12, unload_after=900, unload=list)
    assert not any("memory" in line for line in lines)


def test_a_long_outage_counts_as_idle(local_backlog, monkeypatch):
    up = {"now": False}
    monkeypatch.setattr(connectivity, "probe_online", lambda *a, **k: up["now"])
    monkeypatch.setattr(network_wait, "POLL_SECONDS", 0.02)
    backlog.set_backlog(_ids(2))
    claims, unloads, lines = [], [], []

    def claim(n, **kw):
        claims.append(1)
        if len(claims) == 1:
            raise backlog.BacklogUnreadable("could not read annotate_backlog.json")
        return real_claim(n, **kw)

    def unload():
        unloads.append(1)
        # The models were unloaded during the outage; the connection returns.
        threading.Timer(0.1, lambda: up.update(now=True)).start()
        return ["2 model copies"]

    real_claim = backlog.claim
    monkeypatch.setattr(backlog, "claim", claim)
    # Should the unload never come, the connection returns anyway (the test fails, not hangs).
    fallback = threading.Timer(3.0, lambda: up.update(now=True))
    fallback.start()
    out = worker.run(
        chunk=5,
        annotate=lambda ids: (list(ids), []),
        unload_after=0.3,
        unload=unload,
        log=lines.append,
    )
    # Unloaded while offline (the outage outlasted the idle time), then the
    # backlog was annotated once the connection returned.
    assert unloads == [1] and out["ok"] == 2 and out["reason"] == "backlog empty"
    assert any("Connection back" in line for line in lines)
    fallback.cancel()


# ---------------------------------------------------------------- the copies and the tools


class _FakeCopy:
    def __init__(self, index, overrides):
        self.index = index
        self.running = True
        self.stops = 0

    def stop(self):
        self.stops += 1
        was, self.running = self.running, False
        return was

    def run(self, request):
        self.running = True  # a stopped copy starts again on its next item
        return {"item": request["item"], "copy": self.index}


def test_the_pool_stops_its_free_copies_and_they_start_again(monkeypatch):
    monkeypatch.setattr(qwen_copies, "_Copy", _FakeCopy)
    pool = qwen_copies.CopyPool(2, {})
    assert pool.unload(timeout=0.1) == 2
    assert all(not c.running for c in pool._all)
    # Nothing was running: nothing to stop.
    assert pool.unload(timeout=0.1) == 0
    # The next items start the copies again.
    assert pool.run({"item": "a"})["item"] == "a"
    assert sum(c.running for c in pool._all) == 1


def test_a_busy_copy_is_left_running(monkeypatch):
    monkeypatch.setattr(qwen_copies, "_Copy", _FakeCopy)
    pool = qwen_copies.CopyPool(2, {})
    busy = pool._idle.get()  # a copy in the middle of an item
    assert pool.unload(timeout=0.1) == 1
    assert busy.running and busy.stops == 0
    pool._idle.put(busy)
    # Every copy is back in the pool afterwards.
    assert pool._idle.qsize() == 2


def test_unload_pool_without_a_pool(monkeypatch):
    monkeypatch.setattr(qwen_copies, "_pool", None)
    assert qwen_copies.unload_pool() == 0


def test_the_tool_process_stops_and_starts_again(monkeypatch, tmp_path):
    engine = runner.Engine(log_path=str(tmp_path / "engine.log"))
    # A stand-in tool process that ends when it reads the stop request.
    engine._proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.readline()"],
        stdin=subprocess.PIPE,
        text=True,
    )
    monkeypatch.setattr(runner, "_ENGINE", engine)
    assert engine.running
    assert runner.stop_engine() is True
    assert not engine.running and engine._proc is None
    assert runner.stop_engine() is False
    monkeypatch.setattr(runner, "_ENGINE", None)
    assert runner.stop_engine() is False


def test_unload_models_names_what_it_stopped(monkeypatch):
    monkeypatch.setattr(qwen_copies, "unload_pool", lambda: 2)
    monkeypatch.setattr(runner, "stop_engine", lambda: True)
    assert worker.unload_models() == ["2 model copies", "the extraction tools"]
    monkeypatch.setattr(qwen_copies, "unload_pool", lambda: 1)
    monkeypatch.setattr(runner, "stop_engine", lambda: False)
    assert worker.unload_models() == ["1 model copy"]
