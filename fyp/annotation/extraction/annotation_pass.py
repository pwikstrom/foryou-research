"""The extracted fields of one annotation batch, made inside the annotation pass.

The annotation of a batch (``gemini_calls.call_machine_threads``) asks this
module which extracted fields each video still needs. For a video that needs
any, the pass gets the video file once (fetched ahead, or downloaded), hands it
to the tool process and, at the same time, to a local model that codes from a
file; Gemini reads the video from the bucket itself, so for it the file serves
the tools only. When both are done the file is removed. At the end of the batch
the rows are stored in one new file (:mod:`.store`).

A failed extraction never fails the coding, nor the reverse: each is recorded
on its own. When the tools cannot run on this machine at all (a library is
missing), nothing is recorded for the batch, so its videos still need their
extracted fields and are taken up again once the tools work. Nor is anything
recorded for a video whose file could not be fetched (the connection dropped):
it is not a failure, and the video is taken up again later.
"""

import os
import shutil
import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor

from fyp.annotation.extraction import runner, spec, store
from fyp.core import network_wait
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)


def enabled() -> bool:
    """Whether this machine makes extracted fields (``[extraction] enabled``)."""
    try:
        return bool(runner.extraction_cf()["enabled"])
    except Exception:
        return False


VECTOR_KINDS = ("picture_vector", "sound_vector")


def remake_vectors(item_id, platform: str | None = None) -> dict:
    """Make one video's picture and sound vectors again, storing nothing.

    For the weekly drift check (``web_interface/services/backlog_drift.py``):
    the video is fetched as in the annotation pass and removed afterwards.

    Returns:
        ``{field name: {"version", "ok", "error", "vector"}}`` for the
        contract's vector fields; ``vector`` is a list of floats, or None.
    """
    from fyp.annotation.backends import media_ahead
    from fyp.annotation.extraction.engine import decode_vector

    fields = spec.extracted_fields()
    by_name = {f["name"]: f for f in fields}
    wanted = [f["name"] for f in fields if f["makes"] in VECTOR_KINDS]
    if not wanted:
        return {}

    def _failed(error: str) -> dict:
        return {
            n: {"version": by_name[n]["version"], "ok": False, "error": error, "vector": None}
            for n in wanted
        }

    try:
        path, cleanup = media_ahead.fetch(str(item_id), platform)
    except media_ahead.MediaUnavailable as exc:
        return _failed(f"media could not be fetched: {exc}"[:300])
    if path is None:
        return _failed("media not found")
    work_dir = tempfile.mkdtemp(prefix="fyp_drift_")
    payload = [
        {k: f[k] for k in ("name", "tool", "from", "settings", "version")}
        for f in spec.with_sources(fields, wanted)
    ]
    try:
        result = runner.get_engine().run(os.path.abspath(path), work_dir, payload)
    except Exception as exc:
        return _failed(f"{type(exc).__name__}: {exc}"[:300])
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if cleanup is not None:
            cleanup()
    out = {}
    for name in wanted:
        made = result["fields"].get(name) or {}
        vector = None
        if made.get("ok") and made.get("vector"):
            vector = [float(v) for v in decode_vector(made["vector"], made["dim"])]
        out[name] = {
            "version": by_name[name]["version"],
            "ok": bool(made.get("ok")),
            "error": made.get("error") or "",
            "vector": vector,
        }
    return out


class BatchExtraction:
    """What one batch's videos still need, the work in flight, and its rows.

    Args:
        fields: The contract's extracted fields (``spec.extracted_fields``).
        needs: ``{item_id: [field names]}``, the videos that need any.
        engine: The tool process (:class:`runner.Engine`).
        workers: How many videos may wait on the tools at once.
    """

    def __init__(self, fields: list[dict], needs: dict, engine, workers: int = 2):
        self.fields = fields
        self.needs = {str(k): list(v) for k, v in needs.items()}
        self.engine = engine
        self.rows: list[dict] = []
        self.done: set[str] = set()
        self.stored_file: str | None = None
        # Whether the batch's rows are stored (set by finish).
        self.saved = False
        self._by_name = {f["name"]: f for f in fields}
        # Whether this machine keeps the stills and soundtrack (store.raw_place).
        self.keep_raw = bool(store.raw_place()[0])
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="extract")

    @classmethod
    def plan(cls, item_ids, workers: int = 2) -> "BatchExtraction | None":
        """The batch's extraction, or None when there is nothing to make.

        None when extraction is off on this machine, the contract declares no
        extracted fields, every video already has them, or the tools cannot run
        here (logged; the coding goes on without them).
        """
        if not enabled():
            return None
        try:
            fields = spec.extracted_fields()
        except Exception as exc:
            logger.warning(f"[extraction] the contract's extracted fields are invalid: {exc}")
            return None
        if not fields:
            return None
        # Rows an earlier batch could not store go first, so they count below.
        store.store_pending()
        # A listing that fails is not "nothing made yet": wait for the connection.
        needs = network_wait.keep_trying(
            lambda: store.needs(item_ids, fields, strict=True),
            what="reading which extracted fields are made",
        )
        if not needs:
            return None
        engine = runner.get_engine()
        try:
            engine.ensure_started()
        except Exception as exc:
            logger.warning(f"[extraction] the tools cannot run, skipped for this batch: {exc}")
            return None
        return cls(fields, needs, engine, workers=workers)

    def fields_for(self, item_id) -> list[str]:
        """The extracted fields this video still needs (empty = none)."""
        return self.needs.get(str(item_id), [])

    def submit(self, item_id, platform: str | None, video_path: str | None) -> Future:
        """Start making one video's fields from its file; the future ends when stored."""
        return self._pool.submit(self._extract, str(item_id), platform, video_path)

    # -- one video ---------------------------------------------------------------

    def _row(self, item_id: str, platform: str | None, field: dict, **values) -> dict:
        return {
            "item_id": item_id,
            "source_platform": platform or "",
            "field": field["name"],
            "tool": field["tool"],
            "extraction_version": field["version"],
            "libraries": (self.engine.hello or {}).get("libraries", {}),
            **values,
        }

    def _failed(self, item_id: str, platform: str | None, error: str) -> list[dict]:
        return [
            self._row(item_id, platform, self._by_name[name], ok=False, error=error)
            for name in self.fields_for(item_id)
        ]

    def _extract(self, item_id: str, platform: str | None, video_path: str | None) -> None:
        if not video_path:
            rows = self._failed(item_id, platform, "media not found")
        else:
            work_dir = tempfile.mkdtemp(prefix="fyp_extract_")
            try:
                rows = self._made(item_id, platform, video_path, work_dir)
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
        with self._lock:
            self.rows.extend(rows)
            self.done.add(item_id)

    def _made(self, item_id: str, platform: str | None, video: str, work_dir: str) -> list[dict]:
        wanted = self.fields_for(item_id)
        todo = spec.with_sources(self.fields, wanted)
        payload = [{k: f[k] for k in ("name", "tool", "from", "settings", "version")} for f in todo]
        try:
            result = self.engine.run(os.path.abspath(video), work_dir, payload)
        except runner.EngineError as exc:
            return self._failed(item_id, platform, f"the tools failed: {exc}"[:500])
        except Exception as exc:
            return self._failed(item_id, platform, f"{type(exc).__name__}: {exc}"[:500])

        rows = []
        for name in wanted:
            field = self._by_name[name]
            made = result["fields"].get(name) or {"ok": False, "error": "not made"}
            base = {"seconds": made.get("seconds"), "duration": result.get("duration")}
            if not made.get("ok"):
                rows.append(
                    self._row(item_id, platform, field, ok=False, error=made.get("error"), **base)
                )
                continue
            try:
                values = self._keep(item_id, platform, field, made)
            except Exception as exc:
                rows.append(
                    self._row(
                        item_id,
                        platform,
                        field,
                        ok=False,
                        error=f"could not store it: {type(exc).__name__}: {exc}"[:500],
                        **base,
                    )
                )
                continue
            rows.append(self._row(item_id, platform, field, ok=True, error="", **base, **values))
        return rows

    def _keep(self, item_id: str, platform: str | None, field: dict, made: dict) -> dict:
        """Store a made field's raw material; returns the row's values."""
        from fyp.annotation.extraction.engine import decode_vector

        makes = field["makes"]
        if makes == "stills":
            kept = {}
            if self.keep_raw:
                name = store.raw_name(field["name"], item_id, platform, field["version"], "zip")
                kept = self._kept(name, store.zip_files(made["files"]))
            return {**kept, "count": made["count"]}
        if makes == "soundtrack":
            if not made.get("has_sound"):
                return {"has_sound": False}
            kept = {}
            if self.keep_raw:
                name = store.raw_name(field["name"], item_id, platform, field["version"], "ogg")
                with open(made["file"], "rb") as handle:
                    kept = self._kept(name, handle.read())
            return {"has_sound": True, **kept}
        if makes == "picture_vector":
            dim = made["dim"]
            return {
                "vector": decode_vector(made["vector"], dim),
                "per_still": decode_vector(made["per_still"], dim),
                "count": made["count"],
            }
        if makes == "sound_vector":
            if not made.get("has_sound") or not made.get("vector"):
                return {"has_sound": False}
            return {
                "has_sound": True,
                "vector": decode_vector(made["vector"], made["dim"]),
                "count": made.get("windows"),
            }
        raise ValueError(f"nothing known about keeping '{makes}'")

    @staticmethod
    def _kept(name: str, data: bytes) -> dict:
        where, size = store.save_raw(name, data)
        if not where:
            return {}
        return {"raw_file": name, "raw_where": where, "raw_bytes": size}

    # -- end of the batch ----------------------------------------------------------

    def finish(self) -> dict:
        """Wait for work in flight, store the rows, and summarise the batch.

        Storing waits out a dropped connection. When it keeps failing the rows
        wait on this machine's disk (``store.store_pending`` stores them at
        the next batch) and :attr:`saved` stays False.
        """
        self._pool.shutdown(wait=True)
        with self._lock:
            rows = list(self.rows)
        try:
            self.stored_file = store.write_rows(rows)
            self.saved = True
        except Exception as exc:
            logger.error(
                f"[extraction] could not store {len(rows)} rows (kept on this disk "
                f"if they could be written there): {exc!r}"
            )
            self.stored_file = None
        ok = sum(1 for r in rows if r.get("ok"))
        summary = {
            "videos": len(self.done),
            "fields_made": ok,
            "fields_failed": len(rows) - ok,
            "file": self.stored_file,
            "tool_restarts": getattr(self.engine, "restarts", 0),
        }
        logger.info(f"[extraction] {summary}")
        return summary
