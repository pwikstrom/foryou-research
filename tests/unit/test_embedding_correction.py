"""Corrections that bring annotation versions into one embedding space.

Synthetic vectors: a "version" is the reference turned by a small linear map
plus noise, the way a second annotator's wording shifts an embedding.
"""

import os

import numpy as np
import pytest

import fyp.core.data_io as data_io
from fyp.analysis import embedding_correction as ec

DIM = 24


def _world(n_groups=12, per_group=60, seed=0, shift=0.15):
    """Reference and version vectors of anchor videos in sessions of similar videos."""
    rng = np.random.RandomState(seed)
    centre = rng.normal(size=DIM) * 0.3
    themes = ec.unit(rng.normal(size=(40, DIM)))
    n = n_groups * per_group
    theme = np.repeat(rng.randint(0, 40, size=n // 4), 4)[:n]  # runs of four similar videos
    ref = ec.unit(themes[theme] + rng.normal(size=(n, DIM)) * 0.35)
    turn = np.eye(DIM) + rng.normal(size=(DIM, DIM)) * 0.08
    new = ec.unit(ref @ turn + shift * themes[0] + rng.normal(size=(n, DIM)) * 0.12)
    groups = np.repeat(np.arange(n_groups), per_group)
    first = np.arange(n - 1)
    keep = groups[:-1] == groups[1:]
    return centre, ref, new, groups, (first[keep], first[keep] + 1)


def test_fit_moves_the_version_towards_the_reference():
    centre, ref, new, groups, _ = _world()
    train = groups < 8
    c = ec.fit(new[train], ref[train], strength=30, centre=centre, version="v2", reference="v1")
    before = np.median(1 - np.einsum("ij,ij->i", new[~train], ref[~train]))
    after = np.median(1 - np.einsum("ij,ij->i", c.apply(new[~train]), ref[~train]))
    assert after < before
    assert np.allclose(np.linalg.norm(c.apply(new[~train]), axis=1), 1.0)
    assert c.videos == int(train.sum()) and c.strength == 30


def test_a_strength_means_the_same_whatever_the_number_of_videos():
    assert ec.alpha_for(30, 12000) == 30
    assert ec.alpha_for(30, 24000) == 60


def test_ridge_path_matches_a_direct_solution():
    _, ref, new, _, _ = _world()
    weights, offset = ec._RidgePath(new, ref - new).solve(5.0)
    xc = new - new.mean(0)
    direct = np.linalg.solve(
        xc.T @ xc + 5.0 * np.eye(DIM), xc.T @ ((ref - new) - (ref - new).mean(0))
    )
    assert np.allclose(weights, direct, atol=1e-8)
    assert np.allclose(offset, (ref - new).mean(0) - new.mean(0) @ direct, atol=1e-8)


def test_the_rule_reports_both_cases_and_breaks_ties_towards_the_gentler_strength():
    centre, ref, new, groups, pairs = _world()
    rows = np.arange(len(ref))
    out = ec.choose_strength(new, rows, ref, groups, pairs)
    assert out["mixed_drawn"] is True  # every video has both vectors
    assert out["picked"] in ec.STRENGTH_MENU
    best = min(round(v["worst_miss"], 2) for v in out["strengths"].values())
    tied = [s for s, v in out["strengths"].items() if round(v["worst_miss"], 2) == best]
    assert out["picked"] == max(tied)
    assert set(out["reference"]) == {"alone", "mixed"}


def test_the_mixed_case_uses_real_pairs_when_sessions_hold_enough(monkeypatch):
    centre, ref, new, groups, pairs = _world()
    monkeypatch.setattr(ec, "MIN_MIXED_PAIRS", 50)
    rows = np.arange(0, len(ref), 2)  # every second video has the version's vector
    out = ec.choose_strength(new[rows], rows, ref, groups[rows], pairs)
    assert out["mixed_drawn"] is False and out["pairs_alone"] == 0
    assert out["pairs_mixed"] == len(pairs[0])


def test_correction_makes_the_version_hard_to_tell_apart():
    centre, ref, new, groups, _ = _world(n_groups=15, per_group=120, shift=0.6)
    before = ec.tell_apart(new, ref, groups, None)
    after = ec.tell_apart(new, ref, groups, 10)
    assert before > 0.8 and after < 0.65


def test_accept_returns_a_fitted_correction_with_its_report():
    centre, ref, new, groups, pairs = _world(n_groups=15, per_group=120)
    c, report = ec.accept(new, np.arange(len(ref)), ref, groups, pairs, centre, "v2", "v1")
    assert c.strength == report["picked"] and c.checks is report
    assert report["passed"] == (report["tell_apart"] < ec.TELL_APART_LIMIT)
    assert report["participants"] == 15


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(
        data_io,
        "resolve_paths",
        lambda storage_location="cache", filename="": (
            os.path.join(tmp_path, filename),
            None,
            "local",
            None,
        ),
    )
    return tmp_path


def test_store_load_and_correct_raw_vectors_by_version(store):
    centre, ref, new, groups, pairs = _world()
    c = ec.fit(new, ref, 30, centre, "v2", "v1")
    c.checks = {"picked": np.int64(30), "strengths": {30: {"worst_miss": np.float64(0.1)}}}
    ec.save(c, "model-a/text-h")
    assert ec.load("model-a/text-h", "v3") is None and ec.load("other-scope", "v2") is None
    back = ec.load("model-a/text-h", "v2")
    assert (
        np.allclose(back.weights, c.weights) and back.checks["strengths"]["30"]["worst_miss"] == 0.1
    )

    radius = np.linspace(0.5, 2.0, 30)[:, None]
    raw = (centre + radius * new[:30]).astype(np.float32)
    versions = ["v1"] * 10 + ["v2"] * 10 + ["v3"] * 10
    out, counts = ec.correct_raw(raw, versions, "model-a/text-h", reference="v1")
    assert counts == {"reference": 10, "corrected": {"v2": 10}, "uncorrected": {"v3": 10}}
    assert np.array_equal(out[:10], raw[:10]) and np.array_equal(out[20:], raw[20:])
    # The corrected raw vector has the corrected direction at its own distance from the centre.
    assert np.allclose(ec.directional(out[10:20], centre), c.apply(new[10:20]), atol=1e-5)
    assert np.allclose(np.linalg.norm(out[10:20] - centre, axis=1), radius[10:20, 0], atol=1e-4)


def test_a_correction_towards_another_reference_is_refused(store):
    centre, ref, new, _, _ = _world()
    ec.save(ec.fit(new, ref, 30, centre, "v2", "v1"), "s")
    with pytest.raises(ValueError):
        ec.correct_raw(new[:3].astype(np.float32), ["v2"] * 3, "s", reference="v9")
