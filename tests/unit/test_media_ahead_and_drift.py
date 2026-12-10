"""Fetching videos ahead of a local model, and the weekly drift check of a machine's annotator."""

import json
import os
import threading
import time
from datetime import timedelta

import pytest

import fyp.core.data_io as data_io
from fyp.annotation.backends import media_ahead
from web_interface.services import annotation_backlog as backlog
from web_interface.services import backlog_drift
from web_interface.workers import backlog_annotator as worker

# ---------------------------------------------------------------- fetching ahead


def _read(path):
    with open(path) as handle:
        return handle.read()


def _fake_fetch(log, delay=0.0, missing=()):
    def fetch(item_id, platform, dest):
        time.sleep(delay)
        log.append(item_id)
        if item_id in missing:
            return False
        with open(dest, "w") as handle:
            handle.write(f"video {item_id} on {platform}")
        return True

    return fetch


def test_videos_are_fetched_in_order_and_taken_once(tmp_path, monkeypatch):
    monkeypatch.setenv(media_ahead.MEDIA_AHEAD_ENV, str(tmp_path))
    ids = [f"v{i}" for i in range(6)]
    fetched = []
    with media_ahead.Prefetcher(
        ids, {"v1": "instagram"}, str(tmp_path), workers=1, fetch=_fake_fetch(fetched)
    ) as pf:
        deadline = time.time() + 5
        while pf.fetched < 6 and time.time() < deadline:
            time.sleep(0.02)
        assert fetched == ids
        path, cleanup = media_ahead.take("v1", "instagram")
        assert path and _read(path) == "video v1 on instagram"
        # The same video cannot be taken twice, nor under another platform.
        assert media_ahead.take("v1", "instagram") == (None, None)
        assert media_ahead.take("v2", "instagram") == (None, None)
        cleanup()
        assert not os.path.exists(path)
    # Stopping removes what was not taken.
    assert os.listdir(tmp_path) == []


def test_fetching_pauses_when_enough_videos_wait(tmp_path, monkeypatch):
    monkeypatch.setenv(media_ahead.MEDIA_AHEAD_ENV, str(tmp_path))
    ids = [f"v{i}" for i in range(10)]
    fetched = []
    with media_ahead.Prefetcher(
        ids, {}, str(tmp_path), ahead=3, workers=1, fetch=_fake_fetch(fetched)
    ):
        time.sleep(0.5)
        assert len(fetched) == 3
        path, cleanup = media_ahead.take("v0", None)
        cleanup()
        time.sleep(0.8)
        assert len(fetched) == 4


def test_a_video_missing_from_the_bucket_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv(media_ahead.MEDIA_AHEAD_ENV, str(tmp_path))
    fetched = []
    with media_ahead.Prefetcher(
        ["a", "b", "c"], {}, str(tmp_path), workers=1, fetch=_fake_fetch(fetched, missing={"b"})
    ) as pf:
        deadline = time.time() + 5
        while pf.fetched + pf.missing < 3 and time.time() < deadline:
            time.sleep(0.02)
        assert pf.fetched == 2 and pf.missing == 1
        assert media_ahead.take("b", None) == (None, None)
        assert media_ahead.take("c", None)[0] is not None


def test_without_the_folder_nothing_is_taken(monkeypatch):
    monkeypatch.delenv(media_ahead.MEDIA_AHEAD_ENV, raising=False)
    assert media_ahead.take("v1", None) == (None, None)


def test_the_local_backend_reads_a_video_fetched_ahead(tmp_path, monkeypatch):
    from fyp.annotation.backends import qwen_local

    monkeypatch.setenv(media_ahead.MEDIA_AHEAD_ENV, str(tmp_path))
    ready = media_ahead.path_for(str(tmp_path), "123", "tiktok")
    with open(ready, "w") as handle:
        handle.write("x")

    def no_lookup(*a, **k):
        raise AssertionError("a video fetched ahead must not be looked up again")

    from fyp.core import media_paths

    monkeypatch.setattr(media_paths, "resolve_media", no_lookup)
    path, cleanup = qwen_local._fetch_media("123", "tiktok")
    assert _read(path) == "x"
    cleanup()
    assert os.listdir(tmp_path) == []


# ---------------------------------------------------------------- drift check


def _row(item_id, answer, version="av_q"):
    return {
        "item_id": item_id,
        "finish_reason": "STOP",
        "annotation_version": version,
        "response": json.dumps(answer),
    }


def _annotator(answers):
    calls = []
    lock = threading.Lock()

    def annotate_one(item_id, platform=None):
        with lock:
            calls.append((item_id, platform))
        return _row(item_id, answers[item_id])

    annotate_one.calls = calls
    return annotate_one


def test_first_run_makes_the_baseline_then_runs_are_compared(tmp_path):
    folder = str(tmp_path)
    assert backlog_drift.due(folder) is False  # not set up
    assert backlog_drift.init(folder, ["a", "b", "a", ""]) == 2
    assert backlog_drift.due(folder) is True

    same = {"a": {"story": "a cat", "n": 1}, "b": {"story": "a dog", "n": 2}}
    first = backlog_drift.run(folder, _annotator(same), {"a": "tiktok"}, workers=2)
    assert first["baseline"] is True and first["answered"] == 2
    assert backlog_drift.due(folder) is False

    second = backlog_drift.run(folder, _annotator(same))
    assert second["identical"] == 2 and second["field_agreement"] == 1.0
    assert second["drifted"] is False

    changed = {"a": {"story": "a black cat", "n": 1}, "b": {"story": "a horse", "n": 3}}
    third = backlog_drift.run(folder, _annotator(changed))
    assert third["identical"] == 0 and third["field_agreement"] == 0.25
    assert third["fields"] == {"n": 0.5, "story": 0.0} and third["drifted"] is True
    assert [s["baseline"] for s in backlog_drift.summaries(folder)] == [True, False, False]
    assert "DRIFTED" in backlog_drift.describe(third)


def test_a_week_later_the_check_is_due_again(tmp_path, monkeypatch):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a"])
    backlog_drift.run(folder, _annotator({"a": {"x": 1}}))
    later = backlog_drift._now() + timedelta(days=7, minutes=1)
    assert backlog_drift.due(folder) is False and backlog_drift.due(folder, later) is True
    backlog_drift.request(folder)
    assert backlog_drift.due(folder) is True


def test_init_again_keeps_the_old_baseline(tmp_path):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a"])
    backlog_drift.run(folder, _annotator({"a": {"x": 1}}))
    backlog_drift.init(folder, ["b"])
    kept = [n for n in os.listdir(folder) if n.startswith("baseline_until_")]
    assert len(kept) == 1 and not os.path.exists(os.path.join(folder, "baseline.jsonl"))


# ---------------------------------------------------------------- in the run loop


@pytest.fixture
def store(tmp_path, monkeypatch):
    def _resolve(storage_location="cache", filename=""):
        return (os.path.join(tmp_path, "store", filename), None, "local", None)

    os.makedirs(tmp_path / "store")
    monkeypatch.setattr(data_io, "resolve_paths", _resolve)
    monkeypatch.setattr(
        backlog, "eligible_ids", lambda ids=None, retry_ids=(), **_: list(ids or [])
    )
    return tmp_path


def test_the_run_checks_drift_between_chunks_and_carries_on_after_a_failure(store):
    backlog.set_backlog([f"7{i:018d}" for i in range(6)])
    folder = str(store / "drift")
    backlog_drift.init(folder, ["d1"])
    order = []

    def annotate(ids):
        order.append(("chunk", len(ids)))
        return ids, []

    def check():
        order.append(("drift",))
        if len(order) == 1:
            raise RuntimeError("model copy crashed")
        return backlog_drift.run(folder, _annotator({"d1": {"x": 1}}))

    out = worker.run(chunk=3, annotate=annotate, drift_dir=folder, drift_check=check)
    # Failed before the first chunk (still due), ran before the second, not again after.
    assert order == [("drift",), ("chunk", 3), ("drift",), ("chunk", 3)]
    assert out["ok"] == 6
    assert backlog.read_status()["worker"]["drift"]["baseline"] is True


def test_the_run_clears_the_folder_and_names_it_for_the_model_copies(store, monkeypatch):
    folder = store / "ahead"
    folder.mkdir()
    (folder / "left_over.mp4").write_text("x")
    (folder / "keep.txt").write_text("x")
    monkeypatch.delenv(media_ahead.MEDIA_AHEAD_ENV, raising=False)
    backlog.set_backlog([])
    worker.run(chunk=3, annotate=lambda ids: (ids, []), media_ahead_dir=str(folder))
    assert os.environ[media_ahead.MEDIA_AHEAD_ENV] == str(folder)
    assert sorted(os.listdir(folder)) == ["keep.txt"]
    monkeypatch.delenv(media_ahead.MEDIA_AHEAD_ENV)


def test_drift_command(store, capsys):
    folder = store / "drift"
    ids = store / "ids.txt"
    ids.write_text("a\nb\n")
    assert worker.main(["drift", "--dir", str(folder), "--init", str(ids)]) == 0
    assert worker.main(["drift", "--dir", str(folder), "--now"]) == 0
    assert worker.main(["drift", "--dir", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "set up with 2 video(s)" in out and "2 video(s) in the check; 0 run(s)" in out


def test_a_run_with_too_few_answers_fails_and_makes_no_baseline(tmp_path):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a", "b", "c"])

    def broken(item_id, platform=None):
        return {"item_id": item_id, "finish_reason": "DNF - see error", "response": ""}

    first = backlog_drift.run(folder, broken)
    assert first["failed"] is True and first["baseline"] is False
    assert not os.path.exists(os.path.join(folder, "baseline.jsonl"))
    assert "FAILED" in backlog_drift.describe(first)
    backlog_drift.request(folder)
    second = backlog_drift.run(folder, _annotator({i: {"x": 1} for i in "abc"}))
    assert second["baseline"] is True


def _extractor(vectors, version="ex_p1"):
    """``(item_id, platform) -> fields``, the vectors given per video."""

    def extract_one(item_id, platform=None):
        vec = vectors.get(item_id)
        return {
            "picture_vector": {
                "version": version,
                "ok": vec is not None,
                "error": "" if vec is not None else "media not found",
                "vector": vec,
            }
        }

    return extract_one


def test_extracted_vectors_are_checked_beside_the_answers(tmp_path):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a", "b"])
    answers = _annotator({"a": {"x": 1}, "b": {"x": 2}})
    same = {"a": [1.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0]}

    first = backlog_drift.run(folder, answers, extract_one=_extractor(same))
    assert first["extracted"]["baseline"] is True and first["extracted"]["made"] == 2
    assert os.path.exists(os.path.join(folder, backlog_drift.EXTRACTED_BASELINE_FILE))

    second = backlog_drift.run(folder, answers, extract_one=_extractor(same))
    assert second["extracted"]["fields"]["picture_vector"] == {
        "videos": 2,
        "lowest": 1.0,
        "median": 1.0,
    }
    assert second["drifted"] is False and second["extracted"]["drifted"] is False
    assert "vectors lowest similarity 1.0000" in backlog_drift.describe(second)

    moved = {"a": [1.0, 0.1, 0.0], "b": [0.0, 1.0, 0.0]}
    third = backlog_drift.run(folder, answers, extract_one=_extractor(moved))
    assert third["extracted"]["lowest"] < backlog_drift.VECTOR_FLOOR
    # The answers are unchanged, but the vectors drifted: the run is reported.
    assert third["field_agreement"] == 1.0 and third["drifted"] is True
    assert backlog_drift.describe(third).endswith("DRIFTED")


def test_a_new_tool_version_starts_a_new_vector_baseline(tmp_path):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a"])
    answers = _annotator({"a": {"x": 1}})
    backlog_drift.run(folder, answers, extract_one=_extractor({"a": [1.0, 0.0]}))
    newer = backlog_drift.run(
        folder, answers, extract_one=_extractor({"a": [0.0, 1.0]}, version="ex_p2")
    )
    assert newer["extracted"]["baseline"] is True and newer["drifted"] is False
    kept = [n for n in os.listdir(folder) if n.startswith("extracted_baseline_until_")]
    assert len(kept) == 1


def test_vectors_that_cannot_be_made_fail_the_vector_part_only(tmp_path):
    folder = str(tmp_path)
    backlog_drift.init(folder, ["a", "b"])
    answers = _annotator({"a": {"x": 1}, "b": {"x": 2}})
    result = backlog_drift.run(folder, answers, extract_one=_extractor({}))
    assert result["baseline"] is True  # the answers made their baseline
    assert result["extracted"]["failed"] is True
    assert not os.path.exists(os.path.join(folder, backlog_drift.EXTRACTED_BASELINE_FILE))
    assert "vectors FAILED" in backlog_drift.describe(result)
