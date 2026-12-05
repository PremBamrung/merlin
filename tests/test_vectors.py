"""Unit tests for merlin/core/vectors.py — the grouping maths."""

from __future__ import annotations

import numpy as np

from merlin.core import vectors


def _unit(*xs: float) -> list[float]:
    v = np.asarray(xs, dtype=np.float64)
    return (v / np.linalg.norm(v)).tolist()


def test_normalize_rows_and_zero_row():
    x = vectors.normalize(np.asarray([[3.0, 4.0], [0.0, 0.0]]))
    assert np.allclose(x[0], [0.6, 0.8])
    assert np.allclose(x[1], [0.0, 0.0])  # no division by zero


def test_to_matrix_empty():
    assert vectors.to_matrix([]).shape == (0, 0)


def test_centroid_is_unit_length():
    x = vectors.to_matrix([_unit(1, 0), _unit(0, 1)])
    c = vectors.centroid(x)
    assert np.isclose(np.linalg.norm(c), 1.0)
    assert np.allclose(c, _unit(1, 1))


def test_components_ignores_diagonal_and_threshold():
    sim = np.asarray(
        [
            [1.0, 0.9, 0.1],
            [0.9, 1.0, 0.2],
            [0.1, 0.2, 1.0],
        ]
    )
    comps = sorted(vectors.components(sim, 0.8))
    assert comps == [[0, 1], [2]]


def test_average_link_does_not_chain_through_a_bridge():
    # A = {0,1}, B = {3,4}; item 2 is a bridge close to one member of each.
    # Single-link at 0.8 would chain all five; average-link keeps A and B apart.
    sim = np.asarray(
        [
            [1.00, 0.95, 0.85, 0.30, 0.30],
            [0.95, 1.00, 0.70, 0.30, 0.30],
            [0.85, 0.70, 1.00, 0.70, 0.85],
            [0.30, 0.30, 0.70, 1.00, 0.95],
            [0.30, 0.30, 0.85, 0.95, 1.00],
        ]
    )
    assert len(vectors.components(sim, 0.8)) == 1  # one chained component
    clusters = sorted(vectors.average_link(sim, 0.8), key=len, reverse=True)
    # The bridge's mean similarity to either side is 0.775 < 0.8: it stays alone.
    assert sorted(map(sorted, clusters)) == [[0, 1], [2], [3, 4]]


def test_group_returns_only_multi_item_groups():
    x = vectors.to_matrix(
        [
            _unit(1, 0.01, 0),
            _unit(1, 0.02, 0),
            _unit(1, 0.03, 0),
            _unit(0, 1, 0),
            _unit(0, 0, 1),
        ]
    )
    groups = vectors.group(x, 0.9)
    assert groups == [[0, 1, 2]]


def test_group_too_few_rows():
    assert vectors.group(vectors.to_matrix([_unit(1, 0)]), 0.5) == []
