"""Waiting out a dropped connection on a machine that works with the bucket.

The Mac that annotates the backlog is on Wi-Fi, and its connection drops,
sometimes for half an hour. Every call it makes to the bucket fails in that
time, and a failed call must never be read as an answer. "Could not ask
whether this video is in the bucket" is not "it is not there"; "could not
read the list" is not "the list is empty". Read that way, an outage marks
videos failed for good, or takes them out of the backlog, and a chunk whose
results cannot be saved loses hours of work.

This module tells the two apart and waits:

* :func:`is_online` asks whether this machine reaches the bucket's host (or
  the configured probe host) at all: a TCP connection to port 443, as the
  scrapers' gate does (``fyp.scrape.connectivity``).
* :func:`wait_until_online` blocks until it does: without a limit on a local
  machine, briefly on Cloud Run.
* :func:`keep_trying` runs a call again until it works. While the machine is
  offline it waits for the connection; while it is online it tries a few more
  times and then gives up with the error, so a fault that is not the network
  still surfaces.
* :func:`offline_seconds` is a clock of the time spent waiting for the
  connection, so work bounded by time (the annotation's per-video deadline)
  can leave that time out.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

# The bucket's own host is probed first; reaching it means online.
BUCKET_HOST = "storage.googleapis.com"
# Seconds between probes while waiting.
POLL_SECONDS = 15.0
# A wait that goes on is logged again this often.
LOG_EVERY_SECONDS = 600.0
# On Cloud Run a wait ends after this: its tasks and requests have deadlines,
# and a container without a connection is not a laptop on bad Wi-Fi.
CLOUD_MAX_WAIT_SECONDS = 120.0
# Seconds before each further try of a call that failed while the machine was
# online (a passing fault in the bucket). After the last, the error stands.
ONLINE_RETRY_DELAYS = (5.0, 20.0, 60.0)

_lock = threading.Lock()
_waiters = 0
_since: float | None = None
_total = 0.0


def on_cloud() -> bool:
    """Whether this process runs on Cloud Run (a service or a job)."""
    return bool(os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB"))


def default_max_wait() -> float | None:
    """How long a wait lasts here: no limit locally, briefly on Cloud Run."""
    return CLOUD_MAX_WAIT_SECONDS if on_cloud() else None


def is_online() -> bool:
    """Whether this machine reaches the bucket's host or the configured probe host."""
    from fyp.scrape import connectivity

    return connectivity.probe_online(connectivity.probe_hosts(BUCKET_HOST))


def offline_seconds() -> float:
    """Seconds this process has spent waiting for the connection, so far.

    The clock runs while at least one thread waits. A caller reads it at the
    start of some work and again later; the difference is the part of that
    time the connection was down.
    """
    with _lock:
        return _total + (time.monotonic() - _since if _since is not None else 0.0)


def _enter() -> bool:
    global _waiters, _since
    with _lock:
        _waiters += 1
        if _waiters == 1:
            _since = time.monotonic()
            return True
        return False


def _leave() -> None:
    global _waiters, _since, _total
    with _lock:
        _waiters -= 1
        if _waiters == 0 and _since is not None:
            _total += time.monotonic() - _since
            _since = None


_DEFAULT = object()


def wait_until_online(
    what: str = "",
    stop_event: threading.Event | None = None,
    max_wait=_DEFAULT,
    poll: float | None = None,
) -> bool:
    """Block until the machine is online.

    Args:
        what: What is waiting, for the log.
        stop_event: Stop waiting when this is set.
        max_wait: Seconds to wait at most; ``None`` = no limit. By default no
            limit locally and :data:`CLOUD_MAX_WAIT_SECONDS` on Cloud Run.
        poll: Seconds between probes (default :data:`POLL_SECONDS`).

    Returns:
        True once online (at once when it already is); False when the wait
        was stopped or ran out first.
    """
    if is_online():
        return True
    limit = default_max_wait() if max_wait is _DEFAULT else max_wait
    poll = POLL_SECONDS if poll is None else poll
    started = last_log = time.monotonic()
    first = _enter()
    label = f" ({what})" if what else ""
    if first:
        logger.warning(f"[network] Offline{label}: waiting for the connection to return.")
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            elapsed = time.monotonic() - started
            if limit is not None and elapsed >= limit:
                logger.warning(f"[network] Still offline after {int(elapsed)} s{label}: giving up.")
                return False
            step = poll if limit is None else max(0.0, min(poll, limit - elapsed))
            if stop_event is not None:
                if stop_event.wait(step):
                    return False
            else:
                time.sleep(step)
            if is_online():
                logger.info(
                    f"[network] Connection back after {int(time.monotonic() - started)} s{label}."
                )
                return True
            now = time.monotonic()
            if now - last_log >= LOG_EVERY_SECONDS:
                logger.warning(f"[network] Still offline after {int(now - started)} s{label}.")
                last_log = now
    finally:
        _leave()


def maybe_network(exc: BaseException) -> bool:
    """Whether an error may come from the connection (or a passing fault in the bucket).

    Connection, timeout and socket errors, and errors from the Google and HTTP
    client libraries, except the bucket's clear refusals (bad request, no
    permission, not found, conflict, failed precondition).
    """
    if isinstance(exc, (FileExistsError, PermissionError, IsADirectoryError, NotADirectoryError)):
        return False
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    try:
        from google.api_core import exceptions as gexc

        if isinstance(exc, gexc.ClientError) and not isinstance(exc, gexc.TooManyRequests):
            return False
    except ImportError:
        pass
    module = type(exc).__module__ or ""
    return module.startswith(("google.", "requests", "urllib3", "http.client", "ssl"))


def _bucket_in_use() -> bool:
    try:
        from fyp.core.fyp_config import get_config

        return get_config()["data_io"].get("bucket") is not None
    except Exception:
        return False


def keep_trying(
    action: Callable,
    what: str,
    retry_on: tuple[type[BaseException], ...] = (),
    max_wait=_DEFAULT,
    delays: tuple[float, ...] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    always: bool = False,
):
    """Run ``action()`` until it works, waiting out a dropped connection.

    An error that may be the network (:func:`maybe_network`, or one of
    ``retry_on``) is tried again: while the machine is offline, as soon as the
    connection is back (waiting as :func:`wait_until_online` does); while it is
    online, after each of ``delays``, and then the error stands. Any other
    error is raised at once. Only for calls that are safe to repeat.

    Args:
        action: The call.
        what: What it does, for the log ("saving the raw results").
        retry_on: More error types to treat as the network's.
        max_wait: As for :func:`wait_until_online`, per outage.
        delays: Seconds before each further try while online (default
            :data:`ONLINE_RETRY_DELAYS`).
        sleep: Injected in tests.
        always: Also when this machine's data is not in the bucket (a call
            that reaches the network itself, such as a media download).

    Returns:
        What ``action()`` returned.
    """
    delays = ONLINE_RETRY_DELAYS if delays is None else delays
    tried_online = 0
    while True:
        try:
            return action()
        except Exception as exc:
            if not (isinstance(exc, retry_on) or maybe_network(exc)):
                raise
            if not (always or _bucket_in_use()):
                raise
            if not is_online():
                logger.warning(
                    f"[network] {what} failed while offline ({exc!r}); "
                    f"trying again when the connection returns."
                )
                if not wait_until_online(what, max_wait=max_wait):
                    raise
                continue
            if tried_online >= len(delays):
                raise
            delay = delays[tried_online]
            tried_online += 1
            logger.warning(f"[network] {what} failed ({exc!r}); trying again in {delay:.0f} s.")
            sleep(delay)
