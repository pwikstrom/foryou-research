"""One embedding space for videos annotated by different annotation versions.

Annotation runs for years and the annotator changes: a new model, new
instructions, a local model beside the hosted one. Two versions describe the
same video in slightly different words, so their embeddings sit in slightly
different places, and distances between videos annotated by different versions
come out a little too large.

The remedy here is one **reference version** and one **correction per other
version**, never a chain of corrections. A correction is fitted on **anchor
videos**: videos annotated by both the version and the reference. It predicts,
from a video's vector under the version, how far that vector is from the
reference's vector of the same video, and moves it there:

    corrected = unit(q + q @ W + b)

``q`` is the version's vector, centred on a fixed centre and scaled to unit
length; ``W`` and ``b`` come from a ridge regression of ``g - q`` on ``q`` over
the anchor videos (``g`` = the reference's vector). Raw vectors are never
changed; corrected vectors are derived from them and can be derived again.

How hard the regression is held back (its **strength**) is chosen by a rule
that does not look at how close the corrected vectors land, because the
closest fit squeezes similar videos together. See :func:`choose_strength`.

This module is arithmetic and storage only. It knows nothing about where the
vectors come from; callers hand it matrices.
"""

import hashlib
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import numpy as np
import pandas as pd

import fyp.core.data_io as data_io

logger = logging.getLogger(__name__)

STORE_LOCATION = "recoded"
MANIFEST_FILENAME = "embedding_corrections.json"
FILE_PREFIX = "embedding_correction__"

# Strengths the rule chooses among, stated per STRENGTH_PER training videos so
# that a strength means the same whatever the number of anchor videos.
STRENGTH_MENU = (1, 3, 10, 30, 100, 300)
STRENGTH_PER = 12000

# Two videos this close (cosine distance) count as near-identical; the share of
# consecutive videos within it is the yardstick of the strength rule.
NEAR_DISTANCE = 0.5

# A corrected version must not be recognisable: a linear classifier trained to
# tell corrected vectors from the reference's must stay under this score
# (0.5 = guessing, 1.0 = always right).
TELL_APART_LIMIT = 0.6

# Fewer natural mixed pairs than this and the mixed case is built by drawing.
MIN_MIXED_PAIRS = 2000
MIXED_DRAWS = 5


def unit(matrix: np.ndarray) -> np.ndarray:
    """Scale every row to unit length (a zero row stays zero)."""
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms == 0, 1.0, norms)


def directional(raw: np.ndarray, centre: np.ndarray) -> np.ndarray:
    """Centre raw vectors on ``centre`` and scale them to unit length."""
    return unit(raw.astype(np.float64) - centre.astype(np.float64))


@dataclass
class Correction:
    """A fitted correction for one annotation version.

    Attributes:
        version: The annotation version the correction applies to.
        reference: The reference version it corrects towards.
        weights: ``W``, shape ``(d, d)``.
        offset: ``b``, shape ``(d,)``.
        centre: The centre the vectors were centred on when it was fitted. A
            vector must be centred on this same centre before it is corrected.
        strength: The strength per :data:`STRENGTH_PER` training videos.
        videos: Number of anchor videos it was fitted on.
        fitted_at: When it was fitted (ISO, UTC).
        checks: The acceptance report it was stored with, if any.
    """

    version: str
    reference: str
    weights: np.ndarray
    offset: np.ndarray
    centre: np.ndarray
    strength: float
    videos: int
    fitted_at: str = ""
    checks: dict = field(default_factory=dict)

    def apply(self, vectors: np.ndarray) -> np.ndarray:
        """Correct vectors that are already centred on ``centre`` and unit length."""
        q = vectors.astype(np.float64)
        return unit(q + q @ self.weights.astype(np.float64) + self.offset.astype(np.float64))

    def apply_raw(self, raw: np.ndarray) -> np.ndarray:
        """Correct raw vectors and return them as raw vectors.

        The corrected direction is put back at the vector's own distance from
        the centre, so everything that reads raw vectors (centring on the
        corpus mean, the map, the session measures) works on the result as it
        does on any other raw vector.
        """
        centred = raw.astype(np.float64) - self.centre.astype(np.float64)
        radius = np.linalg.norm(centred, axis=1, keepdims=True)
        corrected = self.apply(centred / np.where(radius == 0, 1.0, radius))
        return (self.centre.astype(np.float64) + radius * corrected).astype(np.float32)


class _RidgePath:
    """Ridge regressions of ``target`` on ``x`` for several penalties at once.

    One eigen-decomposition of ``x'x`` serves every penalty. The intercept is
    not penalised.
    """

    def __init__(self, x: np.ndarray, target: np.ndarray):
        self.x_mean = x.mean(axis=0)
        self.t_mean = target.mean(axis=0)
        xc = x - self.x_mean
        self.eigenvalues, self.vectors = np.linalg.eigh(xc.T @ xc)
        self.projected = self.vectors.T @ (xc.T @ (target - self.t_mean))

    def solve(self, alpha: float) -> tuple[np.ndarray, np.ndarray]:
        """``(W, b)`` for penalty ``alpha``."""
        weights = self.vectors @ (self.projected / (self.eigenvalues + alpha)[:, None])
        return weights, self.t_mean - self.x_mean @ weights


def alpha_for(strength: float, videos: int) -> float:
    """The ridge penalty a strength stands for with this many training videos."""
    return float(strength) * videos / STRENGTH_PER


def fit(
    new: np.ndarray,
    ref: np.ndarray,
    strength: float,
    centre: np.ndarray,
    version: str,
    reference: str,
) -> Correction:
    """Fit a correction on anchor videos.

    Args:
        new: The version's vectors of the anchor videos, centred on ``centre``
            and unit length, shape ``(n, d)``.
        ref: The reference's vectors of the same videos, same form and order.
        strength: Strength per :data:`STRENGTH_PER` training videos.
        centre: The centre both sets of vectors were centred on.
        version: The annotation version being corrected.
        reference: The reference version.

    Returns:
        The fitted :class:`Correction`.
    """
    new = new.astype(np.float64)
    ref = ref.astype(np.float64)
    if new.shape != ref.shape or new.ndim != 2 or len(new) < 2:
        raise ValueError("new and ref must be matching (n, d) matrices of the same anchor videos")
    weights, offset = _RidgePath(new, ref - new).solve(alpha_for(strength, len(new)))
    return Correction(
        version=str(version),
        reference=str(reference),
        weights=weights.astype(np.float32),
        offset=offset.astype(np.float32),
        centre=np.asarray(centre, dtype=np.float64),
        strength=float(strength),
        videos=len(new),
        fitted_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def _halves(groups: np.ndarray, seed: int) -> np.ndarray:
    """True for the anchor videos of a random half of the groups."""
    names = sorted({str(g) for g in groups})
    chosen = set(np.random.RandomState(seed).permutation(names)[: len(names) // 2])
    return np.array([str(g) in chosen for g in groups])


def _near_share(vectors: np.ndarray, first: np.ndarray, second: np.ndarray) -> float:
    """Percentage of pairs within :data:`NEAR_DISTANCE`."""
    if len(first) == 0:
        return float("nan")
    distance = 1.0 - np.einsum("ij,ij->i", vectors[first], vectors[second])
    return float(100.0 * (distance <= NEAR_DISTANCE).mean())


def choose_strength(
    new: np.ndarray,
    rows: np.ndarray,
    universe: np.ndarray,
    groups: np.ndarray,
    pairs: tuple[np.ndarray, np.ndarray],
    menu=STRENGTH_MENU,
    seed: int = 7,
) -> dict:
    """Choose the strength of a version's correction by the rule.

    The rule. Fit on the anchor videos of one half of the participants and
    correct those of the other half, both ways, so every video is corrected by
    a fit that never saw it. Then compare, against the reference's own
    vectors, the share of consecutive videos that are near-identical
    (:data:`NEAR_DISTANCE`), in two cases: both videos of the pair come from
    the version ("alone"), and exactly one does ("mixed"). The strength with
    the smallest worst miss over the two cases wins; a tie goes to the gentler
    (larger) strength. Closeness to the reference is reported but not used.

    When sessions hold few pairs in which exactly one video has the version's
    vector (every anchor video has both), the mixed case is built by drawing
    which videos of each both-pair use the version, :data:`MIXED_DRAWS` times.

    Args:
        new: The version's vectors of the anchor videos, centred and unit
            length, shape ``(n, d)``.
        rows: For each anchor video, its row in ``universe``, shape ``(n,)``.
        universe: The reference's vectors of every video in the anchor
            sessions (anchor videos included), centred and unit length.
        groups: The participant each anchor video belongs to, shape ``(n,)``.
        pairs: ``(first, second)`` rows in ``universe`` of consecutive videos.
        menu: Strengths to choose among.
        seed: Seed of the participant split and of the draws.

    Returns:
        ``{"picked", "reference", "strengths": {strength: {"alone", "mixed",
        "worst_miss", "location_median"}}, "uncorrected": {...}, "videos",
        "pairs_alone", "pairs_mixed", "mixed_drawn"}``. Shares are percentages.
    """
    new = new.astype(np.float64)
    ref_all = universe.astype(np.float64)
    rows = np.asarray(rows, dtype=int)
    first, second = (np.asarray(p, dtype=int) for p in pairs)
    in_a = _halves(groups, seed)
    if in_a.all() or not in_a.any():
        raise ValueError("The anchor videos must come from at least two participants")

    has_new = np.zeros(len(ref_all), dtype=bool)
    has_new[rows] = True
    alone = has_new[first] & has_new[second]
    natural = has_new[first] ^ has_new[second]
    drawn = int(natural.sum()) < MIN_MIXED_PAIRS
    rng = np.random.RandomState(seed)
    draws = [rng.rand(len(ref_all)) < 0.5 for _ in range(MIXED_DRAWS)] if drawn else []

    def cases(vectors: np.ndarray) -> dict:
        """Near shares of the two cases with ``vectors`` in place of the version's."""
        placed = ref_all.copy()
        placed[rows] = vectors
        out = {"alone": _near_share(placed, first[alone], second[alone])}
        if not drawn:
            out["mixed"] = _near_share(placed, first[natural], second[natural])
            return out
        shares = []
        for use in draws:
            mixed = np.where(use[:, None], placed, ref_all)
            one = alone & (use[first] ^ use[second])
            shares.append(_near_share(mixed, first[one], second[one]))
        out["mixed"] = float(np.nanmean(shares))
        return out

    reference = cases(ref_all[rows])
    ref_anchor = ref_all[rows]
    paths = {
        side: _RidgePath(new[mask], ref_anchor[mask] - new[mask])
        for side, mask in (("a", in_a), ("b", ~in_a))
    }

    def report(vectors: np.ndarray) -> dict:
        got = cases(vectors)
        got["worst_miss"] = max(abs(got[c] - reference[c]) for c in ("alone", "mixed"))
        got["location_median"] = float(np.median(1.0 - np.einsum("ij,ij->i", vectors, ref_anchor)))
        return got

    strengths = {}
    for strength in menu:
        corrected = new.copy()
        for side, train, test in (("a", in_a, ~in_a), ("b", ~in_a, in_a)):
            weights, offset = paths[side].solve(alpha_for(strength, int(train.sum())))
            corrected[test] = unit(new[test] + new[test] @ weights + offset)
        strengths[strength] = report(corrected)

    picked = min(menu, key=lambda s: (round(strengths[s]["worst_miss"], 2), -s))
    return {
        "picked": picked,
        "reference": reference,
        "uncorrected": report(new),
        "strengths": strengths,
        "videos": len(new),
        "pairs_alone": int(alone.sum()),
        "pairs_mixed": int(alone.sum() if drawn else natural.sum()),
        "mixed_drawn": drawn,
    }


def tell_apart(
    new: np.ndarray, ref: np.ndarray, groups: np.ndarray, strength: float | None, seed: int = 3
) -> float:
    """How well a linear classifier tells corrected vectors from the reference's.

    Three groups of participants take turns: the correction is fitted on the
    first, the classifier is trained on the second, and it is scored on the
    third. Fitting and scoring on the same videos would hide what is left.

    Args:
        new: The version's vectors of the anchor videos (centred, unit length).
        ref: The reference's vectors of the same videos.
        groups: The participant each anchor video belongs to.
        strength: The strength to test; None scores the uncorrected vectors.
        seed: Seed of the three-way split.

    Returns:
        The mean score over the three turns (0.5 = cannot tell, 1.0 = always).
    """
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score

    new = new.astype(np.float64)
    ref = ref.astype(np.float64)
    names = sorted({str(g) for g in groups})
    if len(names) < 3:
        raise ValueError("The anchor videos must come from at least three participants")
    turn = dict(zip(np.random.RandomState(seed).permutation(names), np.arange(len(names)) % 3))
    fold = np.array([turn[str(g)] for g in groups])
    scores = []
    for k in range(3):
        a, b, c = (fold == (k + shift) % 3 for shift in range(3))
        if strength is None:
            train, test = new[b], new[c]
        else:
            weights, offset = _RidgePath(new[a], ref[a] - new[a]).solve(
                alpha_for(strength, int(a.sum()))
            )
            train = unit(new[b] + new[b] @ weights + offset)
            test = unit(new[c] + new[c] @ weights + offset)
        model = LogisticRegression(C=1.0, max_iter=300).fit(
            np.vstack([ref[b], train]), np.r_[np.zeros(int(b.sum())), np.ones(int(b.sum()))]
        )
        scores.append(
            roc_auc_score(
                np.r_[np.zeros(int(c.sum())), np.ones(int(c.sum()))],
                model.decision_function(np.vstack([ref[c], test])),
            )
        )
    return float(np.mean(scores))


def accept(
    new: np.ndarray,
    rows: np.ndarray,
    universe: np.ndarray,
    groups: np.ndarray,
    pairs: tuple[np.ndarray, np.ndarray],
    centre: np.ndarray,
    version: str,
    reference: str,
    menu=STRENGTH_MENU,
) -> tuple[Correction, dict]:
    """The acceptance check for a version: choose the strength, test it, fit.

    Runs :func:`choose_strength`, then :func:`tell_apart` before and after at
    the chosen strength, then fits the correction on all anchor videos. The
    correction is returned whether or not it passes; ``report["passed"]`` says
    whether the tell-apart score is under :data:`TELL_APART_LIMIT`. A version
    that does not pass should be stored only by a deliberate decision.

    Returns:
        ``(correction, report)``; the report is also on ``correction.checks``.
    """
    rows = np.asarray(rows, dtype=int)
    report = choose_strength(new, rows, universe, groups, pairs, menu=menu)
    ref = universe[rows]
    report["tell_apart_uncorrected"] = tell_apart(new, ref, groups, None)
    report["tell_apart"] = tell_apart(new, ref, groups, report["picked"])
    report["tell_apart_limit"] = TELL_APART_LIMIT
    report["passed"] = bool(report["tell_apart"] < TELL_APART_LIMIT)
    report["participants"] = len({str(g) for g in groups})
    correction = fit(new, ref, report["picked"], centre, version, reference)
    correction.checks = report
    return correction, report


# ---- storage ----------------------------------------------------------------


def _safe(text: str) -> str:
    """A scope or version as a file-name part."""
    return "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in str(text))


def correction_filename(scope: str, version: str) -> str:
    """The file a version's correction is stored in, for one embedding scope."""
    return f"{FILE_PREFIX}{_safe(scope)}__{_safe(version)}.npz"


def _jsonable(value):
    """Plain JSON types from a report that may hold numpy scalars and int keys."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (np.floating, np.integer, np.bool_)):
        return value.item()
    return value


def save(correction: Correction, scope: str) -> str:
    """Store a correction and list it in the manifest.

    ``scope`` names what the vectors are (the embedding model and the text they
    were built from); a correction fitted in one scope means nothing in another.

    Returns:
        The file name it was stored under.
    """
    filename = correction_filename(scope, correction.version)
    buffer = io.BytesIO()
    np.savez_compressed(
        buffer,
        weights=correction.weights.astype(np.float32),
        offset=correction.offset.astype(np.float32),
        centre=correction.centre.astype(np.float64),
    )
    data_io.save_bytes(data=buffer.getvalue(), storage_location=STORE_LOCATION, filename=filename)
    entry = {
        "file": filename,
        "version": correction.version,
        "reference": correction.reference,
        "strength": correction.strength,
        "videos": correction.videos,
        "fitted_at": correction.fitted_at,
        "checks": _jsonable(correction.checks),
    }

    def _mutate(current):
        manifest = current if isinstance(current, dict) else {}
        manifest.setdefault(str(scope), {})[correction.version] = entry
        return manifest

    data_io.update_json(storage_location=STORE_LOCATION, filename=MANIFEST_FILENAME, mutate=_mutate)
    return filename


def manifest(scope: str | None = None) -> dict:
    """The stored corrections: ``{scope: {version: entry}}``, or one scope's."""
    stored = data_io.load_json_optional(storage_location=STORE_LOCATION, filename=MANIFEST_FILENAME)
    stored = stored if isinstance(stored, dict) else {}
    return stored if scope is None else stored.get(str(scope), {})


def load(scope: str, version: str) -> Correction | None:
    """A version's stored correction in one scope, or None when there is none."""
    entry = manifest(scope).get(str(version))
    if not entry:
        return None
    payload = data_io.load_bytes(storage_location=STORE_LOCATION, filename=entry["file"])
    if not payload:
        logger.warning(f"Correction listed but missing: {entry['file']}")
        return None
    with np.load(io.BytesIO(bytes(payload))) as arrays:
        return Correction(
            version=entry["version"],
            reference=entry["reference"],
            weights=arrays["weights"],
            offset=arrays["offset"],
            centre=arrays["centre"],
            strength=float(entry["strength"]),
            videos=int(entry["videos"]),
            fitted_at=entry.get("fitted_at", ""),
            checks=entry.get("checks") or {},
        )


# Rows corrected at a time: a block is rows x dim x 8 bytes while it is worked on.
CORRECT_BLOCK = 8192

# Loaded corrections, by (file, fitted_at): a correction is about 9 MB to read
# and the dense store asks for it once per shard.
_loaded: dict[tuple[str, str], Correction] = {}


def scope_of(model: str, doc_variant: str) -> str:
    """The name of an embedding scope: one embedding model and one text."""
    return f"{model}__doc-{doc_variant}"


def state(doc_variant: str) -> str | None:
    """A short stamp of the corrections stored for one text, or None when there are none.

    It changes whenever a correction for that text is stored again, whatever
    the embedding model, so anything derived from corrected vectors can tell
    that it must be built again.
    """
    suffix = f"__doc-{doc_variant}"
    found = {
        scope: {
            version: [entry.get("file"), entry.get("fitted_at"), entry.get("strength")]
            for version, entry in sorted(versions.items())
        }
        for scope, versions in sorted(manifest().items())
        if scope.endswith(suffix) and versions
    }
    if not found:
        return None
    return hashlib.sha256(json.dumps(found, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _load_cached(scope: str, version: str, entry: dict) -> Correction | None:
    key = (str(entry.get("file")), str(entry.get("fitted_at")))
    if key not in _loaded:
        correction = load(scope, version)
        if correction is None:
            return None
        _loaded[key] = correction
    return _loaded[key]


def correct_stored(raw: np.ndarray, versions, scope: str) -> tuple[np.ndarray, dict]:
    """Correct stored vectors by the corrections kept for their scope, if any.

    What the Hub calls wherever it reads vectors. With no correction stored
    for the scope the matrix is returned as it is, untouched and uncopied.
    Otherwise every row whose annotation version has a correction is
    corrected, and rows of the reference version, of an unknown version, or of
    a version without a correction are left as they are and counted.

    Args:
        raw: Raw vectors, shape ``(n, d)``.
        versions: The annotation version of each row (missing = unknown).
        scope: The embedding scope (:func:`scope_of`).

    Returns:
        ``(vectors, counts)`` as :func:`correct_raw`; ``counts`` is empty when
        nothing is stored for the scope.
    """
    entries = manifest(scope)
    if not entries:
        return raw, {}
    references = {str(e.get("reference")) for e in entries.values()}
    if len(references) != 1:
        raise ValueError(
            f"The corrections stored for {scope} lead to different reference versions: "
            f"{sorted(references)}"
        )
    names = np.asarray(["" if v is None or v is pd.NA or v != v else str(v) for v in versions])
    loaded = {v: _load_cached(scope, v, e) for v, e in entries.items() if (names == v).any()}
    return correct_raw(
        raw,
        names,
        scope,
        references.pop(),
        corrections={v: c for v, c in loaded.items() if c is not None},
        stored_only=True,
    )


def correct_raw(
    raw: np.ndarray,
    versions,
    scope: str,
    reference: str,
    corrections: dict | None = None,
    stored_only: bool = False,
) -> tuple[np.ndarray, dict]:
    """Correct a matrix of raw vectors, each by its own version's correction.

    Rows of the reference version are returned unchanged. Rows of a version
    with no stored correction are also returned unchanged and counted, so the
    caller can refuse to go on or say so.

    Args:
        raw: Raw vectors, shape ``(n, d)``.
        versions: The annotation version of each row, length ``n``.
        scope: The embedding scope the vectors belong to.
        reference: The reference version.
        corrections: Already loaded corrections by version.
        stored_only: Use only ``corrections``; do not look any up.

    Returns:
        ``(vectors, counts)`` with ``counts`` = ``{"reference", "corrected":
        {version: n}, "uncorrected": {version: n}}``. The result keeps the
        input's number type.
    """
    versions = np.asarray([str(v) for v in versions])
    if len(versions) != len(raw):
        raise ValueError("One version per vector is needed")
    out = np.array(raw, copy=True)
    counts = {
        "reference": int((versions == str(reference)).sum()),
        "corrected": {},
        "uncorrected": {},
    }
    loaded = dict(corrections or {})
    for version in sorted(set(versions) - {str(reference)}):
        where = np.flatnonzero(versions == version)
        if version not in loaded and not stored_only:
            loaded[version] = load(scope, version)
        correction = loaded.get(version)
        if correction is None:
            counts["uncorrected"][version] = len(where)
            continue
        if correction.reference != str(reference):
            raise ValueError(
                f"The correction of {version} leads to {correction.reference}, not to {reference}"
            )
        for start in range(0, len(where), CORRECT_BLOCK):
            block = where[start : start + CORRECT_BLOCK]
            out[block] = correction.apply_raw(raw[block]).astype(out.dtype)
        counts["corrected"][version] = len(where)
    return out, counts
