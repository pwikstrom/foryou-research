"""The tool process: started when first needed, restarted when it fails.

The tools (:mod:`.engine`) run in a process of their own, under the Python
named by ``[extraction] python`` (the Hub's own when empty), so a crash in a
tool never stops the annotation and the tools' libraries need not be installed
beside the Hub's. One process serves the whole annotation run; requests from
several threads take turns. A process that dies, answers nonsense or takes
longer than ``item_timeout_seconds`` on one video is stopped, and the next
request starts a fresh one.
"""

import itertools
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

ENGINE_PATH = str(Path(__file__).resolve().with_name("engine.py"))
START_TIMEOUT_SECONDS = 180
NEEDED_LIBRARIES = ("numpy", "torch", "transformers", "PIL", "ffmpeg")


class EngineError(RuntimeError):
    """The tool process failed on a request (it is restarted for the next)."""


class EngineUnavailable(RuntimeError):
    """The tool process cannot run on this machine (a library is missing)."""


def extraction_cf() -> dict:
    """The ``[extraction]`` config with defaults."""
    from fyp.core.fyp_config import get_config

    stored = get_config().get("extraction", {}) or {}
    defaults = {
        "enabled": False,
        "python": "",
        "device": "auto",
        "hf_home": "",
        "offline": False,
        "item_timeout_seconds": 300,
        "keep_raw": True,
        "raw_folder": "",
        "send_raw": False,
        "collect_sent": False,
    }
    return {**defaults, **stored}


class Engine:
    """One tool process and the conversation with it.

    Args:
        python: The interpreter to run :mod:`.engine` with (None = this one).
        device: ``auto``, ``mps``, ``cuda`` or ``cpu``.
        env: Extra environment for the process.
        item_timeout: Seconds one video may take.
        log_path: Where the process's own messages go (None = a temporary file).
    """

    def __init__(
        self,
        python: str | None = None,
        device: str = "auto",
        env: dict | None = None,
        item_timeout: float = 300,
        log_path: str | None = None,
    ):
        self.python = python or sys.executable
        self.device = device
        self.env = dict(env or {})
        self.item_timeout = float(item_timeout)
        self.log_path = log_path or os.path.join(tempfile.gettempdir(), "fyp_extraction_engine.log")
        self.hello: dict | None = None
        self.restarts = 0
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    # -- process ---------------------------------------------------------------

    def _read(self, stream, lines: queue.Queue) -> None:
        for line in stream:
            lines.put(line)
        lines.put(None)  # the process closed its answers: it has ended

    def _start(self) -> dict:
        env = {**os.environ, **self.env}
        log = open(self.log_path, "a", encoding="utf-8")  # noqa: SIM115 (kept open by the child)
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            [self.python, ENGINE_PATH, "serve", "--device", self.device],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            bufsize=1,
            env=env,
        )
        log.close()
        threading.Thread(
            target=self._read, args=(self._proc.stdout, self._lines), daemon=True
        ).start()
        hello = self._answer(START_TIMEOUT_SECONDS)
        if not isinstance(hello, dict) or hello.get("hello") is None:
            self._kill()
            raise EngineError(f"the tool process did not start properly: {hello!r}"[:300])
        libraries = hello.get("libraries") or {}
        missing = [
            name
            for name in NEEDED_LIBRARIES
            if str(libraries.get(name, "missing")).startswith("missing")
        ]
        if missing:
            self._kill()
            raise EngineUnavailable(
                f"the tools need {', '.join(missing)} in {self.python} "
                "(set [extraction] python to an interpreter that has them)"
            )
        self.hello = hello
        logger.info(
            f"Extraction tools started (pid {hello.get('pid')}, "
            f"device {libraries.get('device')}, torch {libraries.get('torch')})"
        )
        return hello

    def _answer(self, timeout: float):
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise EngineError(f"no answer within {timeout:.0f} s") from None
        if line is None:
            raise EngineError(f"the tool process ended (see {self.log_path})")
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            raise EngineError(f"unreadable answer from the tool process: {line[:200]!r}") from None

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=10)
        except Exception:
            pass

    @property
    def running(self) -> bool:
        """Whether the tool process is running."""
        return self._proc is not None and self._proc.poll() is None

    def ensure_started(self) -> dict:
        """Start the process if it is not running; returns its greeting."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if self._proc is not None:
                    self.restarts += 1
                self._start()
            return self.hello

    # -- requests --------------------------------------------------------------

    def run(self, video: str, work_dir: str, fields: list[dict]) -> dict:
        """Make ``fields`` from one video file (see ``engine.run_item``).

        Raises:
            EngineUnavailable: The tools cannot run on this machine.
            EngineError: The process failed on this video; it is stopped and
                the next request starts a fresh one.
        """
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if self._proc is not None:
                    self.restarts += 1
                self._start()
            request_id = next(self._ids)
            request = {"id": request_id, "video": video, "work_dir": work_dir, "fields": fields}
            try:
                self._proc.stdin.write(json.dumps(request) + "\n")
                self._proc.stdin.flush()
                answer = self._answer(self.item_timeout)
            except (OSError, EngineError) as exc:
                self._kill()
                raise EngineError(str(exc)) from exc
            if answer.get("id") != request_id:
                self._kill()
                raise EngineError(
                    f"answer to the wrong request: {answer.get('id')} != {request_id}"
                )
            if not answer.get("ok"):
                # The video could not be read at all (e.g. no length); the
                # process itself is fine.
                raise ValueError(answer.get("error") or "unknown error")
            return answer["result"]

    def stop(self) -> None:
        """Ask the process to end, and make sure it does."""
        with self._lock:
            proc = self._proc
            if proc is None:
                return
            try:
                proc.stdin.write(json.dumps({"stop": True}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=10)
            except Exception:
                pass
            self._kill()


_ENGINE: Engine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> Engine:
    """The process-wide tool process, set up from ``[extraction]``."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            cf = extraction_cf()
            env = {}
            if cf["hf_home"]:
                env["HF_HOME"] = os.path.expanduser(cf["hf_home"])
            if cf["offline"]:
                env["HF_HUB_OFFLINE"] = "1"
            _ENGINE = Engine(
                python=os.path.expanduser(cf["python"]) if cf["python"] else None,
                device=cf["device"],
                env=env,
                item_timeout=cf["item_timeout_seconds"],
            )
        return _ENGINE


def stop_engine() -> bool:
    """Stop the tool process while nothing needs it, to give back its memory.

    The next video starts it again.

    Returns:
        Whether it was running.
    """
    with _ENGINE_LOCK:
        engine = _ENGINE
    if engine is None or not engine.running:
        return False
    engine.stop()
    return True
