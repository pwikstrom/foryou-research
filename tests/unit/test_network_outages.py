"""A dropped connection on the machine that annotates the backlog: waited out, never a failure.

The Mac's Wi-Fi dropped six times on 2026-12-10, for 30 to 33 minutes each.
These tests fake such an outage (a bucket that raises while "offline", and a
probe that says so) and check that:

* a video whose file could not be fetched is not marked failed: the fetch
  waits for the connection and tries again, and if it still cannot fetch the
  video it is left for a later pass, with no row;
* time spent waiting for the connection does not count towards a video's
  deadline;
* a chunk's results are held until they can be saved;
* a claim that cannot read the backlog drops nothing and is tried again;
* extracted fields wait on disk until they are stored;
* the local scraper and the model copies do not give up or stall offline.
"""

import json
import os
import threading
import time

import pytest

import fyp.core.data_io as data_io
from fyp.annotation import gemini_calls
from fyp.annotation.backends import media_ahead, qwen_copies
from fyp.annotation.extraction import store
from fyp.core import media_paths, network_wait
from fyp.core.fyp_config import get_config
from fyp.scrape import connectivity
from web_interface.services import annotation_backlog as backlog
from web_interface.workers import backlog_annotator as worker

# ---------------------------------------------------------------- a fake network


class Net:
    """The machine's connection: up or down, switched by the test."""

    def __init__(self):
        self.up = True

    def drop_for(self, seconds: float) -> None:
        """Go down now and come back after ``seconds`` (in the background)."""
        self.up = False
        threading.Timer(seconds, self._back).start()

    def _back(self):
        self.up = True

    def check(self):
        if not self.up:
            raise ConnectionError("[Errno 8] nodename nor servname provided")


class NotFound(Exception):
    """Stands in for google.api_core.exceptions.NotFound."""


class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket = bucket
        self.name = name
        self.size = len(bucket.objects.get(name, b""))

    def download_to_filename(self, path):
        self.bucket.net.check()
        if self.name in self.bucket.broken:
            raise ConnectionError("503 from the bucket")
        if self.name not in self.bucket.objects:
            raise NotFound(self.name)
        with open(path, "wb") as handle:
            handle.write(self.bucket.objects[self.name])


class FakeBucket:
    name = "fake-bucket"

    def __init__(self, net, objects, broken=()):
        self.net = net
        self.objects = dict(objects)
        self.broken = set(broken)

    def get_blob(self, name):
        self.net.check()
        if name in self.broken:
            raise ConnectionError("503 from the bucket")
        return FakeBlob(self, name) if name in self.objects else None

    def blob(self, name):
        return FakeBlob(self, name)


@pytest.fixture
def net(monkeypatch):
    """A fake connection behind every probe, polled quickly."""
    n = Net()
    monkeypatch.setattr(connectivity, "probe_online", lambda *a, **k: n.up)
    monkeypatch.setattr(network_wait, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(network_wait, "ONLINE_RETRY_DELAYS", (0.01, 0.01))
    monkeypatch.setattr(media_ahead, "_not_found", lambda exc: isinstance(exc, NotFound))
    return n


@pytest.fixture
def bucket(net, monkeypatch):
    """Media in a fake bucket: v0 to v9 under media/tiktok/, nothing else."""
    objects = {f"media/tiktok/v{i}.mp4": f"video v{i}".encode() for i in range(10)}
    b = FakeBucket(net, objects)
    data = get_config()["data_io"]
    monkeypatch.setitem(data, "bucket", b)
    monkeypatch.setitem(data, "use_gcs_for_media", True)
    monkeypatch.setitem(data, "gcs_media_prefix", "media")
    monkeypatch.setattr(media_paths, "_registered_platforms", lambda: ["tiktok"])
    media_paths._RESOLVE_CACHE.clear()
    monkeypatch.delenv(media_ahead.MEDIA_AHEAD_ENV, raising=False)
    yield b
    media_paths._RESOLVE_CACHE.clear()


# ---------------------------------------------------------------- the waiting itself


def test_waiting_ends_when_the_connection_returns_and_is_clocked(net):
    before = network_wait.offline_seconds()
    net.drop_for(0.2)
    assert network_wait.wait_until_online("a test") is True
    assert network_wait.offline_seconds() - before >= 0.15


def test_waiting_stops_on_request_or_after_its_limit(net):
    net.up = False
    stop = threading.Event()
    stop.set()
    assert network_wait.wait_until_online(stop_event=stop) is False
    assert network_wait.wait_until_online(max_wait=0.05) is False


def test_keep_trying_waits_offline_retries_online_and_lets_other_errors_through(net, monkeypatch):
    monkeypatch.setattr(network_wait, "_bucket_in_use", lambda: True)
    calls = []

    def save():
        calls.append(net.up)
        net.check()
        return "saved"

    net.drop_for(0.2)
    assert network_wait.keep_trying(save, "saving") == "saved"
    assert calls[0] is False and calls[-1] is True

    # Online, a passing fault is tried again a few times, then it stands.
    tries = []

    def flaky():
        tries.append(1)
        raise ConnectionError("503")

    with pytest.raises(ConnectionError):
        network_wait.keep_trying(flaky, "saving")
    assert len(tries) == 1 + len(network_wait.ONLINE_RETRY_DELAYS)

    # An error that is not the network is raised at once.
    with pytest.raises(ValueError):
        network_wait.keep_trying(lambda: (_ for _ in ()).throw(ValueError("bad")), "saving")


def test_keep_trying_does_not_wait_on_a_machine_without_the_bucket(net, monkeypatch):
    monkeypatch.setattr(network_wait, "_bucket_in_use", lambda: False)
    net.up = False
    with pytest.raises(ConnectionError):
        network_wait.keep_trying(net.check, "saving")


# ---------------------------------------------------------------- finding and fetching a video


def test_a_lookup_that_could_not_ask_is_not_a_missing_video_and_is_not_cached(bucket, net):
    net.up = False
    with pytest.raises(media_paths.MediaLookupError):
        media_paths.resolve_media("v1", platform="tiktok", strict=True)
    # Without strict it reads as missing, as before, but is not remembered ...
    assert media_paths.resolve_media("v1", platform="tiktok") is None
    net.up = True
    # ... so the next lookup finds the video.
    found = media_paths.resolve_media("v1", platform="tiktok", strict=True)
    assert found["blob_name"] == "media/tiktok/v1.mp4"
    # A video that is really not there is still None (and cached).
    assert media_paths.resolve_media("gone", platform="tiktok", strict=True) is None


def test_a_fetch_waits_out_the_outage_and_then_fetches(bucket, net):
    net.drop_for(0.3)
    path, cleanup = media_ahead.fetch("v2", "tiktok")
    with open(path, "rb") as handle:
        assert handle.read() == b"video v2"
    cleanup()
    assert media_ahead.fetch("gone", "tiktok") == (None, None)


def test_a_model_copy_does_not_wait_but_reports_the_video_unavailable(bucket, net):
    net.up = False
    with pytest.raises(media_ahead.MediaUnavailable):
        media_ahead.fetch("v2", "tiktok", wait=False)


def test_a_video_the_bucket_keeps_failing_on_is_unavailable_not_missing(bucket, net):
    bucket.broken.add("media/tiktok/v3.mp4")
    with pytest.raises(media_ahead.MediaUnavailable):
        media_ahead.fetch("v3", "tiktok")


def test_fetching_ahead_pauses_offline_and_fetches_the_same_video_after(bucket, net, tmp_path):
    seen = []

    def fetch(item_id, platform, dest):
        seen.append((item_id, net.up))
        if item_id == "v1" and len(seen) == 2:
            net.drop_for(0.3)
        return media_ahead.download(item_id, platform, dest)

    with media_ahead.Prefetcher(
        [f"v{i}" for i in range(4)], {}, str(tmp_path), workers=1, fetch=fetch
    ) as pf:
        deadline = time.time() + 5
        while pf.fetched < 4 and time.time() < deadline:
            time.sleep(0.02)
        assert pf.fetched == 4 and pf.missing == 0
    # v1 failed offline once and was fetched again once the connection was back.
    assert [i for i, _ in seen].count("v1") == 2


def test_the_local_model_marks_an_unfetchable_video_unavailable_not_missing(monkeypatch):
    from fyp.annotation.backends import qwen_local

    def unavailable(item_id, platform, wait=True):
        raise media_ahead.MediaUnavailable("offline")

    monkeypatch.setattr(media_ahead, "fetch", unavailable)
    monkeypatch.setattr(qwen_local.QwenLocalBackend, "_copies", lambda self: 1)
    row = qwen_local.QwenLocalBackend().annotate_one("v1", platform="tiktok")
    assert row["finish_reason"] == media_ahead.UNAVAILABLE_FINISH_REASON


# ---------------------------------------------------------------- one annotation batch


class _Model:
    """A local model that reads a fetched file (as the Qwen copies do)."""

    name = "fake_local"
    max_workers = 2
    accepts_media_path = True

    def __init__(self, net, drop_on=None, drop_seconds=0.0):
        self.net = net
        self.drop_on = drop_on
        self.drop_seconds = drop_seconds
        self.coded = []

    def effective_model_id(self):
        return "fake"

    def annotate_one(self, item_id, platform=None, media_path=None):
        if media_path is None:
            return {"item_id": item_id, "finish_reason": "DNF - media not found", "response": ""}
        time.sleep(0.05)
        self.coded.append(item_id)
        if item_id == self.drop_on:
            self.net.drop_for(self.drop_seconds)
        return {
            "item_id": item_id,
            "response": json.dumps({"video_story": "x"}),
            "finish_reason": "STOP",
            "error": "",
        }


@pytest.fixture
def batch(bucket, net, monkeypatch):
    """call_machine_threads with a fake model, a short deadline, and saves that need the network."""
    saved = []

    def save_json(**kw):
        net.check()
        saved.append(kw["filename"])

    monkeypatch.setattr(gemini_calls.data_io, "save_json", save_json)
    monkeypatch.setattr(
        gemini_calls.annotation_versioning, "ensure_active_version_registered", lambda: None
    )
    # A 0.3 s deadline per video: any outage below lasts longer than that.
    monkeypatch.setattr(gemini_calls, "LOCAL_PER_CALL_SECONDS", 0.2)
    monkeypatch.setattr(gemini_calls, "_gcf", lambda: {"max_retries": 0, "retry_base_delay": 0.0})

    def run(model, ids):
        monkeypatch.setattr("fyp.annotation.backends.active_backend_name", lambda: model.name)
        monkeypatch.setattr("fyp.annotation.backends.get_backend", lambda name: model)
        rows, _ = gemini_calls.call_machine_threads(
            interesting_videos=ids, platform_by_id=dict.fromkeys(ids, "tiktok")
        )
        return {r["item_id"]: r for r in rows.values()}

    run.saved = saved
    return run


def test_an_outage_mid_batch_is_waited_out_and_no_video_fails(batch, net):
    ids = [f"v{i}" for i in range(6)]
    model = _Model(net, drop_on="v1", drop_seconds=0.8)
    rows = batch(model, ids)
    # Every video was coded once the connection came back; none was marked
    # "media not found" or abandoned at its deadline while the fetch waited.
    assert sorted(rows) == ids
    assert {r["finish_reason"] for r in rows.values()} == {"STOP"}
    assert sorted(model.coded) == ids
    assert len(batch.saved) == 1


def test_a_batch_holds_its_results_until_they_can_be_saved(batch, net):
    ids = ["v0", "v1", "v2"]
    # The connection drops as the last video finishes, before the save.
    model = _Model(net, drop_on="v2", drop_seconds=0.4)
    rows = batch(model, ids)
    assert sorted(rows) == ids and len(batch.saved) == 1


def test_a_video_that_cannot_be_fetched_is_left_listed_but_a_missing_one_fails(batch, bucket, net):
    bucket.broken.add("media/tiktok/v1.mp4")
    rows = batch(_Model(net), ["v0", "v1", "gone"])
    # v1 has no row at all: it has not failed and is tried again later.
    assert "v1" not in rows
    assert rows["v0"]["finish_reason"] == "STOP"
    # A video that is not in the bucket still fails, as before.
    assert rows["gone"]["finish_reason"] == "DNF - media not found"


# ---------------------------------------------------------------- extracted fields


@pytest.fixture
def extracted(tmp_path, monkeypatch, net):
    folder = tmp_path / "extracted"
    folder.mkdir()
    monkeypatch.setitem(get_config()["paths"], "extracted", str(folder))
    raw = tmp_path / "raw"
    monkeypatch.setattr(store, "raw_place", lambda: ("disk", str(raw)))
    monkeypatch.setattr(network_wait, "_bucket_in_use", lambda: True)
    store._INDEX_CACHE.clear()
    yield folder
    store._INDEX_CACHE.clear()


def _rows(item_id):
    return [
        {
            "item_id": item_id,
            "source_platform": "tiktok",
            "field": "stills",
            "tool": "stills",
            "extraction_version": "e1",
            "ok": True,
            "count": 3,
        }
    ]


def test_extracted_rows_wait_out_an_outage_and_leave_no_copy_on_disk(extracted, net, monkeypatch):
    real = data_io.save_parquet

    def save_parquet(**kw):
        net.check()
        return real(**kw)

    monkeypatch.setattr(data_io, "save_parquet", save_parquet)
    net.drop_for(0.3)
    name = store.write_rows(_rows("v1"))
    assert name in store.list_shards()
    assert os.listdir(store.pending_folder()) == []


def test_extracted_rows_that_cannot_be_stored_wait_on_disk_and_go_up_later(
    extracted, net, monkeypatch
):
    real = data_io.save_parquet
    broken = {"on": True}

    def save_parquet(**kw):
        if broken["on"]:
            raise ConnectionError("503")
        return real(**kw)

    monkeypatch.setattr(data_io, "save_parquet", save_parquet)
    with pytest.raises(ConnectionError):
        store.write_rows(_rows("v1"))
    waiting = os.listdir(store.pending_folder())
    assert len(waiting) == 1 and store.list_shards() == []

    broken["on"] = False
    assert store.store_pending() == 1
    assert store.list_shards() == waiting and os.listdir(store.pending_folder()) == []
    stored = data_io.load_parquet_selective(
        storage_location="extracted", filename=waiting[0], columns=["item_id", "field", "ok"]
    )
    assert stored["item_id"].tolist() == ["v1"] and bool(stored["ok"].iloc[0])


def test_a_listing_that_fails_is_not_read_as_nothing_made(extracted, monkeypatch):
    fields = [{"name": "stills", "version": "e1"}]

    def failing_listdir(storage_location="cache", strict=False, **kw):
        if strict:
            raise ConnectionError("offline")
        return []

    monkeypatch.setattr(data_io, "listdir", failing_listdir)
    assert store.needs(["v1"], fields) == {"v1": ["stills"]}
    with pytest.raises(ConnectionError):
        store.needs(["v1"], fields, strict=True)


# ---------------------------------------------------------------- the backlog


@pytest.fixture
def local_backlog(tmp_path, monkeypatch):
    def _resolve(storage_location="cache", filename=""):
        return (os.path.join(tmp_path, filename), None, "local", None)

    monkeypatch.setattr(data_io, "resolve_paths", _resolve)
    return tmp_path


def _ids(n):
    return [f"70000000000000{i:05d}" for i in range(n)]


def test_a_claim_that_cannot_read_status_drops_nothing(local_backlog, monkeypatch):
    from web_interface.services import collection_enrichment as ce

    def unreadable(item_ids=None, strict=False):
        if strict:
            raise ConnectionError("offline")
        return None

    monkeypatch.setattr(ce, "load_status", unreadable)
    backlog.set_backlog(_ids(10))
    with pytest.raises(backlog.BacklogUnreadable):
        backlog.claim(5)
    assert backlog.load_backlog()["items"] == _ids(10)
    assert backlog.claimed_ids() == set()
    # Read loosely (the old way), the same outage reads as "nothing eligible".
    assert backlog.eligible_ids(_ids(3)) == []


def test_a_claim_that_cannot_read_the_backlog_says_so(local_backlog, monkeypatch):
    backlog.set_backlog(_ids(4))
    real = data_io.load_json_optional

    def offline(storage_location="cache", filename="", **kw):
        if filename == backlog.BACKLOG_FILENAME:
            raise ConnectionError("offline")
        return real(storage_location=storage_location, filename=filename, **kw)

    monkeypatch.setattr(data_io, "load_json_optional", offline)
    with pytest.raises(backlog.BacklogUnreadable):
        backlog.claim(2)


def test_the_worker_waits_out_an_outage_at_claim_and_at_the_chunks_end(
    local_backlog, net, monkeypatch
):
    monkeypatch.setattr(
        backlog, "eligible_ids", lambda ids=None, retry_ids=(), **_: list(ids or [])
    )
    monkeypatch.setattr(network_wait, "_bucket_in_use", lambda: True)
    backlog.set_backlog(_ids(6))
    real_claim, real_complete = backlog.claim, backlog.complete
    events = []

    def claim(n, **kw):
        if not events:
            events.append("claim offline")
            net.drop_for(0.2)
            raise backlog.BacklogUnreadable("could not read annotate_backlog.json")
        return real_claim(n, **kw)

    def complete(claim_id, ok_ids, fail_ids):
        if "complete offline" not in events:
            events.append("complete offline")
            net.drop_for(0.2)
            raise ConnectionError("offline")
        return real_complete(claim_id, ok_ids, fail_ids)

    monkeypatch.setattr(backlog, "claim", claim)
    monkeypatch.setattr(backlog, "complete", complete)
    slept = []
    out = worker.run(
        chunk=3, annotate=lambda ids: (ids, []), sleep=slept.append, log=lambda s: None
    )
    # Both outages were waited out: the run went on to the end, annotated
    # everything, and never idled as if the backlog were empty.
    assert events == ["claim offline", "complete offline"]
    assert out["ok"] == 6 and out["remaining"] == 0 and out["reason"] == "backlog empty"
    assert slept == []


def test_a_chunk_lost_to_an_outage_does_not_count_towards_stopping(local_backlog, net, monkeypatch):
    monkeypatch.setattr(
        backlog, "eligible_ids", lambda ids=None, retry_ids=(), **_: list(ids or [])
    )
    backlog.set_backlog(_ids(4))
    chunks = []

    def annotate(ids):
        chunks.append(list(ids))
        if len(chunks) <= worker.MAX_EMPTY_CHUNKS:
            # Every video in the chunk could not be fetched; the connection is down.
            net.up = False
            threading.Timer(0.1, lambda: setattr(net, "up", True)).start()
            return [], []
        return ids, []

    out = worker.run(chunk=4, annotate=annotate, log=lambda s: None)
    assert out["ok"] == 4 and out["reason"] == "backlog empty"
    assert len(chunks) == worker.MAX_EMPTY_CHUNKS + 1


# ---------------------------------------------------------------- the scraper and the model copies


def test_a_local_scrape_waits_out_any_outage_cloud_run_briefly(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    misc = get_config()["misc"]
    monkeypatch.delitem(misc, "scraper_offline_max_wait_seconds", raising=False)
    assert connectivity.offline_max_wait() is None
    monkeypatch.setitem(misc, "scraper_offline_max_wait_seconds", 0)
    assert connectivity.offline_max_wait() is None
    monkeypatch.setitem(misc, "scraper_offline_max_wait_seconds", 900)
    assert connectivity.offline_max_wait() == 900
    monkeypatch.delitem(misc, "scraper_offline_max_wait_seconds")
    monkeypatch.setenv("K_SERVICE", "fyp")
    assert connectivity.offline_max_wait() == 120


def test_a_gate_without_a_limit_waits_until_the_connection_returns(net):
    gate = connectivity.ConnectivityGate(hosts=("h",), max_wait=None, poll=0.02)
    net.drop_for(0.3)
    assert gate.check() == connectivity.RECOVERED
    assert not gate.gave_up and gate.offline_seconds >= 0.2


def test_model_copies_load_offline_when_their_models_are_on_disk(monkeypatch):
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setattr(qwen_copies, "_models_on_disk", lambda ids: True)
    assert qwen_copies._child_env("addr", "key", ["m/model"])["HF_HUB_OFFLINE"] == "1"
    monkeypatch.setattr(qwen_copies, "_models_on_disk", lambda ids: False)
    assert "HF_HUB_OFFLINE" not in qwen_copies._child_env("addr", "key", ["m/model"])


def test_a_model_missing_from_disk_is_not_loaded_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HOME", str(tmp_path))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    assert qwen_copies._models_on_disk(["m/not-downloaded"]) is False
    assert qwen_copies._models_on_disk([str(tmp_path)]) is True
