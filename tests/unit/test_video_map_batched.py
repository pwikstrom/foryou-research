"""The map's batched reduction (decision 0035) against the whole-matrix one.

With the PCA sample set to the whole corpus the batched path must give the
whole-matrix result (the same 50 numbers up to each direction's sign, the same
typicality); with a smaller sample the sample must be fixed by video id.
"""

import numpy as np

import fyp.analysis.video_map as video_map


def _corpus(n=3000, dim=64, seed=0):
    # Ten real directions of decreasing strength plus a little noise, so the
    # ten PCA directions are well defined.
    rng = np.random.default_rng(seed)
    latent = rng.normal(size=(n, 10)) * np.linspace(4.0, 1.5, 10)
    basis = np.linalg.qr(rng.normal(size=(dim, 10)))[0].T
    matrix = (latent @ basis + 0.05 * rng.normal(size=(n, dim)) + 2.0).astype(np.float32)
    return [f"v{i}" for i in range(n)], matrix


def _batched(ids, matrix, sample_size, batch=257):
    return video_map.reduce_batched(
        len(ids),
        lambda pos: matrix[pos].copy(),
        matrix.astype(np.float64).mean(axis=0),
        video_map.pca_sample_mask(ids, sample_size),
        10,
        batch_size=batch,
    )


def test_whole_corpus_sample_gives_the_whole_matrix_result():
    ids, matrix = _corpus()
    reduced, typicality = _batched(ids, matrix, sample_size=len(ids))
    want = video_map._reduce(matrix, 10)
    signs = np.sign((reduced * want).sum(axis=0))
    np.testing.assert_allclose(reduced * signs, want, atol=2e-3)
    np.testing.assert_allclose(typicality, video_map._typicality(matrix), atol=1e-5)


def test_typicality_is_exact_whatever_the_sample():
    ids, matrix = _corpus()
    _, typicality = _batched(ids, matrix, sample_size=500)
    np.testing.assert_allclose(typicality, video_map._typicality(matrix), atol=1e-5)


def test_a_sample_keeps_the_neighbourhoods():
    ids, matrix = _corpus()
    small, _ = _batched(ids, matrix, sample_size=600)
    full = video_map._reduce(matrix, 10)

    def nearest(m, k=10):
        d = ((m[:300, None, :] - m[None, :, :]) ** 2).sum(-1)
        return np.argsort(d, axis=1)[:, 1 : k + 1]

    kept = np.mean([len(set(a) & set(b)) / 10 for a, b in zip(nearest(small), nearest(full))])
    assert kept > 0.8


def test_the_sample_is_fixed_by_video_id():
    ids = [f"id{i}" for i in range(1000)]
    mask = video_map.pca_sample_mask(ids, 100)
    assert mask.sum() == 100
    shuffled = list(reversed(ids))
    again = video_map.pca_sample_mask(shuffled, 100)
    assert {i for i, m in zip(ids, mask) if m} == {i for i, m in zip(shuffled, again) if m}
    assert video_map.pca_sample_mask(ids, 5000).all()


def test_batch_size_does_not_change_the_result():
    ids, matrix = _corpus(n=1200)
    a = _batched(ids, matrix, sample_size=400, batch=97)
    b = _batched(ids, matrix, sample_size=400, batch=1200)
    np.testing.assert_allclose(a[0], b[0], atol=1e-5)
    np.testing.assert_allclose(a[1], b[1], atol=1e-6)
