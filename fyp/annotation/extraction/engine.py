"""The extraction tools, runnable on their own.

This file imports only the standard library when it loads; numpy, PIL, torch
and transformers are imported when a tool first needs them. So any Python that
has those libraries can run it as its own process::

    python engine.py serve [--device auto|mps|cuda|cpu]

That is how the Hub uses it (:mod:`fyp.annotation.extraction.runner`): a tool
that crashes never takes the annotation down with it, and the tools' libraries
need not be installed in the Hub's own Python. The process reads one request
per line on standard input and answers each with one line on standard output
(see :func:`serve`).

Each tool follows a fixed recipe, so the same settings always give the same
vectors:

* ``stills``: ffmpeg cuts ``count`` stills at 1/(2·count), 3/(2·count), ... of
  the video's length, ``height`` pixels high, JPEG at ffmpeg quality
  ``jpeg_quality``.
* ``soundtrack``: ffmpeg encodes the sound in mono with Opus at
  ``bitrate_kbps``. A video without sound has none.
* ``siglip2``: each still through the SigLIP 2 image tower; every still's
  vector at length 1, and the video's vector their average at length 1.
* ``clap``: the first ``max_seconds`` of the sound in mono at ``sample_rate``,
  cut into ``window_seconds`` stretches (stretches under half a second are left
  out unless there is no other); each through CLAP's audio tower at length 1,
  and the video's vector their average at length 1. None without sound.
"""

import base64
import glob
import json
import os
import subprocess
import sys
import time

PROTOCOL = 1


def _run(cmd: list[str]) -> bytes:
    done = subprocess.run(cmd, capture_output=True, check=False)
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"{cmd[0]} failed: {(message or ['no message'])[-1][:300]}")
    return done.stdout


def probe(video: str) -> dict:
    """The video's length in seconds and whether it has sound and picture."""
    info = json.loads(
        _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type:format=duration",
                "-of",
                "json",
                video,
            ]
        )
    )
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("ffprobe gave no length for the video") from None
    if duration <= 0:
        raise RuntimeError("the video has no length")
    return {"duration": duration, "has_audio": "audio" in kinds, "has_video": "video" in kinds}


def cut_stills(
    video: str, out_dir: str, duration: float, count: int, height: int, jpeg_quality: int
) -> list[str]:
    """Cut ``count`` evenly spread stills; returns their files in order."""
    os.makedirs(out_dir, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{duration / (2 * count):.3f}",
            "-i",
            video,
            "-vf",
            f"fps={count}/{duration:.3f},scale=-2:{height}",
            "-frames:v",
            str(count),
            "-q:v",
            str(jpeg_quality),
            os.path.join(out_dir, "%d.jpg"),
        ]
    )
    files = sorted(
        glob.glob(os.path.join(out_dir, "*.jpg")),
        key=lambda p: int(os.path.splitext(os.path.basename(p))[0]),
    )
    if not files:
        raise RuntimeError("no still could be cut from the video")
    return files


def encode_soundtrack(video: str, out_path: str, bitrate_kbps: int) -> None:
    """The sound in mono, Opus in an Ogg file."""
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            video,
            "-vn",
            "-ac",
            "1",
            "-c:a",
            "libopus",
            "-b:a",
            f"{bitrate_kbps}k",
            "-f",
            "ogg",
            out_path,
        ]
    )


def decode_sound(video: str, sample_rate: int, max_seconds: int):
    """The first ``max_seconds`` of the sound, mono, as float32 samples."""
    import numpy as np

    raw = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            video,
            "-vn",
            "-t",
            str(max_seconds),
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "f32le",
            "-",
        ]
    )
    return np.frombuffer(raw, dtype=np.float32)


def encode_vector(values) -> str:
    """A float32 array as base64 text (what the protocol carries)."""
    import numpy as np

    return base64.b64encode(np.ascontiguousarray(values, dtype="<f4").tobytes()).decode("ascii")


def decode_vector(text: str, dim: int):
    """The inverse of :func:`encode_vector`; rows of ``dim`` values."""
    import numpy as np

    flat = np.frombuffer(base64.b64decode(text), dtype="<f4")
    return flat.reshape(-1, dim) if flat.size > dim else flat


class Tools:
    """The models, loaded once each, on one device."""

    def __init__(self, device: str = "auto"):
        self.requested_device = device
        self._device = None
        self._models: dict = {}

    @property
    def device(self) -> str:
        if self._device is None:
            import torch

            device = self.requested_device
            if device == "auto":
                if torch.backends.mps.is_available():
                    device = "mps"
                elif torch.cuda.is_available():
                    device = "cuda"
                else:
                    device = "cpu"
            self._device = device
        return self._device

    def _model(self, kind: str, model_id: str):
        key = (kind, model_id)
        if key not in self._models:
            if kind == "siglip2":
                from transformers import AutoImageProcessor, AutoModel

                prep = AutoImageProcessor.from_pretrained(model_id)
                model = AutoModel.from_pretrained(model_id)
            else:
                from transformers import ClapFeatureExtractor, ClapModel

                prep = ClapFeatureExtractor.from_pretrained(model_id)
                model = ClapModel.from_pretrained(model_id)
            self._models[key] = (prep, model.to(self.device).eval())
        return self._models[key]

    @staticmethod
    def _features(output):
        import torch

        return output if torch.is_tensor(output) else output.pooler_output

    def picture(self, model_id: str, still_files: list[str]):
        """Each still's vector and their average, all at length 1."""
        import torch
        from PIL import Image

        prep, model = self._model("siglip2", model_id)
        images = []
        for path in still_files:
            with Image.open(path) as image:
                images.append(image.convert("RGB"))
        with torch.no_grad():
            pixels = prep(images=images, return_tensors="pt")["pixel_values"].to(self.device)
            each = torch.nn.functional.normalize(
                self._features(model.get_image_features(pixel_values=pixels)), dim=-1
            )
            mean = torch.nn.functional.normalize(each.mean(0), dim=0)
        return each.cpu().numpy(), mean.cpu().numpy()

    def sound(self, model_id: str, samples, sample_rate: int, window_seconds: int):
        """The average of the stretches' vectors at length 1, or None when too short."""
        import torch

        half = sample_rate // 2
        if len(samples) <= half:
            return None, 0
        size = sample_rate * window_seconds
        windows = [samples[a : a + size] for a in range(0, len(samples), size)]
        windows = [w for w in windows if len(w) > half] or windows[:1]
        prep, model = self._model("clap", model_id)
        with torch.no_grad():
            inputs = prep(windows, sampling_rate=sample_rate, return_tensors="pt")
            longer = inputs.get("is_longer")
            each = torch.nn.functional.normalize(
                self._features(
                    model.get_audio_features(
                        input_features=inputs["input_features"].to(self.device),
                        is_longer=longer.to(self.device) if longer is not None else None,
                    )
                ),
                dim=-1,
            )
            mean = torch.nn.functional.normalize(each.mean(0), dim=0)
        return mean.cpu().numpy(), len(windows)


def _make(
    field: dict, info: dict, video: str, work_dir: str, made: dict, tools: Tools, sound: dict
) -> dict:
    settings = field["settings"]
    tool = field["tool"]
    if tool == "stills":
        if not info["has_video"]:
            raise RuntimeError("the video has no picture")
        files = cut_stills(
            video,
            os.path.join(work_dir, field["name"]),
            info["duration"],
            settings["count"],
            settings["height"],
            settings["jpeg_quality"],
        )
        return {"files": files, "count": len(files)}
    if tool == "soundtrack":
        if not info["has_audio"]:
            return {"has_sound": False, "file": None}
        path = os.path.join(work_dir, f"{field['name']}.ogg")
        encode_soundtrack(video, path, settings["bitrate_kbps"])
        return {"has_sound": True, "file": path, "bytes": os.path.getsize(path)}
    if tool == "siglip2":
        source = made.get(field["from"]) or {}
        if not source.get("ok"):
            raise RuntimeError(f"'{field['from']}' could not be made")
        each, mean = tools.picture(settings["model"], source["files"])
        return {
            "vector": encode_vector(mean),
            "per_still": encode_vector(each),
            "dim": int(mean.shape[0]),
            "count": int(each.shape[0]),
        }
    if tool == "clap":
        if not info["has_audio"]:
            return {"has_sound": False, "vector": None}
        samples = sound[(settings["sample_rate"], settings["max_seconds"])].result()
        mean, windows = tools.sound(
            settings["model"], samples, settings["sample_rate"], settings["window_seconds"]
        )
        if mean is None:
            return {"has_sound": False, "vector": None}
        return {
            "has_sound": True,
            "vector": encode_vector(mean),
            "dim": int(mean.shape[0]),
            "windows": windows,
        }
    raise RuntimeError(f"unknown tool '{tool}'")


def run_item(video: str, work_dir: str, fields: list[dict], tools: Tools) -> dict:
    """Make the given fields from one video file.

    Args:
        video: The video file.
        work_dir: A folder for the files made (stills, soundtrack); the caller
            removes it.
        fields: The fields to make, each with every field it is made from
            before it (see ``spec.with_sources``).
        tools: The loaded models.

    Returns:
        ``duration``, ``has_audio`` and ``fields``: one result per field, with
        ``ok``, ``seconds`` and either what was made or ``error``. A field
        whose source failed fails too; the others go on.
    """
    from concurrent.futures import ThreadPoolExecutor

    info = probe(video)
    made: dict = {}

    def attempt(field: dict) -> dict:
        start = time.perf_counter()
        try:
            result = {"ok": True, **_make(field, info, video, work_dir, made, tools, sound)}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
        result["seconds"] = round(time.perf_counter() - start, 4)
        return result

    # The ffmpeg work (stills, soundtrack, decoding the sound) is most of the
    # time and needs no model, so it all starts at once, side by side.
    with ThreadPoolExecutor(max_workers=4) as pool:
        sound: dict = {}
        if info["has_audio"]:
            for field in fields:
                if field["tool"] == "clap":
                    key = (field["settings"]["sample_rate"], field["settings"]["max_seconds"])
                    if key not in sound:
                        sound[key] = pool.submit(decode_sound, video, *key)
        early = {
            field["name"]: pool.submit(attempt, field)
            for field in fields
            if field["tool"] in ("stills", "soundtrack")
        }
        for field in fields:
            made[field["name"]] = (
                early[field["name"]].result() if field["name"] in early else attempt(field)
            )
    return {"duration": info["duration"], "has_audio": info["has_audio"], "fields": made}


def library_versions(tools: Tools | None = None) -> dict:
    """The versions that can make results differ, recorded with every result."""
    versions = {"python": sys.version.split()[0], "protocol": PROTOCOL}
    for name in ("numpy", "torch", "transformers", "PIL"):
        try:
            module = __import__(name)
            versions[name] = getattr(module, "__version__", "?")
        except Exception as exc:
            versions[name] = f"missing ({type(exc).__name__})"
    try:
        first = _run(["ffmpeg", "-version"]).decode("utf-8", "replace").splitlines()[0]
        versions["ffmpeg"] = first.split(" Copyright")[0].replace("ffmpeg version ", "")
    except Exception as exc:
        versions["ffmpeg"] = f"missing ({type(exc).__name__})"
    if tools is not None and not str(versions.get("torch", "")).startswith("missing"):
        try:
            versions["device"] = tools.device
        except Exception as exc:
            versions["device"] = f"unknown ({type(exc).__name__})"
    return versions


def serve(device: str = "auto") -> None:
    """Answer requests until standard input closes or a stop request comes.

    First line written: ``{"hello": PROTOCOL, "pid", "libraries"}``. Then for
    each request line ``{"id", "video", "work_dir", "fields"}`` one answer line
    ``{"id", "ok": true, "result"}`` (see :func:`run_item`) or
    ``{"id", "ok": false, "error"}``. A request ``{"stop": true}`` ends it.
    """
    answers = os.fdopen(os.dup(1), "w", buffering=1)
    # Anything a library prints goes to the error stream, never into the answers.
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def send(message: dict) -> None:
        answers.write(json.dumps(message) + "\n")
        answers.flush()

    tools = Tools(device)
    send({"hello": PROTOCOL, "pid": os.getpid(), "libraries": library_versions(tools)})
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        if request.get("stop"):
            break
        try:
            result = run_item(request["video"], request["work_dir"], request["fields"], tools)
            send({"id": request["id"], "ok": True, "result": result})
        except Exception as exc:
            send({"id": request["id"], "ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]})


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] != "serve":
        sys.exit("usage: engine.py serve [--device auto|mps|cuda|cpu]")
    chosen = "auto"
    if "--device" in sys.argv:
        chosen = sys.argv[sys.argv.index("--device") + 1]
    serve(chosen)
