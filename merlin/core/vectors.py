"""Vector maths for groups of takes: normalising, cosine similarity, grouping.

Pure numpy, no DB and no I/O, so it's unit-tested on its own. The item vectors
come from the `embeddings` table (one per item); this module never fetches
them.

Grouping is a two-step pass, settled by the threshold spike
(docs/STORIES_PLAN.md §3.4):

1. **Connected components** over the edges where cosine ≥ threshold. Cheap,
   and it splits the corpus into independent pieces.
2. **Average-link merging inside each component**: two sub-groups merge only
   while their *mean* pairwise similarity stays ≥ threshold. Single-link alone
   lets one "bridge" item chain two subjects into a blob (the spike saw a
   29-item blob at 0.70); average-link doesn't.
"""

from __future__ import annotations

import numpy as np


def to_matrix(vectors: list[list[float]]) -> np.ndarray:
    """Stack equal-length vectors into an L2-normalised float32 matrix."""
    if not vectors:
        return np.zeros((0, 0), dtype=np.float32)
    return normalize(np.asarray(vectors, dtype=np.float32))


def normalize(x: np.ndarray) -> np.ndarray:
    """L2-normalise each row (or a single vector). Zero rows stay zero."""
    if x.ndim == 1:
        n = float(np.linalg.norm(x))
        return x / n if n > 0 else x
    norms = np.linalg.norm(x, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return x / norms


def centroid(x: np.ndarray) -> np.ndarray:
    """The normalised mean of normalised rows: a story's direction."""
    return normalize(x.mean(axis=0))


def components(sim: np.ndarray, threshold: float) -> list[list[int]]:
    """Connected components of the graph whose edges are `sim ≥ threshold`
    (the diagonal is ignored). Singletons included, each component sorted."""
    n = sim.shape[0]
    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    rows, cols = np.nonzero(np.triu(sim >= threshold, k=1))
    for a, b in zip(rows.tolist(), cols.tolist(), strict=True):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def average_link(sim: np.ndarray, threshold: float) -> list[list[int]]:
    """Agglomerative clustering with average linkage on a similarity matrix.

    Starts with every row on its own and repeatedly merges the two clusters
    with the highest mean pairwise similarity, while that mean is ≥
    `threshold`. Cluster-to-cluster means are kept up to date with the
    Lance-Williams update, so each merge is O(n). Returns the clusters
    (singletons included), each sorted.
    """
    n = sim.shape[0]
    if n == 0:
        return []
    m = sim.astype(np.float64, copy=True)
    np.fill_diagonal(m, -np.inf)
    sizes = np.ones(n)
    members: list[list[int]] = [[i] for i in range(n)]

    while True:
        flat = int(np.argmax(m))
        i, j = divmod(flat, n)
        if not m[i, j] >= threshold:  # also stops on -inf (nothing left)
            break
        merged = (sizes[i] * m[i] + sizes[j] * m[j]) / (sizes[i] + sizes[j])
        m[i, :] = merged
        m[:, i] = merged
        m[i, i] = -np.inf
        m[j, :] = -np.inf
        m[:, j] = -np.inf
        sizes[i] += sizes[j]
        members[i].extend(members[j])
        members[j] = []

    return [sorted(c) for c in members if c]


def group(x: np.ndarray, threshold: float) -> list[list[int]]:
    """Groups of ≥ 2 rows of the normalised matrix `x`: connected components
    at `threshold`, each split by average-link at the same threshold. Indices
    refer to rows of `x`."""
    if x.shape[0] < 2:
        return []
    sim = x @ x.T
    out: list[list[int]] = []
    for comp in components(sim, threshold):
        if len(comp) < 2:
            continue
        idx = np.asarray(comp)
        for sub in average_link(sim[np.ix_(idx, idx)], threshold):
            if len(sub) >= 2:
                out.append([comp[k] for k in sub])
    return out
