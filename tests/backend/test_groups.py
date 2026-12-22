"""Backend tests for groups of takes (services/groups.py): the home page's
"Compare N takes" chips, their cached LLM names, the Reader's "Related" panel
and the chat scoped to a set of items.

Real service → temp-SQLite path. Embeddings are hand-built synthetic vectors;
the naming LLM call is stubbed at `classify._run_structured` and runs inline
instead of on a background thread.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json

import numpy as np
import pytest

from merlin.services import groups

MODEL = "test-model"
DIM = 8


@pytest.fixture(autouse=True)
def _vectors_on(monkeypatch):
    """Pretend an embedding provider is configured (conftest forces 'none'),
    and name groups inline so a test sees the result."""
    monkeypatch.setattr(groups, "embedding_model", lambda: MODEL)
    monkeypatch.setattr(groups, "_matrix_cache", {})
    monkeypatch.setattr(groups, "_naming", set())
    monkeypatch.setattr(groups, "_failed_at", {})
    monkeypatch.setattr(groups, "_spawn", lambda fn: fn())


@pytest.fixture
def names(monkeypatch):
    """Stub the naming call. Set `names.answer` to a function of the prompt
    returning `[{group, label, keep?, drop?}]`; default: "Subject <n>"."""
    from merlin.services import classify

    class Stub:
        calls: list[str] = []

        @staticmethod
        def answer(prompt: str) -> list[dict]:
            n = prompt.count("GROUP ")
            return [{"group": g, "label": f"Subject {g}"} for g in range(1, n + 1)]

    Stub.calls = []

    def fake(schema, system, user, *, surface):
        assert surface == "group_name"
        Stub.calls.append(user)
        return schema.model_validate({"groups": Stub.answer(user)})

    monkeypatch.setattr(classify, "_run_structured", fake)
    return Stub


def _vec(axis: int, jitter: float = 0.0, jitter_axis: int | None = None) -> list:
    """A unit vector along `axis`, nudged towards `jitter_axis`."""
    v = np.zeros(DIM)
    v[axis] = 1.0
    if jitter:
        v[(axis + 1) % DIM if jitter_axis is None else jitter_axis] = jitter
    return (v / np.linalg.norm(v)).tolist()


_BASE = datetime(2026, 11, 1, 12, 0)


@pytest.fixture
def item(make_item):
    """Insert an item with a stored vector; returns its id. Later items are
    surfaced later (newer)."""
    from merlin.db.engine import SessionFactory
    from merlin.db.models import Embedding

    counter = {"n": 0}

    def _make(vec, author="Channel", title=None, model=MODEL, **kw) -> str:
        counter["n"] += 1
        n = counter["n"]
        when = _BASE + timedelta(hours=n)
        kw.setdefault("published_at", when)
        kw.setdefault("ingested_at", when)
        item_id = make_item(
            title=title or f"Video {n}", author=author, channel=author, **kw
        )
        with SessionFactory() as s:
            s.add(
                Embedding(
                    knowledge_item_id=item_id,
                    chunk_index=0,
                    chunk_text="x",
                    embedding=json.dumps(vec),
                    embedding_model=model,
                )
            )
            s.commit()
        return item_id

    return _make


def _cluster(item, axis: int, authors: list[str], **kw) -> list[str]:
    """One item per author, all very close to `axis` (pairwise sim ≈ 0.99)."""
    return [
        item(_vec(axis, 0.05 * (k + 1)), author=a, **kw) for k, a in enumerate(authors)
    ]


# --- home_groups ------------------------------------------------------------


def _shown(anchor_ids: list[str]) -> list[dict]:
    """The chips once named: the first load names new groups (inline here),
    the second shows them."""
    groups.home_groups(anchor_ids)
    return groups.home_groups(anchor_ids)["groups"]


def test_group_found_around_a_new_item_pulls_in_older_takes(item, names):
    old = _cluster(item, 0, ["A", "B"])
    new = item(_vec(0, 0.2), author="C", title="Newest take")

    # First sight: hidden until named; the name is asked for (inline here).
    assert groups.home_groups([new]) == {"groups": [], "pending": False}
    assert len(names.calls) == 1 and "GROUP 1:" in names.calls[0]

    g = groups.home_groups([new])["groups"][0]
    assert g["label"] == "Subject 1"
    # Newest first; only the new item counts as new.
    assert g["item_ids"] == [new, *reversed(old)]
    assert (g["count"], g["authors"], g["new_count"]) == (3, 3, 1)
    groups.home_groups([new])
    assert len(names.calls) == 1  # cached, no second call


def test_pending_while_a_name_is_being_made(item, names, monkeypatch):
    jobs = []
    monkeypatch.setattr(groups, "_spawn", jobs.append)  # never runs
    ids = _cluster(item, 0, ["A", "B", "C"])
    assert groups.home_groups(ids) == {"groups": [], "pending": True}
    jobs[0]()  # the name lands
    out = groups.home_groups(ids)
    assert out["pending"] is False and out["groups"][0]["label"] == "Subject 1"


def test_no_group_without_a_new_item_in_it(item, names):
    _cluster(item, 0, ["A", "B", "C"])
    lone = item(_vec(4), author="D")
    assert _shown([lone]) == []


def test_group_rules_size_and_authors(item, names):
    pair = _cluster(item, 0, ["A", "B"])
    assert _shown(pair) == []  # below the 3-item minimum

    series = _cluster(item, 2, ["S", "S", "S", "T"])
    assert _shown(series) == []  # one channel holds most of it


def test_groups_ranked_by_new_items_then_size_and_limited(item, names):
    a = _cluster(item, 0, ["A", "B", "C", "D"])
    b = _cluster(item, 2, ["E", "F", "G"])
    c = _cluster(item, 4, ["H", "I", "J"])
    out = _shown([b[0], b[1], a[0], c[0]])
    assert [set(g["item_ids"]) for g in out] == [set(b), set(a)]  # limit 2


def test_name_keep_false_hides_and_drop_trims(item, names):
    ids = _cluster(item, 0, ["A", "B", "C", "D"])
    names.answer = lambda prompt: [{"group": 1, "label": "X", "drop": [1]}]
    g = _shown(ids)[0]
    assert g["label"] == "X" and g["count"] == 3
    assert ids[-1] not in g["item_ids"]  # [1] = the newest member

    other = _cluster(item, 3, ["E", "F", "G"])
    names.answer = lambda prompt: [{"group": 1, "label": "Y", "keep": False}]
    assert _shown(other) == []


def test_failed_naming_hides_the_group_and_waits_before_retrying(item, monkeypatch):
    from merlin.services import classify

    calls = []

    def boom(*a, **kw):
        calls.append(1)
        raise RuntimeError("llm down")

    monkeypatch.setattr(classify, "_run_structured", boom)
    ids = _cluster(item, 0, ["A", "B", "C"])
    assert groups.home_groups(ids) == {"groups": [], "pending": False}
    assert groups.home_groups(ids) == {"groups": [], "pending": False}
    assert len(calls) == 1  # backed off, not pending


def test_ignores_vectors_from_another_model(item, names):
    ids = [
        item(_vec(0, 0.05 * k), author=a, model="other") for k, a in enumerate("ABC")
    ]
    assert _shown(ids) == []


def test_inert_without_embeddings(item, names, monkeypatch):
    ids = _cluster(item, 0, ["A", "B", "C"])
    monkeypatch.setattr(groups, "embedding_model", lambda: None)
    assert _shown(ids) == []
    assert groups.related(ids[0]) == {"items": []}


def test_group_threshold_is_tunable(item, names):
    from merlin.core import tunables

    ids = [
        item(_vec(0), author="A"),
        item(_vec(0, 0.5, jitter_axis=7), author="B"),  # cos ≈ 0.89 to A
        item(_vec(0, 0.6, jitter_axis=7), author="C"),  # ≈ 0.86 to A
    ]
    assert len(_shown(ids)) == 1
    tunables.update({"group_threshold": 0.9})
    assert _shown(ids) == []


# --- API -------------------------------------------------------------------


def test_api_home_has_groups(client, item, names):
    ids = _cluster(item, 0, ["A", "B", "C"])
    since = (_BASE - timedelta(days=1)).replace(tzinfo=UTC).isoformat()
    client.get("/api/home", params={"since": since})  # names it (inline)
    r = client.get("/api/home", params={"since": since}).json()
    assert len(r["groups"]) == 1 and r["groups_pending"] is False
    assert set(r["groups"][0]["item_ids"]) == set(ids)
    assert r["groups"][0]["new_count"] == 3


def test_api_home_survives_a_grouping_error(client, item, monkeypatch):
    _cluster(item, 0, ["A", "B", "C"])

    def boom(_ids):
        raise RuntimeError("nope")

    monkeypatch.setattr(groups, "home_groups", boom)
    r = client.get("/api/home")
    assert r.status_code == 200 and r.json()["groups"] == []
    assert r.json()["groups_pending"] is False


def test_api_related(client, item):
    lone = item(_vec(6, 0.0), author="Solo")
    near = item(_vec(6, 0.4, jitter_axis=7), author="Other")  # cos ≈ 0.93
    item(_vec(6, 0.3, jitter_axis=7), author="Solo")  # same author: skipped
    item(_vec(6, 2.0, jitter_axis=7), author="Far")  # cos ≈ 0.45: below floor
    r = client.get(f"/api/items/{lone}/related").json()
    assert [i["id"] for i in r["items"]] == [near]
    assert 0.9 < r["items"][0]["similarity"] < 0.95

    alone = item(_vec(5), author="Nobody")
    assert client.get(f"/api/items/{alone}/related").json() == {"items": []}
    assert client.get("/api/items/nope/related").status_code == 404


def test_api_settings_accepts_group_thresholds(client):
    r = client.patch("/api/settings", json={"group_threshold": 0.82})
    assert r.status_code == 200
    assert groups._threshold() == 0.82
    assert client.patch("/api/settings", json={"group_threshold": 2}).status_code == 400


# --- Chat scope ---------------------------------------------------------------


def test_chat_deps_scope_to_items(item):
    from merlin.services import chat

    ids = _cluster(item, 0, ["A", "B", "C"])
    deps = chat.deps_from_filters(
        {"item_ids": [*ids, "missing", ids[0]], "scope_label": "Qwen 3.8"}
    )
    assert deps.item_ids == ids  # unknown and repeated ids dropped
    assert deps.scope["label"] == "Qwen 3.8" and len(deps.scope["items"]) == 3

    gone = chat.deps_from_filters({"item_ids": ["missing"]})
    assert gone.item_ids == []  # scopes to nothing, never the whole library
    assert chat.deps_from_filters({}).item_ids is None

    many = chat.deps_from_filters({"item_ids": [f"x{i}" for i in range(50)] + ids})
    assert many.item_ids == []  # capped at MAX_SCOPE before the lookup


def test_scoped_search_and_browse_only_see_the_items(item):
    from merlin.rag import agent
    from merlin.services import chat

    ids = _cluster(item, 0, ["A", "B", "C"], title="Rainy keyboard review")
    other = item(_vec(5), author="Z", title="Rainy keyboard teardown")
    deps = chat.deps_from_filters({"item_ids": ids, "scope_label": "Rainy 75"})

    class Ctx:
        def __init__(self, deps):
            self.deps = deps

    scoped = agent.search_library(Ctx(deps), "rainy keyboard")
    assert other[:8] not in scoped and all(f"[{i[:8]}]" in scoped for i in ids)
    assert other[:8] in agent.search_library(Ctx(chat.deps_from_filters({})), "rainy")

    browsed = agent.browse_library(Ctx(deps), search="rainy")
    assert other[:8] not in browsed and "3" in browsed.splitlines()[0]

    notice = agent.scope_notice(Ctx(deps))
    assert "Rainy 75" in notice and all(f"[#{i[:8]}]" in notice for i in ids)
    assert agent.scope_notice(Ctx(chat.deps_from_filters({}))) == ""
    empty = agent.scope_notice(Ctx(chat.deps_from_filters({"item_ids": ["x"]})))
    assert "no longer" in empty


def test_mixed_naive_and_aware_timestamps_sort(item, names):
    """Some stored rows carry a zone; ordering members must not crash."""
    when = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    _cluster(item, 0, ["A", "B"])
    aware = item(_vec(0, 0.2), author="C", ingested_at=when, surfaced_at=when)
    g = _shown([aware])[0]
    assert g["item_ids"][0] == aware
