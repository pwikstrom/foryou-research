"""Driving a refresh run through the real advance code, one completion at a time.

The planner is tested in ``test_pipeline_order.py``; this exercises what the
task runner does with its decisions — what gets dispatched, what the run record
ends up saying, and the cases where a run must STOP rather than carry on:

* a run started from a worker card dispatches its dependents and finishes;
* a run whose upstream changed nothing dispatches nothing at all;
* a failed or cancelled step ends the run instead of advancing it onto inputs
  that were never rebuilt;
* a study save's own chain, which carries no run record, still advances and
  leaves the record alone;
* the weekly shadow verification, which shares the consolidate status key, never
  touches a run.

Usage:
    python -m pytest tests/unit/test_refresh_pipeline_advance.py
"""

from datetime import UTC, datetime

import pytest

import web_interface.tasks.process_manager as pm
import web_interface.tasks.runtime as runtime
from web_interface.services import refresh_pipeline as rp


@pytest.fixture
def runner(monkeypatch):
    """An in-memory process_stats plus a recording Cloud Tasks dispatcher."""
    store: dict = {}
    live: dict = {}
    dispatched: list = []
    statuses: dict = {}

    def fake_load():
        live.clear()
        live.update({k: dict(v) if isinstance(v, dict) else v for k, v in store.items()})

    def fake_save():
        store.update({k: dict(v) if isinstance(v, dict) else v for k, v in live.items()})

    monkeypatch.setattr(pm, "process_stats", live)
    monkeypatch.setattr(pm, "load_process_stats", fake_load)
    monkeypatch.setattr(pm, "save_process_stats", fake_save)
    monkeypatch.setattr(runtime, "process_stats", live)
    monkeypatch.setattr(runtime, "load_process_stats", fake_load)
    monkeypatch.setattr(runtime, "save_process_stats", fake_save)

    def fake_dispatch(name, args, **kwargs):
        dispatched.append((name, dict(args)))
        return True, "queued"

    # The advance imports the dispatcher from process_manager at call time.
    monkeypatch.setattr(pm, "dispatch_cloud_task", fake_dispatch)
    monkeypatch.setattr(runtime, "dispatch_deadline_for", lambda n, a: 1800)
    monkeypatch.setattr(runtime, "stamp_task_status", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "read_task_status", lambda n: statuses.get(n))
    monkeypatch.setattr(runtime.run_logs, "open_run", lambda *a, **kw: None)
    monkeypatch.setattr(runtime.run_logs, "new_run_id", lambda: "log-1")

    class Harness:
        dispatched = None
        statuses = None

        def finish(self, step, data=None, outcome="Success"):
            """Pretend the worker ran: write its stats entry as the runner does."""
            fake_load()
            end = datetime.now(UTC).isoformat()
            live[step] = {
                **(live.get(step) or {}),
                **(data or {}),
                "last_run_end_time": end,
                "last_run_duration": 5.0,
                "last_run_outcome": outcome,
            }
            fake_save()
            statuses[step] = {
                "state": "completed" if outcome == "Success" else "failed",
                "updated_at": end,
            }

        def seed(self, origin, **kwargs):
            record = rp.plan_run(origin, **kwargs)
            rp.seed_run(record)
            return record

        def states(self):
            return {k: v.get("state") for k, v in (rp.load_run() or {})["steps"].items()}

        def args_for(self, step):
            for name, args in dispatched:
                if name == step:
                    return args
            return None

        def names(self):
            return [name for name, _ in dispatched]

    harness = Harness()
    harness.dispatched = dispatched
    harness.statuses = statuses
    return harness


def test_a_card_run_dispatches_its_dependents(runner):
    record = runner.seed("video_map_refresh", kind="card", started_by="patrik")
    runner.finish("video_map_refresh", {"map_niche_changed": 3120})

    runtime._advance_refresh_run(
        "video_map_refresh",
        {"pipeline_run_id": record["run_id"], "started_by": "patrik"},
        "Success",
    )

    assert runner.names() == ["recode_refresh_studies"]
    args = runner.args_for("recode_refresh_studies")
    assert args["pipeline_run_id"] == record["run_id"]
    # Attribution survives the hop, so the run log says who is behind it.
    assert args["started_by"] == "patrik (via video_map_refresh)"
    assert runner.states()["recode_refresh_studies"] == "dispatched"
    assert rp.run_in_flight() is True


def test_a_run_that_changed_nothing_dispatches_nothing(runner):
    record = runner.seed("video_map_refresh", kind="card", started_by="patrik")
    runner.finish("video_map_refresh", {"map_niche_changed": 0, "map_cold_start": False})

    runtime._advance_refresh_run(
        "video_map_refresh", {"pipeline_run_id": record["run_id"]}, "Success"
    )

    assert runner.names() == []
    run = rp.load_run()
    assert run["in_flight"] is False
    assert "Nothing downstream needed refreshing" in run["summary"]
    # Every skipped step says why, so the chart reads as a decision, not a gap.
    assert all(
        step.get("reason") for name, step in run["steps"].items() if step["state"] == "pruned"
    )


def test_the_fork_dispatches_every_remaining_leaf_at_once(runner):
    record = runner.seed("video_map_refresh", kind="card", started_by="patrik")
    record["steps"]["recode_refresh_studies"] = {"state": "dispatched"}
    rp.seed_run(record)
    runner.finish("video_map_refresh", {"map_niche_changed": 12})
    runner.finish("recode_refresh_studies", {"studies_changed": ["s1"]})

    runtime._advance_refresh_run(
        "recode_refresh_studies", {"pipeline_run_id": record["run_id"]}, "Success"
    )

    assert set(runner.names()) == set(rp.LEAVES)
    run = rp.load_run()
    assert run["fork_at"] == "recode_refresh_studies"
    assert set(run["fork"]["leaves"]) == set(rp.LEAVES)
    # Every leaf carries the same fork timestamp, so none can be tripped by a
    # sibling's stale terminal status from an earlier run.
    stamps = {runner.args_for(l)["pipeline_fork_ts"] for l in rp.LEAVES}
    assert len(stamps) == 1


def test_a_failed_step_stops_the_run(runner):
    record = runner.seed("embeddings_refresh", kind="card", started_by="patrik")
    runner.finish("embeddings_refresh", {}, outcome="Fail")

    runtime._advance_refresh_run(
        "embeddings_refresh", {"pipeline_run_id": record["run_id"]}, "Fail"
    )

    run = rp.load_run()
    assert runner.names() == []
    assert run["in_flight"] is False and run["partial"] is True
    assert run["failed_at"] == "embeddings_refresh"
    # Planned-and-never-ran is "skipped", which is a different statement from
    # the deliberate "pruned".
    assert runner.states()["video_map_refresh"] == "skipped"


def test_a_cancelled_step_stops_the_run(runner):
    """Cancelling a step must not advance the run onto caches it never rebuilt."""
    record = runner.seed("video_map_refresh", kind="card", started_by="patrik")
    runner.finish("video_map_refresh", {"map_niche_changed": 500})

    runtime._advance_refresh_run(
        "video_map_refresh", {"pipeline_run_id": record["run_id"]}, "Success", cancelled=True
    )

    run = rp.load_run()
    assert runner.names() == []
    assert run["in_flight"] is False and run["partial"] is True
    assert run["reason"] == "cancelled"


def test_a_stale_run_id_never_advances_a_newer_run(runner):
    """A late completion from a replaced run must not stamp the current one."""
    old = runner.seed("video_map_refresh", kind="card")
    new = runner.seed("consolidate_enrichment", kind="consolidate")
    runner.finish("video_map_refresh", {"map_niche_changed": 999})

    runtime._advance_refresh_run("video_map_refresh", {"pipeline_run_id": old["run_id"]}, "Success")

    assert runner.names() == []
    assert rp.load_run()["run_id"] == new["run_id"]


def test_a_chain_without_a_run_record_still_advances(runner):
    """The study save's own sessions chain predates the run record and stays."""
    record = runner.seed("consolidate_enrichment", kind="consolidate")

    runtime._advance_refresh_run(
        "study_refresh",
        {
            "pipeline_remaining": [
                {
                    "task": "sessions_refresh",
                    "task_args": {"stale_only": True, "skip_if_busy": True},
                }
            ]
        },
        "Success",
    )

    assert runner.names() == ["sessions_refresh"]
    args = runner.args_for("sessions_refresh")
    assert args["stale_only"] is True and "pipeline_run_id" not in args
    # And it leaves the run record alone — it is not part of a run.
    assert rp.load_run()["run_id"] == record["run_id"]
    assert runner.states()["sessions_refresh"] == "planned"


def test_a_leaf_completion_runs_the_barrier_not_the_planner(runner):
    record = runner.seed("consolidate_enrichment", kind="consolidate")
    fork_ts = datetime.now(UTC).isoformat()
    leaves = ["meta_refresh_groups", "pca_refresh"]
    runner.finish("meta_refresh_groups", {})
    # pca has not finished, so the barrier must wait and dispatch nothing.
    runtime._advance_refresh_run(
        "meta_refresh_groups",
        {
            "pipeline_run_id": record["run_id"],
            "pipeline_leaves": leaves,
            "pipeline_fork_ts": fork_ts,
        },
        "Success",
    )

    assert runner.names() == []
    assert rp.load_run()["in_flight"] is True


def test_the_shadow_verification_never_touches_a_run(runner):
    """It shares the consolidate status key but consolidates nothing."""
    record = runner.seed("consolidate_enrichment", kind="consolidate")
    runner.finish("consolidate_enrichment", {})

    runtime._advance_refresh_run(
        "consolidate_enrichment", {"verify_consolidation": True}, "Success"
    )

    assert runner.names() == []
    assert rp.load_run()["run_id"] == record["run_id"]
    assert runner.states()["embeddings_refresh"] == "planned"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_a_consolidation_started_without_auto_refresh_plans_no_cascade(runner):
    """The plain-API door must not cascade when the caller did not ask it to.

    ``/api/start/consolidate_enrichment`` plans ``consolidate_only`` unless
    ``auto_refresh`` is set, so a consolidation started that way records its
    impact as deferred debt (as it always has) instead of quietly rebuilding
    every cache behind the operator's back.
    """
    record = runner.seed("consolidate_enrichment", kind="card", mode="consolidate_only")
    # The consolidation still writes its impact — the run just does not act on it.
    runner.finish(
        "consolidate_enrichment",
        {
            "consolidation_impact": {
                "new_annotation_item_count": 900,
                "affected_study_names": ["s1"],
                "affected_collection_ids": ["c1"],
            }
        },
    )

    runtime._advance_refresh_run(
        "consolidate_enrichment", {"pipeline_run_id": record["run_id"]}, "Success"
    )

    assert runner.names() == []
    assert all(
        state == "not_planned"
        for step, state in runner.states().items()
        if step != "consolidate_enrichment"
    )
    assert rp.load_run()["in_flight"] is False


def test_a_consolidate_only_run_keeps_the_impact_it_never_refreshed(runner):
    """The impact panel is the only record of what a skipped refresh still owes.

    Prod, 2026-09-04: a 50-video annotation run was consolidated with the
    refresh unticked. The consolidation wrote a real impact — 7 studies, 7
    collections — and deferred it correctly, but the run then finished and the
    finish path dropped ``consolidation_impact`` as "consumed". Nothing had
    consumed it: the run deliberately refreshed nothing. The operator was left
    with no impact panel, no "Refresh All Affected", and a summary claiming
    nothing needed refreshing.
    """
    record = runner.seed("consolidate_enrichment", kind="consolidate", mode="consolidate_only")
    impact = {
        "new_annotation_item_count": 50,
        "affected_study_names": ["standard_study", "scraped_ones"],
        "affected_collection_ids": ["c1", "c2"],
    }
    runner.finish("consolidate_enrichment", {"consolidation_impact": impact})

    runtime._advance_refresh_run(
        "consolidate_enrichment", {"pipeline_run_id": record["run_id"]}, "Success"
    )

    entry = pm.process_stats["consolidate_enrichment"]
    assert entry.get("consolidation_impact") == impact, (
        "a run that refreshed nothing has consumed nothing"
    )
    # And it must not tell the operator the opposite of what the ledger says.
    assert "Nothing downstream needed refreshing" not in (rp.load_run().get("summary") or "")


def test_a_run_that_refreshed_something_does_consume_the_impact(runner):
    """The flip side, so the fix above cannot become "never consume it".

    A run that actually dispatched a downstream step HAS rebuilt those caches,
    so the impact is spent and "Refresh All Affected" must stop being offered.
    """
    runner.seed("consolidate_enrichment", kind="consolidate")
    impact = {
        "new_annotation_item_count": 50,
        "affected_study_names": ["standard_study"],
        "affected_collection_ids": ["c1"],
    }
    pm.load_process_stats()
    pm.process_stats["consolidate_enrichment"] = {"consolidation_impact": impact}
    pm.save_process_stats()

    finished = {
        "origin_kind": "consolidate",
        "mode": "refresh",
        "summary": "Refreshed study definitions.",
        "finished_ts": "2026-09-04T01:00:00+00:00",
        "partial": False,
        "failed_at": None,
        "steps": {"recode_refresh_studies": {"state": "dispatched"}},
    }
    assert rp.run_refreshed_anything(finished) is True
    runtime._publish_run_summary(finished)

    entry = pm.process_stats["consolidate_enrichment"]
    assert "consolidation_impact" not in entry
    assert entry["last_pipeline_summary"] == "Refreshed study definitions."


def _status_files(monkeypatch, files: dict):
    """Stand in for the workers' GCS status files — the single-writer record
    the sweep must trust, not the hub's lazily-loaded process_stats."""
    import web_interface.tasks.task_status as ts

    monkeypatch.setattr(ts, "read_task_status", lambda name: files.get(name))


_RUN = {
    "run_id": "r1",
    "started_ts": "2026-09-04T03:33:28.937522+00:00",
    "updated_ts": "2026-09-04T03:35:36.988890+00:00",  # embeddings dispatch
    "steps": {
        "consolidate_enrichment": {"state": "origin"},
        "embeddings_refresh": {"state": "dispatched"},
        "video_map_refresh": {"state": "planned"},
    },
}


def test_a_step_working_longer_than_the_window_is_not_abandonment(runner, monkeypatch):
    """The abandoned-run sweep must not fire in a step's completion gap.

    Prod, 2026-09-04, twice: the record is written when a step is DISPATCHED
    and left alone while it works, so embeddings running 62 s left it "stale"
    for the whole batch. The instant embeddings completed — nothing running,
    record untouched for 62 s — the hub declared the run abandoned, a fraction
    of a second before the runner would have dispatched the semantic map.

    The worker's status file is written the moment it completes and is what
    the sweep must read.
    """
    _status_files(
        monkeypatch,
        {
            "embeddings_refresh": {
                "state": "completed",
                "updated_at": "2026-09-04T03:36:38.430245+00:00",
            }
        },
    )
    assert rp.last_activity_ts(_RUN) == "2026-09-04T03:36:38.430245+00:00"


def test_the_hub_must_not_trust_its_stale_process_stats(runner, monkeypatch):
    """The first version of this fix read process_stats and still lost the run.

    The hub never reloads process_stats before sweeping, so its copy held the
    PREVIOUS run's embeddings end time — older than started_ts, ignored — and
    the sweep fell back to the stale record. With a fresh status file the
    activity is found regardless of what process_stats says.
    """
    pm.load_process_stats()
    pm.process_stats["embeddings_refresh"] = {
        "last_run_end_time": "2026-09-04T02:57:58.778672+00:00"
    }  # last run
    pm.save_process_stats()
    _status_files(
        monkeypatch,
        {
            "embeddings_refresh": {
                "state": "completed",
                "updated_at": "2026-09-04T03:36:38.430245+00:00",
            }
        },
    )
    assert rp.last_activity_ts(_RUN) == "2026-09-04T03:36:38.430245+00:00", (
        "a stale hub-side process_stats must not hide a step that just completed"
    )


def test_a_queued_undelivered_step_keeps_the_run_alive(runner, monkeypatch):
    """Prod, 2026-09-04 04:54: the semantic map was dispatched at 04:32 but the
    queue (no free runner instance) did not deliver it until 04:55. Nothing was
    running, nothing had completed, so the sweep called the run dead at the
    600 s mark — twenty seconds before the task woke. The queue's own
    maxRetryDuration is 3600 s: a fresh "queued" stamp means a delivery is
    still owed, and the run is alive."""
    from datetime import UTC, datetime, timedelta

    record = {
        "run_id": "r3",
        "started_ts": "2026-09-04T04:28:40+00:00",
        "steps": {
            "consolidate_enrichment": {"state": "origin"},
            "video_map_refresh": {"state": "dispatched"},
        },
    }
    recent = (datetime.now(UTC) - timedelta(minutes=23)).isoformat()
    _status_files(monkeypatch, {"video_map_refresh": {"state": "queued", "updated_at": recent}})
    assert rp.awaiting_delivery(record) == "video_map_refresh"


def test_a_queued_stamp_older_than_the_queue_can_redeliver_is_lost(runner, monkeypatch):
    """Past maxRetryDuration the queue has given up; the sweep may proceed."""
    from datetime import UTC, datetime, timedelta

    record = {
        "run_id": "r4",
        "started_ts": "2026-09-04T00:00:00+00:00",
        "steps": {"video_map_refresh": {"state": "dispatched"}},
    }
    stale = (
        datetime.now(UTC) - timedelta(seconds=rp.QUEUED_DELIVERY_GRACE_SECONDS + 60)
    ).isoformat()
    _status_files(monkeypatch, {"video_map_refresh": {"state": "queued", "updated_at": stale}})
    assert rp.awaiting_delivery(record) is None


def test_a_spine_dispatch_is_stamped_queued(runner, monkeypatch):
    """The fork leaves were always stamped; the spine was not, which is why a
    delayed map was invisible. Every dispatch must leave a definitive mark."""
    stamped = []
    monkeypatch.setattr(
        runtime, "stamp_task_status", lambda n, st, *a, **k: stamped.append((n, st))
    )
    record = runner.seed("consolidate_enrichment", kind="armed")
    runner.finish(
        "consolidate_enrichment",
        {
            "consolidation_impact": {
                "new_annotation_item_count": 50,
                "affected_study_names": ["s1"],
                "affected_collection_ids": ["c1"],
            },
            "pipeline_impact": {
                "new_annotation_item_count": 50,
                "affected_study_names": ["s1"],
                "affected_collection_ids": ["c1"],
            },
        },
    )
    runtime._advance_refresh_run(
        "consolidate_enrichment", {"pipeline_run_id": record["run_id"]}, "Success"
    )
    assert ("embeddings_refresh", "queued") in stamped, stamped

    """The flip side: the fix must not make a genuinely dead run immortal."""
    record = {
        "run_id": "r2",
        "started_ts": "2026-09-04T01:59:00+00:00",
        "updated_ts": "2026-09-04T02:00:00+00:00",
        "steps": {"consolidate_enrichment": {"state": "origin"}},
    }
    # Only an OLDER run's timestamps exist anywhere — none may count.
    _status_files(
        monkeypatch,
        {
            "consolidate_enrichment": {
                "state": "completed",
                "updated_at": "2026-09-04T01:00:00+00:00",
            }
        },
    )
    pm.load_process_stats()
    pm.process_stats["consolidate_enrichment"] = {"last_run_end_time": "2026-09-04T01:00:00+00:00"}
    pm.save_process_stats()
    assert rp.last_activity_ts(record) == "2026-09-04T02:00:00+00:00"


def test_an_outstanding_fan_out_is_not_declared_abandoned(runner, monkeypatch):
    """The 60s abandoned-run sweep must not race the fork's own 600s grace.

    A leaf dropped by a 429 is redelivered minutes later, and
    ``resolve_forked_pipeline`` is what owns that window. Between the fork and
    the leaf booting, no step is "running" and the record has not been written
    for over a minute — exactly the shape the sweep looks for — so the fork has
    to veto it, or a run that is about to finish normally is failed instead.
    """
    import inspect

    from web_interface.routes.management import enrichment as en

    src = inspect.getsource(en.get_enrichment_stats)
    i = src.index("flag_in_flight and not any_step_running")
    line = src[i : src.index("\n", i)]
    assert 'refresh_run.get("fork")' in line, (
        "the abandoned-run sweep must stand down while a fan-out is outstanding"
    )


# ---------------------------------------------------------------------------
# A step moves its run on once (Cloud Tasks can deliver a step twice)
# ---------------------------------------------------------------------------


def _run_up_to_recode(runner) -> str:
    """A consolidation run whose map has finished once and whose recode is running."""
    record = runner.seed("consolidate_enrichment", kind="consolidate", started_by="patrik")
    run_id = record["run_id"]
    runner.finish(
        "consolidate_enrichment",
        {
            "pipeline_impact": {
                "new_annotation_item_count": 7673,
                "affected_study_names": ["s1", "s2"],
                "affected_collection_ids": ["c1"],
            }
        },
    )
    runtime._advance_refresh_run("consolidate_enrichment", {"pipeline_run_id": run_id}, "Success")
    runner.finish("embeddings_refresh", {"embeddings_embedded_run": 7673})
    runtime._advance_refresh_run("embeddings_refresh", {"pipeline_run_id": run_id}, "Success")
    runner.finish("video_map_refresh", {"map_niche_changed": 1200})
    runtime._advance_refresh_run("video_map_refresh", {"pipeline_run_id": run_id}, "Success")
    assert runner.names() == ["embeddings_refresh", "video_map_refresh", "recode_refresh_studies"]
    return run_id


def test_a_step_delivered_twice_moves_the_run_on_once(runner):
    """The second copy of the map finishing must not move the run past recode.

    Before: the second report pruned group stats and PCA as "study definitions
    did not run" while recode was still rebuilding them, and forked timelines
    and sessions early.
    """
    run_id = _run_up_to_recode(runner)
    before = runner.states()

    runner.finish("video_map_refresh", {"map_niche_changed": 1200})
    runtime._advance_refresh_run("video_map_refresh", {"pipeline_run_id": run_id}, "Success")

    assert runner.names() == ["embeddings_refresh", "video_map_refresh", "recode_refresh_studies"]
    assert runner.states() == before
    assert before["meta_refresh_groups"] == "planned" and before["pca_refresh"] == "planned"

    # The run carries on normally when recode itself reports.
    runner.finish("recode_refresh_studies", {"studies_changed": ["s1"]})
    runtime._advance_refresh_run("recode_refresh_studies", {"pipeline_run_id": run_id}, "Success")
    assert set(runner.names()[3:]) == set(rp.LEAVES)


def test_a_failing_copy_does_not_stop_a_run_the_first_copy_moved_on(runner):
    run_id = _run_up_to_recode(runner)

    runtime._advance_refresh_run("video_map_refresh", {"pipeline_run_id": run_id}, "Fail")

    run = rp.load_run()
    assert run["in_flight"] is True and run["partial"] is False
    assert run["failed_at"] is None
    assert runner.states()["recode_refresh_studies"] == "dispatched"


def test_a_leaf_reporting_twice_still_closes_the_fan_out(runner):
    """Leaves are not deduplicated: a duplicate leaf may be the last event."""
    record = runner.seed("consolidate_enrichment", kind="consolidate")
    fork_ts = datetime.now(UTC).isoformat()
    leaves = ["meta_refresh_groups", "pca_refresh"]
    leaf_args = {
        "pipeline_run_id": record["run_id"],
        "pipeline_leaves": leaves,
        "pipeline_fork_ts": fork_ts,
    }
    runner.finish("pca_refresh", {})
    runner.statuses["meta_refresh_groups"] = {
        "state": "running",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    runtime._advance_refresh_run("pca_refresh", leaf_args, "Success")
    assert rp.load_run()["in_flight"] is True

    runner.finish("meta_refresh_groups", {})
    runtime._advance_refresh_run("pca_refresh", leaf_args, "Success")
    assert rp.load_run()["in_flight"] is False


def test_an_unreadable_record_still_moves_the_run_on(runner, monkeypatch):
    """A lost advance would stall the run; the check fails open."""
    record = runner.seed("video_map_refresh", kind="card", started_by="patrik")
    runner.finish("video_map_refresh", {"map_niche_changed": 3120})

    def _broken(run_id, step):
        raise OSError("storage unavailable")

    monkeypatch.setattr(rp, "claim_step_report", _broken)
    runtime._advance_refresh_run(
        "video_map_refresh", {"pipeline_run_id": record["run_id"]}, "Success"
    )
    assert runner.names() == ["recode_refresh_studies"]
