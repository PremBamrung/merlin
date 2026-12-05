"""Groups of takes: several authors on one specific subject, found live.

Nothing is stored except the names. Two read paths, both from the stored item
vectors (one per item, `embeddings` table) via `merlin.core.vectors`:

- `home_groups()`: the home page's "Compare N takes on …" chips. Starts from
  the items the home is about (new since the last visit, or unread), pulls in
  their nearest items from the whole library, and groups that set. A group is
  kept when it has enough items, several authors, and at least one of the
  starting items. Clicking a chip opens a chat scoped to its items, where the
  agent does the comparing.
- `related()`: the Reader's "Related" panel, the nearest items by other
  authors.

Groups are named by a cheap LLM call, cached in `app_state` by the group's
exact set of items. The call runs in the background, and a group stays
hidden until it lands. The whole module is inert without an embedding
provider. Framework-agnostic; returns plain dicts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
import hashlib
import json
import threading
import time

import numpy as np
from pydantic import BaseModel, Field

from merlin.core import tunables, vectors
from merlin.core.logging import logger
from merlin.db.engine import SessionFactory
from merlin.db.repositories.vectors import VectorRepository

# Most items a chat may be scoped to (also the cap on a group's size).
MAX_SCOPE = 20
# Chips on the home page.
HOME_GROUPS = 2
# Starting items considered, and nearest neighbours pulled in for each.
ANCHOR_LIMIT = 100
_NEIGHBOURS = 15
# Reader "Related" panel size.
RELATED_LIMIT = 5

_NAMES_KEY = "group_names"
_NAMES_KEPT = 200
_NAME_SUMMARY_CHARS = 300
# After a failed naming call, wait this long before trying that group again.
_NAME_RETRY_S = 600.0


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def embedding_model() -> str | None:
    """The model the current vectors are built with, or None when no embedding
    provider is configured (grouping is then off)."""
    from merlin.rag.embeddings import get_embedder

    embedder = get_embedder()
    return embedder.model if embedder.enabled else None


def _threshold() -> float:
    return float(tunables.get("group_threshold"))


def _related_threshold() -> float:
    return float(tunables.get("related_threshold"))


def _min_items() -> int:
    return int(tunables.get("group_min_items"))


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


def author_key(author: str | None) -> str | None:
    """Authors compared case- and space-insensitively; blank = unknown."""
    key = (author or "").strip().lower()
    return key or None


def passes_author_rule(authors: list[str | None]) -> bool:
    """A group needs ≥ 2 different authors, and no author may have more than
    half its items (a channel's own series is not several takes)."""
    counts = Counter(a for a in authors if a)
    if len(counts) < 2:
        return False
    return max(counts.values()) * 2 <= len(authors)


def group_key(item_ids: list[str]) -> str:
    """A stable key for a set of items (order doesn't matter)."""
    return hashlib.sha1("|".join(sorted(item_ids)).encode()).hexdigest()[:16]


def _parse_vector(raw: str | None) -> list[float] | None:
    try:
        vec = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return vec if isinstance(vec, list) and vec else None


# --------------------------------------------------------------------------- #
# The whole-library matrix (cached)
# --------------------------------------------------------------------------- #

# Loading every vector (~2.5k × 1024 floats as JSON) takes a few hundred ms,
# so the matrix is kept in memory. It reloads when the vector count or highest
# rowid moves (an item embedded or deleted) or after `_MATRIX_TTL` seconds
# (picks up re-embedded items).
_MATRIX_TTL = 600.0
_matrix_lock = threading.Lock()
_matrix_cache: dict = {}


def _load(session, model: str) -> dict:
    ids: list[str] = []
    rows: list[list[float]] = []
    authors: list[str | None] = []
    dim: int | None = None
    for item_id, raw, author in VectorRepository.item_vectors(session, model):
        vec = _parse_vector(raw)
        if vec is None or (dim is not None and len(vec) != dim):
            continue
        dim = len(vec)
        ids.append(item_id)
        rows.append(vec)
        authors.append(author_key(author))
    return {
        "ids": ids,
        "x": vectors.to_matrix(rows),
        "authors": authors,
        "index": {i: k for k, i in enumerate(ids)},
    }


def _matrix(session, model: str) -> dict:
    sig = (model, *VectorRepository.signature(session, model))
    with _matrix_lock:
        if (
            _matrix_cache.get("sig") != sig
            or time.monotonic() - _matrix_cache.get("at", 0.0) > _MATRIX_TTL
        ):
            _matrix_cache.clear()
            _matrix_cache.update(_load(session, model), sig=sig, at=time.monotonic())
        return _matrix_cache


# --------------------------------------------------------------------------- #
# Naming (LLM, cached, in the background)
# --------------------------------------------------------------------------- #


class _GroupName(BaseModel):
    group: int = Field(description="The GROUP number this answer is for.")
    label: str = Field(
        description="2-5 words naming the specific shared subject: a product, "
        "release, event, person or question (e.g. 'DeepSeek Harness', "
        "'Rainy 75 keyboard'). Never a broad category like 'AI' or 'Gaming'."
    )
    keep: bool = Field(
        default=True,
        description="false when the items don't share one specific subject "
        "(only a broad theme, a format, or a channel's series).",
    )
    drop: list[int] = Field(
        default_factory=list,
        description="Numbers of the items in this group that are NOT about the "
        "shared subject. Empty when they all belong.",
    )


class _GroupNames(BaseModel):
    groups: list[_GroupName] = Field(default_factory=list)


_NAME_SYSTEM = (
    "You organise a personal knowledge base of videos and articles. Each GROUP "
    "below was put together automatically because its items look like they "
    "cover the same specific subject, from different authors.\n\n"
    "For every group:\n"
    "- label: 2-5 words naming that specific subject (a product, a release, an "
    "event, a person, a question). Not a broad category. Use the language most "
    "of the items are written in.\n"
    "- keep: false when the items don't really share one specific subject.\n"
    "- drop: the numbers of items that are off-subject (empty if none).\n"
    "Answer once for every group, using its GROUP number."
)


def _name_prompt(groups: list[list[dict]]) -> str:
    blocks = []
    for g, members in enumerate(groups, start=1):
        lines = [f"GROUP {g}:"]
        for n, m in enumerate(members, start=1):
            date = m["published_at"][:10] if m.get("published_at") else "undated"
            summary = " ".join((m.get("summary") or "").split())
            lines.append(
                f"  [{n}] {m.get('title') or '(untitled)'} — "
                f"{m.get('author') or 'unknown'} — {date}\n"
                f"      {summary[:_NAME_SUMMARY_CHARS]}"
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def name_groups(groups: list[list[dict]]) -> list[dict] | None:
    """Name groups with one LLM call. Each group is a list of member dicts
    (id, title, author, published_at, summary). Returns one
    `{label, keep, drop}` per group, in order (`drop` = item ids), with None
    for a group the model skipped; None overall when the call fails."""
    from merlin.services.classify import _run_structured

    try:
        parsed = _run_structured(
            _GroupNames, _NAME_SYSTEM, _name_prompt(groups), surface="group_name"
        )
        resp = (
            parsed
            if isinstance(parsed, _GroupNames)
            else _GroupNames.model_validate(parsed)
        )
    except Exception:
        logger.warning("Group naming failed", exc_info=True)
        return None

    by_group = {g.group: g for g in resp.groups}
    out: list[dict] = []
    for g, members in enumerate(groups, start=1):
        a = by_group.get(g)
        label = (a.label or "").strip() if a else ""
        if not a or not label:
            out.append(None)
            continue
        out.append(
            {
                "label": label[:200],
                "keep": bool(a.keep),
                "drop": [
                    members[n - 1]["id"] for n in a.drop if 1 <= n <= len(members)
                ],
            }
        )
    return out


_names_lock = threading.Lock()
_naming: set[str] = set()  # keys being named right now
_failed_at: dict[str, float] = {}


def _spawn(fn: Callable[[], None]) -> None:
    """Run `fn` off the request thread (tests swap this for a direct call)."""
    threading.Thread(target=fn, daemon=True, name="group-naming").start()


def _cached_names() -> dict:
    from merlin.db.repositories.app_state import AppStateRepository

    with SessionFactory() as session:
        names = AppStateRepository.get(session, _NAMES_KEY)
    return names if isinstance(names, dict) else {}


def _save_names(new: dict[str, dict]) -> None:
    from merlin.db.repositories.app_state import AppStateRepository

    with _names_lock, SessionFactory() as session:
        names = AppStateRepository.get(session, _NAMES_KEY) or {}
        names.update(new)
        # Keep the newest entries only.
        kept = sorted(names.items(), key=lambda kv: kv[1].get("at", ""))[-_NAMES_KEPT:]
        AppStateRepository.set(session, _NAMES_KEY, dict(kept))
        session.commit()


def _name_in_background(pending: dict[str, list[dict]]) -> None:
    """Name the `pending` groups (key → members) unless they're already being
    named or failed recently; the names land in the cache for the next load."""
    now = time.monotonic()
    with _names_lock:
        todo = {
            k: m
            for k, m in pending.items()
            if k not in _naming
            and now - _failed_at.get(k, -_NAME_RETRY_S) >= _NAME_RETRY_S
        }
        _naming.update(todo)
    if not todo:
        return

    def work() -> None:
        keys = list(todo)
        try:
            answers = name_groups([todo[k] for k in keys])
            at = datetime.now(UTC).isoformat()
            done = {
                k: {**a, "at": at}
                for k, a in zip(keys, answers or [None] * len(keys), strict=True)
                if a is not None
            }
            if done:
                _save_names(done)
            with _names_lock:
                for k in keys:
                    if k not in done:
                        _failed_at[k] = time.monotonic()
        except Exception:
            logger.warning("Saving group names failed", exc_info=True)
        finally:
            with _names_lock:
                _naming.difference_update(keys)

    _spawn(work)


# --------------------------------------------------------------------------- #
# Read paths
# --------------------------------------------------------------------------- #


def _naive_utc(value: datetime | None) -> datetime:
    """Sortable: stored timestamps are naive UTC, but some rows carry a zone."""
    if value is None:
        return datetime.min
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _brief(item) -> dict:
    return {
        "id": item.id,
        "title": item.title,
        "author": item.author,
        "published_at": _iso(item.published_at),
        "summary": item.summary,
        "surfaced_at": item.surfaced_at,
    }


def _candidate_groups(session, model: str, anchor_ids: list[str]) -> list[list[str]]:
    """Groups (item ids) around the `anchor_ids`, best first: most anchors,
    then biggest. Each passes the size and author rules and holds an anchor."""
    m = _matrix(session, model)
    anchors = [m["index"][i] for i in anchor_ids[:ANCHOR_LIMIT] if i in m["index"]]
    if not anchors or m["x"].shape[0] < 2:
        return []
    th, min_items = _threshold(), _min_items()
    x = m["x"]

    cand = set(anchors)
    for row in x[anchors] @ x.T:
        near = np.nonzero(row >= th)[0]
        if len(near) > _NEIGHBOURS:
            near = near[np.argsort(-row[near])[:_NEIGHBOURS]]
        cand.update(near.tolist())
    rows = sorted(cand)
    anchor_set = set(anchors)

    found: list[tuple[int, int, list[str]]] = []
    for grp in vectors.group(x[rows], th):
        members = [rows[k] for k in grp]
        if len(members) < min_items:
            continue
        if not passes_author_rule([m["authors"][j] for j in members]):
            continue
        new = sum(1 for j in members if j in anchor_set)
        if new:
            found.append((new, len(members), [m["ids"][j] for j in members]))
    found.sort(key=lambda f: (f[0], f[1]), reverse=True)
    return [ids for _, _, ids in found]


def home_groups(anchor_ids: list[str], limit: int = HOME_GROUPS) -> dict:
    """The home page's group chips: `{groups, pending}`.

    `groups` are named groups only, best first: `{key, label, item_ids,
    count, authors, new_count}`. `anchor_ids` are the items the home is about
    (new since the last visit, or unread); `new_count` is how many of them a
    group holds; `item_ids` are newest first, at most `MAX_SCOPE`.

    A group seen for the first time is named in the background and shows up
    on a later load, once its name is back (and only if the LLM says it's
    one subject). `pending` is true while such a name is being made, so the
    client knows to look again. Empty without an embedding provider.
    """
    empty = {"groups": [], "pending": False}
    model = embedding_model()
    if model is None or not anchor_ids:
        return empty
    min_items = _min_items()
    anchor_set = set(anchor_ids)

    with SessionFactory() as session:
        groups = _candidate_groups(session, model, anchor_ids)
        if not groups:
            return empty
        rows = {
            i.id: _brief(i)
            for i in VectorRepository.completed_items(
                session, [i for g in groups for i in g]
            )
        }

    names = _cached_names()
    out: list[dict] = []
    unnamed: dict[str, list[dict]] = {}
    for ids in groups:
        if len(out) >= limit:
            break
        members = sorted(
            (rows[i] for i in ids if i in rows),
            key=lambda r: (_naive_utc(r["surfaced_at"]), r["id"]),
            reverse=True,
        )[:MAX_SCOPE]
        key = group_key([r["id"] for r in members])
        entry = names.get(key)
        if entry is None:
            if len(unnamed) < limit + 2:  # one small naming call at a time
                unnamed[key] = members
            continue
        if not entry.get("keep", True):
            continue
        dropped = set(entry.get("drop") or [])
        members = [r for r in members if r["id"] not in dropped]
        if len(members) < min_items or not passes_author_rule(
            [author_key(r["author"]) for r in members]
        ):
            continue
        out.append(
            {
                "key": key,
                "label": entry["label"],
                "item_ids": [r["id"] for r in members],
                "count": len(members),
                "authors": len({author_key(r["author"]) for r in members} - {None}),
                "new_count": sum(1 for r in members if r["id"] in anchor_set),
            }
        )

    pending = False
    if unnamed:
        _name_in_background(unnamed)
        with _names_lock:
            pending = any(k in _naming for k in unnamed)
    return {"groups": out, "pending": pending}


def related(item_id: str, limit: int = RELATED_LIMIT) -> dict | None:
    """The Reader's "Related" panel: up to `limit` nearest items by *other*
    authors above the related threshold, best first (each with its
    `similarity`). `{items: []}` when there's nothing close or no vectors;
    None when the item doesn't exist."""
    from merlin.db.repositories.knowledge import KnowledgeItemRepository
    from merlin.db.repositories.topics import TopicRepository
    from merlin.services.library import serialize_item

    with SessionFactory() as session:
        if KnowledgeItemRepository.get_by_id(session, item_id) is None:
            return None
        model = embedding_model()
        if model is None:
            return {"items": []}
        m = _matrix(session, model)
        k = m["index"].get(item_id)
        if k is None:
            return {"items": []}
        floor = _related_threshold()
        own = m["authors"][k]
        sims = m["x"] @ m["x"][k]
        picks: list[tuple[str, float]] = []
        for j in np.argsort(-sims):
            sim = float(sims[j])
            if sim < floor or len(picks) >= limit:
                break
            if j == k or (own is not None and m["authors"][j] == own):
                continue
            picks.append((m["ids"][j], sim))
        if not picks:
            return {"items": []}
        rows = {
            i.id: i
            for i in VectorRepository.completed_items(session, [p[0] for p in picks])
        }
        assignments = TopicRepository.assignments_for_items(session, list(rows))
        return {
            "items": [
                {
                    **serialize_item(rows[i], topics=assignments.get(i, [])),
                    "similarity": round(sim, 4),
                }
                for i, sim in picks
                if i in rows
            ]
        }


def scope_items(item_ids: list[str]) -> list[dict]:
    """What a chat scoped to `item_ids` needs to know up front: each existing
    completed item's id, title, author and date, in the given order, at most
    `MAX_SCOPE`. Unknown ids are dropped."""
    wanted = list(dict.fromkeys(str(i) for i in item_ids))[:MAX_SCOPE]
    with SessionFactory() as session:
        rows = {i.id: i for i in VectorRepository.completed_items(session, wanted)}
    return [
        {
            "id": i,
            "title": rows[i].title,
            "author": rows[i].author,
            "published_at": _iso(rows[i].published_at),
        }
        for i in wanted
        if i in rows
    ]
