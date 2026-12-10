"""Fetching videos ahead of a local model.

A local annotator downloads each video from the bucket just before the model
reads it, so the model waits for every download. A run that knows which videos
come next (the backlog annotator on a second machine) can fetch them ahead into
a folder with :class:`Prefetcher`; the backend then takes each video from that
folder with :func:`take`, and downloads it itself when it is not there (yet).

The folder is named by the ``FYP_MEDIA_AHEAD_DIR`` environment variable, so the
model copies, which run in their own processes, find it too. Without it,
nothing changes: every video is downloaded when it is needed, as before.

A video taken from the folder is renamed first, so two takers can never share
one file, and removed once it has been read. The prefetcher removes whatever is
left of its videos when it stops, so the folder does not grow.

A video that is not in the bucket is told apart from one that could not be
fetched (the connection dropped, or the bucket failed to answer): the first
gives ``(None, None)``, the second :class:`MediaUnavailable`, after
:func:`fetch` has waited out the outage and tried again. A video that could
not be fetched has not failed; it is tried again later.
"""

import os
import re
import tempfile
import threading

from fyp.core import network_wait
from fyp.core.fyp_config import get_config
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

MEDIA_AHEAD_ENV = "FYP_MEDIA_AHEAD_DIR"
# Videos waiting in the folder at most; the prefetcher pauses beyond this.
DEFAULT_AHEAD = 16
DEFAULT_WORKERS = 3
_PART = ".part"
_TAKEN = ".taken-"
# The finish reason of an annotation row whose video could not be fetched. Such
# a row is not a failure: the annotation pass leaves the video listed.
UNAVAILABLE_FINISH_REASON = "DNF - media unavailable"


class MediaUnavailable(RuntimeError):
    """A video could not be fetched: the bucket was not reached, or the download broke.

    Not the same as a video that is not in the bucket. The video has not
    failed and should be tried again later.
    """


def _not_found(exc: BaseException) -> bool:
    try:
        from google.api_core import exceptions as gexc
    except ImportError:
        return False
    return isinstance(exc, gexc.NotFound)


def _lookup(item_id: str, platform: str | None):
    from fyp.core import media_paths

    try:
        return media_paths.resolve_media(str(item_id), platform=platform, strict=True)
    except media_paths.MediaLookupError as exc:
        raise MediaUnavailable(str(exc)) from exc


def folder() -> str | None:
    """The folder videos are fetched ahead into, or None when it is not in use."""
    return os.environ.get(MEDIA_AHEAD_ENV) or None


def _file_name(item_id: str, platform: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{platform or 'default'}__{item_id}") + ".mp4"


def path_for(directory: str, item_id: str, platform: str | None) -> str:
    """Where a video fetched ahead is put."""
    return os.path.join(directory, _file_name(str(item_id), platform))


def download(item_id: str, platform: str | None, dest: str) -> bool:
    """Download one video from the bucket to ``dest``.

    Returns:
        True when the file was written; False when the video is not in the
        bucket (or is a local file, which needs no download).

    Raises:
        MediaUnavailable: When the bucket could not be asked, or the download
            broke off (nothing is left at ``dest``).
    """
    resolved = _lookup(item_id, platform)
    if resolved is None or resolved["kind"] != "gcs":
        return False
    bucket = get_config()["data_io"].get("bucket")
    if bucket is None:
        return False
    try:
        bucket.blob(resolved["blob_name"]).download_to_filename(dest)
        return True
    except Exception as exc:
        if os.path.exists(dest):
            os.unlink(dest)
        if _not_found(exc):
            return False  # removed since it was looked up
        raise MediaUnavailable(f"download of {resolved['blob_name']} failed: {exc!r}") from exc


def take(item_id: str, platform: str | None):
    """A video fetched ahead, made this caller's own.

    Returns:
        ``(path, cleanup)``, where ``cleanup`` removes the file once it has
        been read, or ``(None, None)`` when the video is not waiting (no folder
        in use, not fetched yet, or not in the bucket).
    """
    directory = folder()
    if not directory:
        return None, None
    ready = path_for(directory, item_id, platform)
    mine = f"{ready}{_TAKEN}{os.getpid()}-{threading.get_ident()}.mp4"
    try:
        os.replace(ready, mine)
    except OSError:
        return None, None

    def _cleanup():
        if os.path.exists(mine):
            os.unlink(mine)

    return mine, _cleanup


def fetch(item_id: str, platform: str | None, wait: bool = True):
    """The video as a local file: fetched ahead, a local file, or downloaded now.

    A video waiting in the ahead folder is taken from there; otherwise a local
    media file is used where it is, and a video in the bucket is downloaded to
    a temporary file. GCS media has no ``gcs_paths`` location entry (unlike data
    and cache locations), so the blob is downloaded through the bucket handle.

    Args:
        item_id: The video.
        platform: Its platform (None = the default).
        wait: When the bucket cannot be reached, wait for the connection and
            try again (``network_wait.keep_trying``) before giving up. False
            gives up at once: for a model copy, whose time limit runs while it
            waits; the process that started it waits instead.

    Returns:
        ``(path, cleanup)``. ``cleanup`` removes the file once it has been
        read; it is None for a genuinely local file. ``(None, None)`` when the
        video exists nowhere.

    Raises:
        MediaUnavailable: When the video could not be fetched (the bucket was
            not reached, or the download broke off).
    """
    ahead, ahead_cleanup = take(item_id, platform)
    if ahead is not None:
        return ahead, ahead_cleanup
    if not wait:
        return _fetch_now(item_id, platform)
    return network_wait.keep_trying(
        lambda: _fetch_now(item_id, platform),
        what=f"fetching video {item_id}",
        retry_on=(MediaUnavailable,),
        always=True,
    )


def _fetch_now(item_id: str, platform: str | None):
    """One try of :func:`fetch` (without the ahead folder)."""
    resolved = _lookup(item_id, platform)
    if resolved is None:
        return None, None
    if resolved["kind"] == "local":
        return resolved["path"], None

    bucket = get_config()["data_io"].get("bucket")
    if bucket is None:
        return None, None
    fd, tmp = tempfile.mkstemp(prefix="fyp_media_", suffix=".mp4")
    os.close(fd)
    try:
        bucket.blob(resolved["blob_name"]).download_to_filename(tmp)
    except Exception as exc:
        if os.path.exists(tmp):
            os.unlink(tmp)
        if _not_found(exc):
            return None, None  # removed since it was looked up
        raise MediaUnavailable(f"download of {resolved['blob_name']} failed: {exc!r}") from exc

    def _cleanup():
        if os.path.exists(tmp):
            os.unlink(tmp)

    return tmp, _cleanup


class Prefetcher:
    """Fetches a list of videos ahead, in order, into a folder.

    Use as a context manager around the annotation of the same list::

        with Prefetcher(ids, platform_by_id, directory):
            annotate(ids)

    Args:
        item_ids: The videos, in the order the model will read them.
        platform_by_id: Each video's platform (missing = the default).
        directory: The folder (the one ``FYP_MEDIA_AHEAD_DIR`` names).
        ahead: The most videos waiting in the folder at once.
        workers: Downloads at the same time.
        fetch: ``(item_id, platform, dest) -> bool``; :func:`download` by default
            (injected in tests). It raises :class:`MediaUnavailable` when the
            video could not be fetched: while the machine is offline the
            prefetcher waits for the connection and tries that video again;
            while it is online it leaves the video to the model's own fetch.
    """

    def __init__(
        self,
        item_ids,
        platform_by_id: dict | None,
        directory: str,
        ahead: int = DEFAULT_AHEAD,
        workers: int = DEFAULT_WORKERS,
        fetch=None,
    ):
        self._items = [str(i) for i in item_ids]
        self._platforms = dict(platform_by_id or {})
        self._dir = directory
        self._ahead = max(1, int(ahead))
        self._workers = max(1, int(workers))
        self._fetch = fetch or download
        self._next = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.fetched = 0
        self.missing = 0

    def _path(self, item_id: str) -> str:
        return path_for(self._dir, item_id, self._platforms.get(item_id))

    def _waiting(self) -> int:
        """Videos fetched and not yet taken (counted over the list's files)."""
        with self._lock:
            done = self._items[: self._next]
        return sum(os.path.exists(self._path(i)) for i in done)

    def _claim_next(self) -> str | None:
        with self._lock:
            if self._next >= len(self._items):
                return None
            item_id = self._items[self._next]
            self._next += 1
            return item_id

    def _work(self) -> None:
        while not self._stop.is_set():
            while self._waiting() >= self._ahead and not self._stop.is_set():
                self._stop.wait(0.5)
            item_id = self._claim_next()
            if item_id is None or self._stop.is_set():
                return
            self._fetch_one(item_id)

    def _fetch_one(self, item_id: str) -> None:
        dest = self._path(item_id)
        while not self._stop.is_set():
            fd, part = tempfile.mkstemp(prefix=os.path.basename(dest), suffix=_PART, dir=self._dir)
            os.close(fd)
            try:
                ok = self._fetch(item_id, self._platforms.get(item_id), part)
                if ok and not self._stop.is_set():
                    os.replace(part, dest)
                    with self._lock:
                        self.fetched += 1
                elif not ok:
                    with self._lock:
                        self.missing += 1
                return
            except MediaUnavailable as exc:
                # Offline: wait (stopping with the prefetcher) and fetch this
                # video again. Online: leave it to the model's own fetch.
                if network_wait.is_online():
                    logger.warning(f"fetching {item_id} ahead failed: {exc}")
                    return
                if not network_wait.wait_until_online(
                    "fetching videos ahead", stop_event=self._stop
                ):
                    return
            except Exception as exc:
                logger.warning(f"fetching {item_id} ahead failed: {exc!r}")
                return
            finally:
                if os.path.exists(part):
                    os.unlink(part)

    def start(self) -> "Prefetcher":
        os.makedirs(self._dir, exist_ok=True)
        for n in range(self._workers):
            thread = threading.Thread(target=self._work, name=f"media-ahead-{n}", daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self) -> None:
        """Stop fetching and remove this list's videos that were not taken."""
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=120)
        for item_id in self._items:
            path = self._path(item_id)
            if os.path.exists(path):
                os.unlink(path)

    def __enter__(self) -> "Prefetcher":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
