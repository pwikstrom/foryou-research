"""A delivery the single-run guard refuses must leave no trace.

2026-12-12 06:40 UTC: Cloud Tasks lost track of link 29 of a running
embeddings_refresh chain (the attempt ended ``UNKNOWN`` after 98 s while the
link kept running) and delivered it again a minute later. The worker's lease
refused the second delivery, but the task runner then finished it as an
ordinary success: it stamped the status file "Skipped — refresh already
running" and then "completed", wrote a stats row, and advanced the refresh run
to video_map_refresh while the real chain still had 12 batches to go. When the
real chain finished it advanced the same run a second time.

The guard now runs in the task runner BEFORE anything is written
(``WorkerSpec.claim``), and a refused delivery is acknowledged as a no-op.

Usage:
    python -m pytest tests/unit/test_duplicate_delivery_refused.py
"""

import copy
import time
from datetime import UTC, datetime, timedelta

import pytest

import fyp.core.data_io as data_io
import web_interface.tasks.process_manager as pm
import web_interface.tasks.runtime as runtime
from web_interface.services import refresh_pipeline as rp
from web_interface.tasks import run_logs, worker_registry
from web_interface.tasks.task_status import STATUS_PREFIX
from web_interface.workers import run_embeddings_refresh as rer


class _MemoryStorage:
    """Every data_io file in memory, with a log of the names written."""

    def __init__(self):
        self.files: dict = {}
        self.written: list[str] = []

    def save_json(self, data=None, storage_location="", filename="", **kw):
        self.files[filename] = copy.deepcopy(data)
        self.written.append(filename)

    def load_json(self, storage_location="", filename="", **kw):
        return copy.deepcopy(self.files.get(filename))

    def exists(self, storage_location="", filename="", **kw):
        return filename in self.files

    def remove(self, storage_location="", filename="", **kw):
        self.files.pop(filename, None)
        self.written.append(filename)

    def update_json(self, storage_location="", filename="", mutate=None, default=None, **kw):
        current = copy.deepcopy(self.files.get(filename, default))
        result = mutate(current)
        if result is not None:
            self.files[filename] = copy.deepcopy(result)
            self.written.append(filename)
        return result


@pytest.fixture
def hub(monkeypatch):
    """In-memory storage and process_stats, a recording dispatcher, quiet run logs."""
    storage = _MemoryStorage()
    for fn in ("save_json", "load_json", "exists", "remove", "update_json"):
        monkeypatch.setattr(data_io, fn, getattr(storage, fn))

    store: dict = {}
    live: dict = {}

    def fake_load():
        live.clear()
        live.update(copy.deepcopy(store))

    def fake_save():
        store.update(copy.deepcopy(live))

    for module in (pm, runtime):
        monkeypatch.setattr(module, "process_stats", live)
        monkeypatch.setattr(module, "load_process_stats", fake_load)
        monkeypatch.setattr(module, "save_process_stats", fake_save)

    dispatched: list = []

    def fake_dispatch(name, args, **kwargs):
        dispatched.append((name, dict(args)))
        return True, "queued"

    monkeypatch.setattr(pm, "dispatch_cloud_task", fake_dispatch)
    monkeypatch.setattr(runtime, "dispatch_deadline_for", lambda n, a: 1800)

    attached: list = []
    monkeypatch.setattr(run_logs, "attach_run", lambda key, **kw: attached.append(key) or "")
    for fn in ("open_run", "append", "detach", "finalize", "abort_run"):
        monkeypatch.setattr(run_logs, fn, lambda *a, **kw: None)
    monkeypatch.setattr(run_logs, "new_run_id", lambda: "log-next")

    runtime.ensure_task_functions_loaded()

    class Hub:
        pass

    h = Hub()
    h.storage = storage
    h.stats = store
    h.dispatched = dispatched
    h.attached = attached
    return h


def _seed_run_waiting_on_embeddings(hub) -> dict:
    """A consolidation-origin run whose embeddings step is dispatched and live."""
    record = rp.plan_run("consolidate_enrichment", kind="consolidate", started_by="patrik")
    rp.seed_run(record)
    rp.record_dispatch(record["run_id"], {"embeddings_refresh": {"scope": "", "reason": ""}})
    now = datetime.now(UTC)
    hub.stats["consolidate_enrichment"] = {
        "last_run_end_time": now.isoformat(),
        "last_run_outcome": "Success",
        "pipeline_impact": {
            "new_annotation_item_count": 813707,
            "affected_study_names": ["s1"],
            "affected_collection_ids": ["c1"],
        },
    }
    # Yesterday's embeddings run: outside this run's window, so not a result.
    hub.stats["embeddings_refresh"] = {
        "last_run_end_time": (now - timedelta(days=1)).isoformat(),
        "last_run_outcome": "Success",
        "embeddings_embedded_run": 0,
    }
    return rp.load_run()


def _hold_lease(hub, run_id: str, executed: range) -> None:
    hub.storage.files[rer._LEASE_FILE] = {
        "run_id": run_id,
        "executed": {str(i): True for i in executed},
        "updated_at": time.time(),
    }


def test_a_refused_duplicate_link_leaves_the_run_untouched(hub, monkeypatch):
    """The 2026-12-12 delivery: link 29 again, while the original is still embedding."""
    record = _seed_run_waiting_on_embeddings(hub)
    _hold_lease(hub, "chainA", range(30))
    lease_before = copy.deepcopy(hub.storage.files[rer._LEASE_FILE])
    stats_before = copy.deepcopy(hub.stats)

    def _must_not_run(**kw):
        raise AssertionError("a refused delivery must not run the worker")

    monkeypatch.setitem(runtime.TASK_FUNCTIONS, "embeddings_refresh", _must_not_run)

    ok = runtime.run_task_with_stats(
        "embeddings_refresh",
        {
            "chunk_index": 29,
            "run_id": "chainA",
            "embedded_so_far": 580000,
            "initial_total": 813707,
            "pipeline_run_id": record["run_id"],
            "pipeline_stage_index": 2,
            "pipeline_stage_total": 4,
            "log_run_id": "log-chain",
            "started_by": "patrik (via consolidate_enrichment)",
        },
        retry_count=1,
    )

    # Acknowledged (HTTP 200), so the queue stops redelivering it.
    assert ok is True
    # Nothing advanced: no step dispatched, and the run record is exactly as it was.
    assert hub.dispatched == []
    after = rp.load_run()
    assert {k: v["state"] for k, v in after["steps"].items()} == {
        k: v["state"] for k, v in record["steps"].items()
    }
    assert after == record
    assert after["in_flight"] is True
    # The live chain keeps its status file, its stats row, its run log and its lease.
    assert not [f for f in hub.storage.written if f.startswith(STATUS_PREFIX)]
    assert hub.stats == stats_before
    assert hub.attached == []
    assert hub.storage.files[rer._LEASE_FILE] == lease_before


def test_a_redelivered_first_link_is_refused_after_the_run_finished(hub):
    """A one-batch run can finish before the queue redelivers its only link.

    The first link gets its run id from the Cloud Task's name, which the
    redelivery repeats; a fresh uuid would look like a new run and embed again.
    """
    original = {"pipeline_run_id": "run-1"}
    first = dict(original)
    assert rer.claim_delivery(first, "3365913101154300007") is True
    assert first["run_id"] == "task-3365913101154300007"
    rer._release_lease(first["run_id"])

    assert rer.claim_delivery(dict(original), "3365913101154300007") is False
    # A different task is a new run, and the released lease does not block it.
    assert rer.claim_delivery(dict(original), "4442552436393254136") is True


def test_an_accepted_link_runs_under_the_claimed_run_id_and_advances(hub, monkeypatch):
    """Control: the guard sits in front of the worker, not in the way of it."""
    record = _seed_run_waiting_on_embeddings(hub)
    seen: list = []

    def _worker(reporter=None, task_args=None):
        seen.append(dict(task_args))
        reporter.emit_data({"embeddings_embedded_run": 233707, "embeddings_skipped": False})
        return None

    monkeypatch.setitem(runtime.TASK_FUNCTIONS, "embeddings_refresh", _worker)

    ok = runtime.run_task_with_stats(
        "embeddings_refresh",
        {"pipeline_run_id": record["run_id"], "log_run_id": "log-chain"},
        delivery_id="T0",
    )

    assert ok is True
    assert seen and seen[0]["run_id"] == "task-T0"
    assert [name for name, _ in hub.dispatched] == ["video_map_refresh"]
    assert rp.load_run()["steps"]["video_map_refresh"]["state"] == "dispatched"
    assert hub.storage.files[f"{STATUS_PREFIX}/embeddings_refresh.json"]["state"] == "completed"


def test_an_unreadable_lease_fails_the_step_instead_of_running_it(hub, monkeypatch):
    """A guard that cannot decide must not let the link run unguarded."""
    record = _seed_run_waiting_on_embeddings(hub)

    def _broken_update_json(**kw):
        raise OSError("storage unavailable")

    def _must_not_run(**kw):
        raise AssertionError("an undecided claim must not run the worker")

    monkeypatch.setattr(data_io, "update_json", _broken_update_json)
    monkeypatch.setitem(runtime.TASK_FUNCTIONS, "embeddings_refresh", _must_not_run)
    monkeypatch.setattr(runtime.task_failures, "record_failure", lambda **kw: None)

    ok = runtime.run_task_with_stats(
        "embeddings_refresh",
        {"chunk_index": 3, "run_id": "chainA", "pipeline_run_id": record["run_id"]},
    )

    assert ok is False
    assert hub.dispatched == []
    run = rp.load_run()
    assert run["failed_at"] == "embeddings_refresh" and run["in_flight"] is False


def test_the_route_hands_the_task_name_to_the_guard(monkeypatch):
    """The Cloud Task's name is what identifies a redelivery."""
    import web_interface.fyp_data_hub as hub_app

    monkeypatch.setattr(hub_app, "_IS_TASK_RUNNER", True)
    app = hub_app.create_app()
    app.testing = True
    app.config["WTF_CSRF_ENABLED"] = False

    runtime.ensure_task_functions_loaded()
    asked: list = []

    def _refuse(task_args, delivery_id):
        asked.append(delivery_id)
        return False

    monkeypatch.setitem(runtime.TASK_CLAIMS, "embeddings_refresh", _refuse)
    with app.test_client() as client:
        res = client.post(
            "/internal/run-task/embeddings_refresh",
            json={"chunk_index": 29, "run_id": "chainA"},
            headers={"X-CloudTasks-TaskName": "3365913101154300007"},
        )
    assert res.status_code == 200
    assert asked == ["3365913101154300007"]


def test_every_declared_claim_resolves():
    """A misspelt claim would leave a guarded worker running unguarded."""
    claims = worker_registry.load_delivery_claims()
    declared = {name for name, spec in worker_registry.WORKERS.items() if spec.claim}
    assert set(claims) == declared
    assert claims["embeddings_refresh"] is rer.claim_delivery
