"""Extracted fields in the annotation pass: the store, the batch, the shared file, the tool process.

The tools themselves (torch and the models) are not run here: a stand-in
engine answers in their place. The real tools are checked against the vectors
of the December 2026 tests by hand (see the extraction engine's docstring).
"""

import json
import os
import shutil
import sys
import textwrap
import threading

import numpy as np
import pytest

from fyp.annotation import gemini_calls
from fyp.annotation.backends import media_ahead
from fyp.annotation.extraction import annotation_pass, engine, runner, spec, store
from fyp.core.fyp_config import get_config

FIELDS = [
    {
        "name": "stills",
        "tool": "stills",
        "interval_seconds": 4,
        "min_count": 2,
        "max_count": 4,
        "slideshow_image_seconds": 2,
        "height": 64,
        "jpeg_quality": 4,
    },
    {"name": "soundtrack", "tool": "soundtrack", "bitrate_kbps": 32},
    {"name": "picture_vector", "tool": "siglip2", "from": "stills", "model": "m/siglip"},
    {
        "name": "sound_vector",
        "tool": "clap",
        "model": "m/clap",
        "sample_rate": 48000,
        "window_seconds": 10,
        "max_seconds": 180,
    },
]


@pytest.fixture
def fields():
    contract = {"fields": [{"name": "video_story"}], spec.SECTION: [dict(f) for f in FIELDS]}
    return spec.extracted_fields(contract)


@pytest.fixture
def extracted_dir(tmp_path, monkeypatch):
    folder = tmp_path / "extracted"
    folder.mkdir()
    monkeypatch.setitem(get_config()["paths"], "extracted", str(folder))
    store._INDEX_CACHE.clear()
    yield folder
    store._INDEX_CACHE.clear()


class FakeEngine:
    """Answers like the tool process, without the models."""

    def __init__(self, fail_fields=(), raise_error=None):
        self.hello = {"hello": 1, "libraries": {"torch": "test"}}
        self.calls = []
        self.fail_fields = set(fail_fields)
        self.raise_error = raise_error
        self.restarts = 0

    def run(self, video, work_dir, fields):
        self.calls.append((video, [f["name"] for f in fields]))
        if self.raise_error is not None:
            raise self.raise_error
        made = {}
        for field in fields:
            name = field["name"]
            if name in self.fail_fields:
                made[name] = {"ok": False, "error": "broken on purpose", "seconds": 0.0}
                continue
            if field["tool"] == "stills":
                files = []
                for k in (1, 2):
                    path = os.path.join(work_dir, f"{k}.jpg")
                    with open(path, "wb") as handle:
                        handle.write(b"jpeg" * k)
                    files.append(path)
                made[name] = {"ok": True, "files": files, "count": 2, "seconds": 0.1}
            elif field["tool"] == "soundtrack":
                path = os.path.join(work_dir, "s.ogg")
                with open(path, "wb") as handle:
                    handle.write(b"ogg")
                made[name] = {"ok": True, "has_sound": True, "file": path, "seconds": 0.1}
            elif field["tool"] == "siglip2":
                each = np.eye(2, 4, dtype=np.float32)
                made[name] = {
                    "ok": True,
                    "vector": engine.encode_vector(each.mean(0)),
                    "per_still": engine.encode_vector(each),
                    "dim": 4,
                    "count": 2,
                    "seconds": 0.1,
                }
            else:
                made[name] = {
                    "ok": True,
                    "has_sound": True,
                    "vector": engine.encode_vector(np.ones(3, dtype=np.float32)),
                    "dim": 3,
                    "windows": 2,
                    "seconds": 0.1,
                }
        return {"duration": 12.0, "has_audio": True, "fields": made}


def _batch(fields, needs, eng):
    return annotation_pass.BatchExtraction(fields, needs, eng)


def test_a_batch_stores_rows_and_raw_material(fields, extracted_dir, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    names = [f["name"] for f in fields]
    batch = _batch(fields, {"111": names}, FakeEngine())
    batch.submit("111", "tiktok", str(video)).result()
    summary = batch.finish()
    assert summary["videos"] == 1 and summary["fields_made"] == 4 and summary["fields_failed"] == 0

    assert store.needs(["111", "222"], fields) == {"222": names}
    ids, matrix = store.load_vectors("picture_vector", fields[2]["version"])
    assert ids == ["111"] and matrix.shape == (1, 4)
    np.testing.assert_allclose(matrix[0], [0.5, 0.5, 0, 0], atol=1e-3)

    stills = store.raw_name("stills", "111", "tiktok", fields[0]["version"], "zip")
    assert (extracted_dir / stills).exists()
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(store.load_raw(stills))) as archive:
        assert sorted(archive.namelist()) == ["1.jpg", "2.jpg"]
    sound = store.raw_name("soundtrack", "111", "tiktok", fields[1]["version"], "ogg")
    assert store.load_raw(sound) == b"ogg"


def _stored_rows():
    import pandas as pd

    import fyp.core.data_io as data_io

    frames = [
        data_io.load_parquet_selective(
            storage_location=store.LOCATION,
            filename=name,
            columns=["item_id", "field", "ok", "raw_file", "raw_where", "raw_bytes"],
        )
        for name in store.list_shards()
    ]
    return pd.concat(frames, ignore_index=True).set_index("field")


def test_raw_material_goes_to_the_machines_raw_folder(fields, extracted_dir, tmp_path, monkeypatch):
    disk = tmp_path / "raw_disk"
    monkeypatch.setitem(get_config(), "extraction", {"raw_folder": str(disk)})
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    batch = _batch(fields, {"111": [f["name"] for f in fields]}, FakeEngine())
    batch.submit("111", "tiktok", str(video)).result()
    assert batch.finish()["fields_made"] == 4

    stills = store.raw_name("stills", "111", "tiktok", fields[0]["version"], "zip")
    assert (disk / stills).exists() and not (extracted_dir / stills).exists()
    rows = _stored_rows()
    assert rows.loc["stills", "raw_where"] == "disk" and rows.loc["stills", "raw_file"] == stills
    assert rows.loc["soundtrack", "raw_where"] == "disk"
    assert store.load_raw(stills, "disk")[:2] == b"PK"  # a zip
    assert store.load_raw(stills, "data") is None


def test_raw_material_is_never_put_in_the_bucket(monkeypatch, tmp_path):
    monkeypatch.setitem(get_config(), "extraction", {})
    monkeypatch.setitem(get_config()["data_io"], "use_gcs_for_data", True)
    assert store.raw_place() == ("", None)
    monkeypatch.setitem(get_config(), "extraction", {"raw_folder": str(tmp_path)})
    assert store.raw_place() == ("disk", str(tmp_path))
    monkeypatch.setitem(get_config()["data_io"], "use_gcs_for_data", False)
    monkeypatch.setitem(get_config(), "extraction", {})
    assert store.raw_place() == ("data", None)


def test_with_keep_raw_off_only_the_vectors_are_stored(
    fields, extracted_dir, tmp_path, monkeypatch
):
    monkeypatch.setitem(
        get_config(), "extraction", {"keep_raw": False, "raw_folder": str(tmp_path)}
    )
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    batch = _batch(fields, {"111": [f["name"] for f in fields]}, FakeEngine())
    batch.submit("111", "tiktok", str(video)).result()
    assert batch.finish()["fields_made"] == 4
    rows = _stored_rows()
    assert rows.loc["stills", "raw_file"] == "" and rows.loc["stills", "raw_where"] == ""
    assert bool(rows.loc["soundtrack", "ok"]) and rows.loc["soundtrack", "raw_file"] == ""
    assert not list(extracted_dir.glob("raw/**/*.zip")) and not list(tmp_path.glob("raw/**/*"))
    assert store.needs(["111"], fields) == {}
    assert len(store.load_vectors("picture_vector", fields[2]["version"])[0]) == 1


def test_only_needed_fields_are_kept_but_sources_are_made(fields, extracted_dir, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    eng = FakeEngine()
    batch = _batch(fields, {"111": ["picture_vector"]}, eng)
    batch.submit("111", None, str(video)).result()
    batch.finish()
    assert eng.calls[0][1] == ["stills", "picture_vector"]
    assert [r["field"] for r in batch.rows] == ["picture_vector"]


def test_a_failed_field_is_recorded_and_not_needed_again(fields, extracted_dir, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    batch = _batch(fields, {"111": [f["name"] for f in fields]}, FakeEngine({"sound_vector"}))
    batch.submit("111", None, str(video)).result()
    assert batch.finish()["fields_failed"] == 1
    assert store.needs(["111"], fields) == {}
    assert store.needs(["111"], fields, retry_failed=True) == {"111": ["sound_vector"]}


def test_missing_media_and_tool_failures_become_failed_rows(fields, extracted_dir):
    batch = _batch(fields, {"1": ["stills"], "2": ["stills"]}, FakeEngine())
    batch.submit("1", None, None).result()
    batch.engine = FakeEngine(raise_error=runner.EngineError("crashed"))
    batch.submit("2", None, "/nowhere.mp4").result()
    batch.finish()
    errors = {r["item_id"]: r["error"] for r in batch.rows}
    assert errors["1"] == "media not found"
    assert "the tools failed: crashed" in errors["2"]
    assert all(not r["ok"] for r in batch.rows)


def test_plan_is_none_when_extraction_is_off(monkeypatch):
    monkeypatch.setitem(get_config(), "extraction", {"enabled": False})
    assert annotation_pass.BatchExtraction.plan(["1"]) is None


def test_plan_is_none_when_the_tools_cannot_run(monkeypatch, extracted_dir, fields):
    monkeypatch.setitem(get_config(), "extraction", {"enabled": True})
    monkeypatch.setattr(spec, "extracted_fields", lambda contract=None: fields)

    class Broken:
        def ensure_started(self):
            raise runner.EngineUnavailable("torch missing")

    monkeypatch.setattr(runner, "get_engine", lambda: Broken())
    assert annotation_pass.BatchExtraction.plan(["1"]) is None


class _Backend:
    """A local backend that records the file it was given."""

    name = "fake_local"
    max_workers = 2
    accepts_media_path = True

    def __init__(self):
        self.seen = []

    def effective_model_id(self):
        return "fake"

    def annotate_one(self, item_id, platform=None, media_path=None):
        self.seen.append((item_id, media_path, os.path.exists(media_path or "")))
        return {
            "item_id": item_id,
            "response": json.dumps({"video_story": "x"}),
            "finish_reason": "STOP",
            "error": "",
        }


def test_the_pass_fetches_once_and_removes_the_file_after_both(monkeypatch, tmp_path):
    backend = _Backend()
    monkeypatch.setattr("fyp.annotation.backends.active_backend_name", lambda: "fake_local")
    monkeypatch.setattr("fyp.annotation.backends.get_backend", lambda name: backend)
    monkeypatch.setattr(
        gemini_calls.annotation_versioning, "ensure_active_version_registered", lambda: None
    )
    monkeypatch.setattr(gemini_calls.data_io, "save_json", lambda **kw: None)
    fetched = []

    def fake_fetch(item_id, platform):
        path = tmp_path / f"{item_id}.mp4"
        path.write_bytes(b"mp4")
        fetched.append(item_id)
        return str(path), lambda: path.unlink()

    monkeypatch.setattr(media_ahead, "fetch", fake_fetch)

    class Extraction:
        def __init__(self):
            self.lock = threading.Lock()
            self.seen = []

        def fields_for(self, item_id):
            return ["stills"] if item_id in ("a", "c") else []

        def submit(self, item_id, platform, path):
            from concurrent.futures import Future

            with self.lock:
                self.seen.append((item_id, path, os.path.exists(path)))
            done = Future()
            done.set_result(None)
            return done

    extraction = Extraction()
    rows, _ = gemini_calls.call_machine_threads(
        interesting_videos=["a", "b", "c"],
        extraction=extraction,
        code_ids={"a", "b"},
    )
    # a: both parts from one fetched file; b: coded only, its file fetched
    # here too (so a dropped connection is waited out in this process, not in
    # a model copy); c: extracted only, no coded row.
    assert sorted(fetched) == ["a", "b", "c"]
    assert sorted(r["item_id"] for r in rows.values()) == ["a", "b"]
    by_id = {s[0]: s for s in backend.seen}
    assert by_id["a"][1] == str(tmp_path / "a.mp4") and by_id["a"][2]
    assert by_id["b"][1] == str(tmp_path / "b.mp4") and by_id["b"][2]
    assert {s[0] for s in extraction.seen} == {"a", "c"}
    assert not any((tmp_path / f"{i}.mp4").exists() for i in "abc")


_FAKE_ENGINE = textwrap.dedent(
    """
    import json, os, sys, time
    out = os.fdopen(os.dup(1), "w", buffering=1)
    libs = {"numpy": "1", "torch": "2", "transformers": "3", "PIL": "4", "ffmpeg": "5"}
    if os.environ.get("FAKE_MISSING"):
        libs["torch"] = "missing (ImportError)"
    out.write(json.dumps({"hello": 1, "pid": os.getpid(), "libraries": libs}) + "\\n")
    for line in sys.stdin:
        req = json.loads(line)
        if req.get("stop"):
            break
        if req["video"] == "crash":
            os._exit(3)
        if req["video"] == "hang":
            time.sleep(30)
        if req["video"] == "bad":
            out.write(json.dumps({"id": req["id"], "ok": False, "error": "no length"}) + "\\n")
            continue
        out.write(json.dumps({"id": req["id"], "ok": True, "result": {"fields": {}, "n": req["video"]}}) + "\\n")
    """
)


@pytest.fixture
def fake_engine_path(tmp_path, monkeypatch):
    path = tmp_path / "fake_engine.py"
    path.write_text(_FAKE_ENGINE)
    monkeypatch.setattr(runner, "ENGINE_PATH", str(path))
    return path


def test_the_tool_process_restarts_after_a_crash_or_a_stuck_video(fake_engine_path, tmp_path):
    eng = runner.Engine(python=sys.executable, item_timeout=2, log_path=str(tmp_path / "e.log"))
    try:
        assert eng.run("one", str(tmp_path), [])["n"] == "one"
        with pytest.raises(runner.EngineError):
            eng.run("crash", str(tmp_path), [])
        assert eng.run("two", str(tmp_path), [])["n"] == "two"
        with pytest.raises(runner.EngineError):
            eng.run("hang", str(tmp_path), [])
        assert eng.run("three", str(tmp_path), [])["n"] == "three"
        assert eng.restarts == 0  # killed processes are replaced on the next request
        with pytest.raises(ValueError, match="no length"):
            eng.run("bad", str(tmp_path), [])
        assert eng.run("four", str(tmp_path), [])["n"] == "four"
    finally:
        eng.stop()


def test_missing_libraries_make_the_tools_unavailable(fake_engine_path, tmp_path):
    eng = runner.Engine(
        python=sys.executable, env={"FAKE_MISSING": "1"}, log_path=str(tmp_path / "e.log")
    )
    with pytest.raises(runner.EngineUnavailable, match="torch"):
        eng.ensure_started()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_engine_cuts_stills_and_soundtrack_from_a_real_video(tmp_path):
    video = tmp_path / "v.mp4"
    import subprocess

    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
            "-f", "lavfi", "-i", "sine=duration=4", "-shortest", "-pix_fmt", "yuv420p", str(video),
        ],
        check=True,
    )  # fmt: skip
    info = engine.probe(str(video))
    assert info["has_audio"] and info["has_video"] and 3.5 < info["duration"] < 4.5
    assert info["fps"] == pytest.approx(10)
    times = engine.still_times(info["duration"], info["fps"], 1, 4, 32, 2)
    files = engine.cut_stills(str(video), str(tmp_path / "st"), times, 64, 4)
    assert [os.path.basename(f) for f in files] == ["1.jpg", "2.jpg", "3.jpg", "4.jpg"]
    engine.encode_soundtrack(str(video), str(tmp_path / "s.ogg"), 32)
    assert (tmp_path / "s.ogg").stat().st_size > 100
    samples = engine.decode_sound(str(video), 48000, 2)
    assert abs(len(samples) - 96000) < 2000

    fields = [
        {
            "name": "stills",
            "tool": "stills",
            "settings": {
                "interval_seconds": 1,
                "min_count": 4,
                "max_count": 32,
                "slideshow_image_seconds": 2,
                "height": 64,
                "jpeg_quality": 4,
            },
        },
        {"name": "soundtrack", "tool": "soundtrack", "settings": {"bitrate_kbps": 32}},
    ]
    result = engine.run_item(str(video), str(tmp_path / "w"), fields, engine.Tools("cpu"))
    assert result["fields"]["stills"]["count"] == 4
    assert result["fields"]["soundtrack"]["has_sound"] is True


@pytest.mark.parametrize(
    ("duration", "fps", "expected"),
    [
        (2.0, 30.0, 8),  # very short: the floor of 8
        (30.0, 30.0, 8),  # 7.5 rounds to 8
        (60.0, 30.0, 15),  # one every 4 seconds
        (600.0, 30.0, 32),  # long: at most 32
        (2.0, 1.0, 1),  # a slideshow of one image
        (22.0, 1.0, 11),  # a slideshow of 11 images: one each
        (80.0, 1.0, 32),  # a slideshow of 40 images: 32 of them
    ],
)
def test_still_times_follow_the_length_and_the_slideshow_images(duration, fps, expected):
    times = engine.still_times(duration, fps, 4, 8, 32, 2)
    assert len(times) == expected
    assert all(0 < t < duration for t in times) and times == sorted(times)
    if fps == 1.0:
        images = [int(t // 2) for t in times]
        assert len(set(images)) == len(images)  # never the same image twice
    else:
        share = duration / expected
        assert times[0] == pytest.approx(share / 2) and times[-1] == pytest.approx(
            duration - share / 2
        )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_every_still_is_cut_even_where_the_video_ends(tmp_path):
    # Revision 1 cut the stills in one pass and lost the last one to ffmpeg's
    # rounding of the video's end for lengths like this one.
    import subprocess

    video = tmp_path / "v.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=8.1:size=96x64:rate=30",
         "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )  # fmt: skip
    info = engine.probe(str(video))
    times = engine.still_times(info["duration"], info["fps"], 4, 8, 32, 2)
    files = engine.cut_stills(str(video), str(tmp_path / "st"), times, 64, 4)
    assert len(files) == 8


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_file_that_ends_early_gives_the_stills_before_the_end(tmp_path):
    import subprocess

    whole = tmp_path / "whole.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=40:size=96x64:rate=10",
         "-g", "10", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(whole)],
        check=True,
    )  # fmt: skip
    short = tmp_path / "short.mp4"
    data = whole.read_bytes()
    short.write_bytes(data[: len(data) // 2])  # the file says 40 s but holds about 20
    info = engine.probe(str(short))
    assert info["duration"] == pytest.approx(40, abs=0.5)
    times = engine.still_times(info["duration"], info["fps"], 4, 8, 32, 2)
    assert len(times) == 10
    files = engine.cut_stills(str(short), str(tmp_path / "st"), times, 64, 4)
    names = [os.path.basename(f) for f in files]
    assert 2 <= len(files) < 10
    assert names == [f"{k + 1}.jpg" for k in range(len(files))]  # the earliest ones


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_slideshow_gets_one_still_from_each_image(tmp_path):
    import subprocess

    from PIL import Image

    video = tmp_path / "slides.mp4"
    colours = ["red", "lime", "blue"]
    command = ["ffmpeg", "-v", "error"]
    for colour in colours:
        command += ["-f", "lavfi", "-i", f"color=c={colour}:s=64x64:d=2:r=1"]
    command += ["-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0", "-r", "1", "-pix_fmt", "yuv420p",
                str(video)]  # fmt: skip
    subprocess.run(command, check=True)
    info = engine.probe(str(video))
    assert engine.is_slideshow(info["fps"])
    times = engine.still_times(info["duration"], info["fps"], 4, 8, 32, 2)
    files = engine.cut_stills(str(video), str(tmp_path / "st"), times, 64, 4)
    assert len(files) == 3
    seen = []
    for path in files:
        with Image.open(path) as image:
            r, g, b = image.convert("RGB").resize((1, 1)).getpixel((0, 0))
        seen.append(max(("red", r), ("lime", g), ("blue", b), key=lambda x: x[1])[0])
    assert seen == colours


def test_vectors_survive_the_trip_through_text():
    values = np.arange(12, dtype=np.float32).reshape(3, 4) / 7
    again = engine.decode_vector(engine.encode_vector(values), 4)
    np.testing.assert_array_equal(again, values)


def _status():
    import pandas as pd

    return pd.DataFrame(
        {
            "scraped_ok": [True, True, True, True, False],
            "video_downloaded": [True, True, True, True, True],
            "annotated_ok": [False, True, True, False, False],
            "annotated_fail": [False, False, False, True, False],
        },
        index=pd.Index(["new", "coded", "coded_done", "gave_up", "unscraped"], name="item_id"),
    )


def test_backlog_lists_coded_videos_that_lack_extracted_fields(monkeypatch, fields):
    from web_interface.services import annotation_backlog as backlog
    from web_interface.services import collection_enrichment as ce

    monkeypatch.setattr(ce, "load_status", lambda ids=None, **_: _status())
    monkeypatch.setattr(backlog, "done_ids", lambda **_: {"ok": set(), "fail": set()})
    monkeypatch.setattr(spec, "extracted_fields", lambda contract=None: fields)
    lacking = {
        "new": ["stills"],
        "coded": ["stills"],
        "gave_up": ["stills"],
        "unscraped": ["stills"],
    }
    monkeypatch.setattr(
        store,
        "needs",
        lambda ids, f, retry_failed=False, **_: {i: lacking[i] for i in ids if i in lacking},
    )
    candidates = ["new", "coded", "coded_done", "gave_up", "unscraped"]

    monkeypatch.setattr(annotation_pass, "enabled", lambda: False)
    assert backlog.eligible_ids(candidates) == ["new"]

    monkeypatch.setattr(annotation_pass, "enabled", lambda: True)
    assert backlog.eligible_ids(candidates) == ["new", "coded", "gave_up"]


def test_only_unsettled_videos_are_coded_again(monkeypatch):
    from web_interface.services import annotation_backlog as backlog
    from web_interface.services import collection_enrichment as ce

    monkeypatch.setattr(ce, "load_status", lambda ids=None, **_: _status())
    monkeypatch.setattr(backlog, "done_ids", lambda **_: {"ok": {"w_ok"}, "fail": {"w_fail"}})
    monkeypatch.setattr(backlog, "load_backlog", lambda **_: {"retry": []})
    ids = ["new", "coded", "gave_up", "w_ok", "w_fail"]
    assert backlog.needing_coding(ids) == {"new"}
    monkeypatch.setattr(backlog, "load_backlog", lambda **_: {"retry": ["gave_up", "w_fail"]})
    assert backlog.needing_coding(ids) == {"new", "gave_up", "w_fail"}


# -- sent raw material (the cloud extraction job sends it; the Mac collects it) ---------------


def test_sending_wins_over_a_raw_folder(monkeypatch, tmp_path):
    monkeypatch.setitem(get_config(), "extraction", {"send_raw": True, "raw_folder": str(tmp_path)})
    assert store.raw_place() == ("sent", None)
    monkeypatch.setitem(get_config(), "extraction", {"send_raw": True, "keep_raw": False})
    assert store.raw_place() == ("", None)


def test_sent_raw_material_waits_until_the_keeping_machine_collects_it(
    fields, extracted_dir, tmp_path, monkeypatch
):
    # The sending machine: rows say "sent", the files wait under sent/.
    monkeypatch.setitem(get_config(), "extraction", {"send_raw": True})
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    batch = _batch(fields, {"111": [f["name"] for f in fields]}, FakeEngine())
    batch.submit("111", "tiktok", str(video)).result()
    assert batch.finish()["fields_made"] == 4
    rows = _stored_rows()
    stills = store.raw_name("stills", "111", "tiktok", fields[0]["version"], "zip")
    sound = store.raw_name("soundtrack", "111", "tiktok", fields[1]["version"], "ogg")
    assert rows.loc["stills", "raw_where"] == "sent" and rows.loc["stills", "raw_file"] == stills
    assert rows.loc["soundtrack", "raw_where"] == "sent"
    assert (extracted_dir / store.SENT_FOLDER / stills).exists()
    assert not (extracted_dir / stills).exists()
    assert store.load_raw(sound, "sent") == b"ogg"  # read from where it waits

    # A machine that does not collect leaves them alone.
    disk = tmp_path / "raw_disk"
    monkeypatch.setitem(get_config(), "extraction", {"raw_folder": str(disk)})
    assert store.collect_sent()["moved"] == 0
    assert (extracted_dir / store.SENT_FOLDER / stills).exists()

    # The keeping machine collects them into its raw folder, one call at a time.
    monkeypatch.setitem(get_config(), "extraction", {"raw_folder": str(disk), "collect_sent": True})
    first = store.collect_sent(limit=1)
    assert first["moved"] == 1 and first["more"] is True
    rest = store.collect_sent()
    assert rest["moved"] == 1 and rest["failed"] == 0 and rest["more"] is False
    assert (disk / stills).exists() and (disk / sound).read_bytes() == b"ogg"
    assert not list((extracted_dir / store.SENT_FOLDER).rglob("*.*"))
    assert not list(disk.rglob("*.part"))
    assert store.load_raw(sound, "sent") == b"ogg"  # now read from the raw folder
    assert store.collect_sent()["moved"] == 0


# -- the cloud extraction job ----------------------------------------------------------------


def test_the_job_splits_the_videos_into_shares_that_never_overlap():
    from web_interface.workers import extraction_job

    ids = [str(n) for n in range(1000)]
    shares = [extraction_job.share(ids, k, 7) for k in range(7)]
    assert sorted(i for s in shares for i in s) == sorted(ids)
    assert all(len(s) > 100 for s in shares)  # roughly even
    assert extraction_job.share(ids, 3, 7) == shares[3]  # the same split every time
    assert extraction_job.share(ids, 0, 1) == ids


@pytest.fixture
def job_setup(fields, extracted_dir, tmp_path, monkeypatch):
    """The job with the stand-in tools, sending its raw material."""
    monkeypatch.setitem(get_config(), "extraction", {"enabled": True, "send_raw": True})
    monkeypatch.setattr(spec, "extracted_fields", lambda contract=None: fields)
    eng = FakeEngine()
    eng.ensure_started = lambda: None
    monkeypatch.setattr(runner, "get_engine", lambda: eng)
    fetched, removed = [], []

    def fetch(item_id, platform):
        path = tmp_path / f"{item_id}.mp4"
        path.write_bytes(b"mp4")
        fetched.append((item_id, platform))
        return str(path), lambda: removed.append(item_id)

    return {"fetch": fetched, "removed": removed, "fetcher": fetch, "fields": fields}


def test_the_job_makes_the_fields_and_stores_rows_every_chunk(job_setup):
    from web_interface.workers import extraction_job

    lines = []
    out = extraction_job.run(
        ["3", "2", "1"],
        chunk=2,
        log=lines.append,
        fetch=job_setup["fetcher"],
        platforms=lambda ids: dict.fromkeys(ids, "tiktok"),
    )
    assert out["videos"] == 3 and out["fields_made"] == 12 and out["files"] == 2
    assert out["reason"] == "done"
    assert [line["done"] for line in lines] == [2, 3]
    assert job_setup["fetch"] == [("3", "tiktok"), ("2", "tiktok"), ("1", "tiktok")]
    assert job_setup["removed"] == ["3", "2", "1"]  # every file removed after use
    assert store.needs(["1", "2", "3"], job_setup["fields"]) == {}
    assert extraction_job.work_list(["1", "2", "3", "4"]) == ["4"]


def test_a_stopped_job_keeps_what_it_made_and_carries_on_next_time(job_setup):
    from web_interface.workers import extraction_job

    asked = {"stop": False}

    def fetch(item_id, platform):
        asked["stop"] = True  # stop asked while the first video is being made
        return job_setup["fetcher"](item_id, platform)

    out = extraction_job.run(
        ["3", "2", "1"],
        chunk=10,
        stop_requested=lambda: asked["stop"],
        fetch=fetch,
        platforms=lambda ids: {},
        log=lambda line: None,
    )
    assert out["reason"] == "stopped by request" and out["videos"] == 1
    assert extraction_job.work_list(["1", "2", "3"]) == ["2", "1"]
    out = extraction_job.run(
        ["2", "1"], fetch=job_setup["fetcher"], platforms=lambda ids: {}, log=lambda line: None
    )
    assert out["videos"] == 2 and extraction_job.work_list(["1", "2", "3"]) == []


def test_the_annotator_collects_until_nothing_is_waiting(monkeypatch):
    from web_interface.workers import backlog_annotator

    rounds = iter(
        [
            {"moved": 1000, "failed": 0, "bytes": 5, "more": True},
            {"moved": 10, "failed": 1, "bytes": 1, "more": False},
        ]
    )
    monkeypatch.setattr(store, "collect_sent", lambda: next(rounds))
    lines = []
    out = backlog_annotator.collect_until_empty(log=lines.append)
    assert out == {"moved": 1010, "failed": 1, "bytes": 6} and len(lines) == 2

    monkeypatch.setitem(get_config(), "extraction", {"collect_sent": True})  # no raw folder
    assert backlog_annotator.start_collecting(lambda: True) is None
