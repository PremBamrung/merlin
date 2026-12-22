"""
Library service — read/update/delete knowledge items and list tags.

Returns plain dicts (not ORM objects), so the UI never touches a live session
or a detached instance. Serialization is done while the session is open.
"""

from collections.abc import Iterable
from datetime import datetime
import difflib
import json
import re

from merlin.db.engine import SessionFactory
from merlin.db.repositories.knowledge import KnowledgeItemRepository


def normalize_tags(tags: list[str]) -> list[str]:
    """Lowercase, strip and dedupe tags, keeping first-seen order — the one
    stored form, so ``OLED`` and ``oled`` can't become separate tags."""
    out: list[str] = []
    for tag in tags:
        if isinstance(tag, str):
            t = tag.strip().lower()
            if t and t not in out:
                out.append(t)
    return out


def _topics_from_relationship(item) -> list[dict]:
    """Assigned topics [{slug, label, is_primary}], primary first, via the
    lazy item_topics relationship (single-item callers). The list path passes
    a pre-batched list instead to avoid N+1."""
    out = [
        {
            "slug": it.topic.slug,
            "label": it.topic.label,
            "is_primary": bool(it.is_primary),
        }
        for it in item.item_topics
        if it.topic is not None
    ]
    out.sort(key=lambda t: (not t["is_primary"], t["label"].lower()))
    return out


def serialize_item(
    item, include_content: bool = False, topics: list[dict] | None = None
) -> dict:
    """Flatten a KnowledgeItem (+ youtube_metadata) into a plain dict.

    Must be called while the owning session is open (touches the
    youtube_metadata / item_topics relationships). `topics` may be passed
    pre-batched (list path); when None it is loaded from the relationship.
    """
    meta = item.youtube_metadata
    d = {
        "id": item.id,
        "source_type": item.source_type,
        "source_id": item.source_id,
        "title": item.title,
        "author": item.author,
        "published_at": item.published_at.isoformat() if item.published_at else None,
        "ingested_at": item.ingested_at.isoformat() if item.ingested_at else None,
        "surfaced_at": item.surfaced_at.isoformat() if item.surfaced_at else None,
        "summary": item.summary,
        "summary_length": item.summary_length,
        "tags": _parse_json(item.tags, []),
        "topics": topics if topics is not None else _topics_from_relationship(item),
        "sections": _parse_json(item.sections, {}),
        "llm_model": item.llm_model,
        "word_count": item.word_count,
        "status": item.status,
        "error_message": item.error_message,
        # Consumption state (Feed)
        "read_at": item.read_at.isoformat() if item.read_at else None,
        "saved_at": item.saved_at.isoformat() if item.saved_at else None,
        # YouTube-specific (nullable for non-youtube sources)
        "channel": meta.channel if meta else None,
        "views": meta.views if meta else None,
        "duration": meta.duration if meta else None,
        "subscribers": meta.subscribers if meta else None,
        "videos_count": meta.videos_count if meta else None,
        "thumbnail_url": meta.thumbnail_url if meta else None,
        "detected_language": meta.detected_language if meta else None,
        "transcript_language": meta.transcript_language if meta else None,
        "transcript_source": meta.transcript_source if meta else None,
        "summary_language": meta.summary_language if meta else None,
        "description": meta.description if meta else None,
        "timestamps": _parse_json(meta.timestamps, {}) if meta else {},
    }
    if include_content:
        d["raw_content"] = item.raw_content
    return d


def list_items(
    source_type: str | None = None,
    status: str | None = None,
    search: str | None = None,
    tags: list[str] | None = None,
    topics: list[str] | None = None,
    read: bool | None = None,
    saved: bool | None = None,
    page: int = 1,
    per_page: int = 20,
    sort: str = "newest",
    search_transcripts: bool = False,
    channel: str | None = None,
    published_after: datetime | None = None,
    published_before: datetime | None = None,
    item_ids: list[str] | None = None,
) -> dict:
    """A page of items. `item_ids` restricts it to those items (a chat
    scoped to a group of takes)."""
    from merlin.db.repositories.topics import TopicRepository

    with SessionFactory() as session:
        items, total = KnowledgeItemRepository.list_all(
            session,
            source_type=source_type,
            status=status,
            search=search,
            tags=normalize_tags(tags) if tags else None,
            topics=topics,
            read=read,
            saved=saved,
            page=page,
            page_size=per_page,
            sort=sort,
            search_transcripts=search_transcripts,
            channel=channel,
            published_after=published_after,
            published_before=published_before,
            item_ids=item_ids,
        )
        # Batch-load topic assignments for the page (avoids N+1 per card).
        assignments = TopicRepository.assignments_for_items(
            session, [i.id for i in items]
        )
        return {
            "items": [
                serialize_item(i, topics=assignments.get(i.id, [])) for i in items
            ],
            "total": total,
            "page": page,
            "per_page": per_page,
        }


# --------------------------------------------------------------------------- #
# Short ids for the chat agent. Models miscopy 36-character UUIDs, so tools show
# only the first 8 characters. Where two library items share those, both get
# more, so no two items a conversation retrieves can carry the same short id.
# --------------------------------------------------------------------------- #

SHORT_ID_CHARS = 8
# Where to cut a UUID: the end of each of its groups.
_SHORT_ID_CUTS = (SHORT_ID_CHARS, 13, 18, 23)


def _ids_sharing_prefix(refs: list[str]) -> list[str]:
    """Every library id whose first 8 characters match one of ``refs``."""
    from sqlalchemy import func

    from merlin.db.models import KnowledgeItem

    heads = {r[:SHORT_ID_CHARS].lower() for r in refs}
    if not heads:
        return []
    head = func.lower(func.substr(KnowledgeItem.id, 1, SHORT_ID_CHARS))
    with SessionFactory() as session:
        return [
            row[0] for row in session.query(KnowledgeItem.id).filter(head.in_(heads))
        ]


def short_ids(item_ids: list[str]) -> dict[str, str]:
    """``{item_id: short id}``: 8 characters, or as many more as it takes to be
    unique in the library."""
    ids = [str(i) for i in item_ids if i]
    others = {*_ids_sharing_prefix(ids), *ids}
    out = {}
    for item_id in ids:
        out[item_id] = next(
            (
                item_id[:cut]
                for cut in _SHORT_ID_CUTS
                if not any(o != item_id and o.startswith(item_id[:cut]) for o in others)
            ),
            item_id,
        )
    return out


def match_item_id(ref: str, item_ids: Iterable[str]) -> str | None:
    """The one id in ``item_ids`` that ``ref`` (as a model wrote it) means.

    An exact id, else a unique prefix, else — the tail was miscopied — a unique
    match on the first 8 characters. None when nothing or several match: better
    to miss a source than name the wrong one. Same rules as `citationIndex` in
    web/src/lib/citationMarkers.ts.
    """
    ids = list(dict.fromkeys(item_ids))
    ref = ref.strip().lstrip("[#").rstrip("]. …-").lower()
    for item_id in ids:
        if item_id.lower() == ref:
            return item_id
    if len(ref) < SHORT_ID_CHARS:
        return None
    for prefix in (ref, ref[:SHORT_ID_CHARS]):
        hits = [i for i in ids if i.lower().startswith(prefix)]
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


def resolve_item_id(ref: str) -> str | None:
    """The library item a short, full or slightly damaged id refers to."""
    ref = str(ref)
    cleaned = ref.strip().lstrip("[#")
    return match_item_id(ref, _ids_sharing_prefix([cleaned]))


def items_by_ref(refs: list[str]) -> list[dict]:
    """``{id, title, source_type}`` of the items ``refs`` (short or full ids)
    point to, in order; unknown and ambiguous ones are left out."""
    from merlin.db.models import KnowledgeItem

    candidates = _ids_sharing_prefix(refs)
    found = [match_item_id(r, candidates) for r in refs]
    ids = list(dict.fromkeys(i for i in found if i))
    if not ids:
        return []
    with SessionFactory() as session:
        rows = {
            i.id: {"id": i.id, "title": i.title, "source_type": i.source_type}
            for i in session.query(KnowledgeItem).filter(KnowledgeItem.id.in_(ids))
        }
    return [rows[i] for i in ids if i in rows]


# The fields a chat source card needs beyond what the agent's citation carries.
_CARD_FIELDS = ("thumbnail_url", "channel", "published_at", "duration", "source_id")


def card_details(item_ids: list[str]) -> dict[str, dict]:
    """``{item_id: {thumbnail_url, channel, published_at, duration, source_id}}``
    for the given ids, in one query — enriches chat citations into source
    cards. Unknown ids are simply absent."""
    if not item_ids:
        return {}
    from merlin.db.models import KnowledgeItem

    with SessionFactory() as session:
        items = (
            session.query(KnowledgeItem).filter(KnowledgeItem.id.in_(item_ids)).all()
        )
        out = {}
        for item in items:
            d = serialize_item(item, topics=[])
            out[item.id] = {k: d[k] for k in _CARD_FIELDS}
        return out


def get_item(item_id: str) -> dict | None:
    from merlin.services import usage

    with SessionFactory() as session:
        item = KnowledgeItemRepository.get_by_id(session, item_id)
        if not item:
            return None
        d = serialize_item(item, include_content=True)
    # Detail view only — one extra query the list path shouldn't pay N times.
    d["ingest_usage"] = usage.ingest_usage_for_item(item_id)
    return d


def update_item(
    item_id: str,
    tags: list[str] | None = None,
    title: str | None = None,
) -> dict | None:
    updates = {}
    if tags is not None:
        updates["tags"] = json.dumps(normalize_tags(tags))
    if title is not None:
        updates["title"] = title
    if not updates:
        return get_item(item_id)
    with SessionFactory() as session:
        item = KnowledgeItemRepository.update(session, item_id, updates)
        if not item:
            return None
        result = serialize_item(item)
        session.commit()
        return result


_TERM_RE = re.compile(r"\w{3,}", re.UNICODE)

# Fuzzy fallback for transcript search: auto-generated transcripts mangle names
# ("Exaphanes" → "Exaiphanes", "Mualani" → "Milani"). Same difflib cutoff as the
# Library box's title fallback; only terms/words of 4+ chars, so "ai"-style
# noise can't match. It can't catch heavier mishearings ("Chasca" → "Chosa"
# scores 0.55) — the agent's tool text tells the model to retry for those.
_FUZZY_MIN_LEN = 4
_FUZZY_THRESHOLD = 0.72
_WORD_RE = re.compile(rf"\w{{{_FUZZY_MIN_LEN},}}", re.UNICODE)


def _fuzzy_variants(terms: list[str], text: str) -> dict[str, list[str]]:
    """``{term: [transcript words similar to it]}`` for each fuzzy-eligible term
    with at least one match, best match first. Words are already lowercase."""
    words = set(_WORD_RE.findall(text))
    out: dict[str, list[str]] = {}
    for term in terms:
        if len(term) < _FUZZY_MIN_LEN:
            continue
        scored = []
        for word in words:
            m = difflib.SequenceMatcher(None, term, word)
            # quick_ratio is an upper bound on ratio — skip the costly pass.
            if m.quick_ratio() < _FUZZY_THRESHOLD:
                continue
            score = m.ratio()
            if score >= _FUZZY_THRESHOLD:
                scored.append((score, word))
        if scored:
            scored.sort(key=lambda s: (-s[0], s[1]))
            out[term] = [w for _, w in scored]
    return out


def search_transcript(
    item_id: str, query: str, max_hits: int = 4, window: int = 1200
) -> dict | None:
    """The transcript passages of one item that best match ``query``.

    Plain term matching (no index): every occurrence of a query term (3+ chars,
    case-insensitive) anchors a candidate window centred on it; a window scores
    by how many *distinct* terms it contains, then by total hits. The top
    ``max_hits`` non-overlapping windows come back in transcript order, each
    with its char offset (usable as ``get_item``'s transcript offset).

    When no term occurs verbatim, a fuzzy pass retries with transcript words
    similar to the terms (misheard names), reported as ``"fuzzy": {term:
    [words]}`` so the caller can say what was substituted.

    Returns None when the item doesn't exist, else
    ``{"title", "source_type", "length", "hits": [{"offset", "text"}]}``
    (+ ``"fuzzy"`` when the fallback produced the hits).
    """
    item = get_item(item_id)
    if item is None:
        return None
    transcript = (item.get("raw_content") or "").strip()
    out = {
        "title": item.get("title") or "Untitled",
        "source_type": item.get("source_type") or "",
        "length": len(transcript),
    }
    terms = list(dict.fromkeys(t.lower() for t in _TERM_RE.findall(query or "")))
    if not transcript or not terms:
        return {**out, "hits": []}

    lower = transcript.lower()
    positions = sorted(
        m.start() for t in terms for m in re.finditer(re.escape(t), lower)
    )
    fuzzy: dict[str, list[str]] = {}
    if not positions:
        fuzzy = _fuzzy_variants(terms, lower)
        if not fuzzy:
            return {**out, "hits": []}
        # Score windows on the matched words instead of the original terms;
        # whole-word matches so "chaza" doesn't also hit inside "chazan".
        terms = list(dict.fromkeys(w for ws in fuzzy.values() for w in ws))
        positions = sorted(
            m.start() for t in terms for m in re.finditer(rf"\b{re.escape(t)}\b", lower)
        )
    half = window // 2
    scored = []
    for pos in positions:
        start = max(0, min(pos - half, len(transcript) - window))
        text = lower[start : start + window]
        distinct = sum(1 for t in terms if t in text)
        total = sum(text.count(t) for t in terms)
        scored.append((distinct, total, start))
    scored.sort(key=lambda s: (-s[0], -s[1], s[2]))

    picked: list[int] = []
    for _, _, start in scored:
        if all(abs(start - p) >= window for p in picked):
            picked.append(start)
            if len(picked) >= max_hits:
                break
    hits = [
        {"offset": start, "text": transcript[start : start + window]}
        for start in sorted(picked)
    ]
    if fuzzy:
        return {**out, "hits": hits, "fuzzy": fuzzy}
    return {**out, "hits": hits}


def delete_item(item_id: str) -> bool:
    with SessionFactory() as session:
        ok = KnowledgeItemRepository.delete(session, item_id)
        if ok:
            session.commit()
        return ok


def clear_summary(item_id: str) -> bool:
    with SessionFactory() as session:
        ok = KnowledgeItemRepository.clear_summary(session, item_id)
        if ok:
            session.commit()
        return ok


def set_read(item_id: str, read: bool) -> dict | None:
    """Mark an item read/unread. Returns the updated item dict, or None."""
    with SessionFactory() as session:
        item = KnowledgeItemRepository.set_read(session, item_id, read)
        if not item:
            return None
        result = serialize_item(item)
        session.commit()
        return result


def surface(item_id: str) -> dict | None:
    """Bring an item back to the top of the Library and into the Feed, keeping
    its summary and its original ingest date. Returns the item dict, or None."""
    with SessionFactory() as session:
        item = KnowledgeItemRepository.surface(session, item_id)
        if not item:
            return None
        result = serialize_item(item)
        session.commit()
        return result


def set_saved(item_id: str, saved: bool) -> dict | None:
    """Star/un-star an item. Returns the updated item dict, or None."""
    with SessionFactory() as session:
        item = KnowledgeItemRepository.set_saved(session, item_id, saved)
        if not item:
            return None
        result = serialize_item(item)
        session.commit()
        return result


def count_unread() -> int:
    """Number of completed, not-yet-read items — the Feed queue size."""
    with SessionFactory() as session:
        return KnowledgeItemRepository.count_unread(session)


def mark_all_read() -> int:
    """Mark every completed unread item read. Returns how many were updated."""
    with SessionFactory() as session:
        n = KnowledgeItemRepository.mark_all_read(session)
        session.commit()
        return n


def ingest_timeline() -> list[dict]:
    """Count of items per ingested calendar day, oldest first."""
    from sqlalchemy import func

    from merlin.db.models import KnowledgeItem

    with SessionFactory() as session:
        day = func.date(KnowledgeItem.ingested_at)
        rows = (
            session.query(day, func.count(KnowledgeItem.id))
            .filter(KnowledgeItem.ingested_at.isnot(None))
            .group_by(day)
            .order_by(day)
            .all()
        )
    return [{"date": d, "count": c} for d, c in rows if d]


def top_channels(limit: int = 12) -> list[dict]:
    """Most frequent YouTube channels (falls back to author), by item count."""
    from sqlalchemy import func

    from merlin.db.models import KnowledgeItem, YouTubeMetadata

    with SessionFactory() as session:
        rows = (
            session.query(YouTubeMetadata.channel, func.count(KnowledgeItem.id))
            .join(KnowledgeItem, KnowledgeItem.id == YouTubeMetadata.knowledge_item_id)
            .filter(YouTubeMetadata.channel.isnot(None))
            .group_by(YouTubeMetadata.channel)
            .order_by(func.count(KnowledgeItem.id).desc())
            .limit(limit)
            .all()
        )
    return [{"name": name, "count": count} for name, count in rows if name]


def count_channels() -> int:
    """Number of distinct YouTube channels."""
    from sqlalchemy import distinct, func

    from merlin.db.models import YouTubeMetadata

    with SessionFactory() as session:
        return (
            session.query(func.count(distinct(YouTubeMetadata.channel)))
            .filter(YouTubeMetadata.channel.isnot(None))
            .scalar()
            or 0
        )


def status_counts() -> list[dict]:
    """Item count per status."""
    from sqlalchemy import func

    from merlin.db.models import KnowledgeItem

    with SessionFactory() as session:
        rows = (
            session.query(KnowledgeItem.status, func.count(KnowledgeItem.id))
            .group_by(KnowledgeItem.status)
            .all()
        )
    return [{"name": name or "unknown", "count": count} for name, count in rows]


def list_source_types() -> list[dict]:
    """Distinct source types with item counts, most frequent first."""
    from sqlalchemy import func

    from merlin.db.models import KnowledgeItem

    with SessionFactory() as session:
        rows = (
            session.query(KnowledgeItem.source_type, func.count(KnowledgeItem.id))
            .group_by(KnowledgeItem.source_type)
            .all()
        )
    return [
        {"name": name, "count": count}
        for name, count in sorted(rows, key=lambda r: -r[1])
        if name
    ]


def list_tags(unread_only: bool = False) -> list[dict]:
    """Unique tags with counts across all items, most frequent first.

    ``unread_only`` scopes the tally to unread items (``read_at IS NULL``) — the
    Feed's Refine chips only surface tags present in the queue.
    """
    from merlin.db.models import KnowledgeItem

    with SessionFactory() as session:
        q = session.query(KnowledgeItem.tags).filter(KnowledgeItem.tags.isnot(None))
        if unread_only:
            q = q.filter(KnowledgeItem.read_at.is_(None))
        rows = q.all()
    counts: dict[str, int] = {}
    for (raw,) in rows:
        tags = _parse_json(raw, None)
        if isinstance(tags, list):
            for tag in tags:
                if isinstance(tag, str) and tag.strip():
                    counts[tag.strip()] = counts.get(tag.strip(), 0) + 1
    return [
        {"name": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda x: -x[1])
    ]


def _parse_json(value, default):
    if not value:
        return default
    try:
        return json.loads(value) if isinstance(value, str) else value
    except Exception:
        return default
