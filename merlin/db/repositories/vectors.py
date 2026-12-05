"""VectorRepository — read the stored item vectors (the `embeddings` table) for
the grouping maths in `merlin.services.groups`."""

from __future__ import annotations

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from merlin.db.models import Embedding, KnowledgeItem


class VectorRepository:
    @staticmethod
    def item_vectors(
        session: Session, model: str, item_ids: list[str] | None = None
    ) -> list[tuple[str, str, str | None]]:
        """(item_id, embedding JSON, author) of completed items whose stored
        vector was built with `model`, optionally only for `item_ids`."""
        q = (
            select(
                Embedding.knowledge_item_id, Embedding.embedding, KnowledgeItem.author
            )
            .join(KnowledgeItem, KnowledgeItem.id == Embedding.knowledge_item_id)
            .where(
                Embedding.chunk_index == 0,
                Embedding.embedding_model == model,
                Embedding.embedding.isnot(None),
                KnowledgeItem.status == "completed",
            )
        )
        if item_ids is not None:
            if not item_ids:
                return []
            q = q.where(Embedding.knowledge_item_id.in_(item_ids))
        return [(r[0], r[1], r[2]) for r in session.execute(q).all()]

    @staticmethod
    def signature(session: Session, model: str) -> tuple[int, int]:
        """(count, max rowid) of `model` vectors: changes when one is added
        or deleted, so a cached matrix knows to reload."""
        row = session.execute(
            select(func.count(), func.max(text("embeddings.rowid"))).where(
                Embedding.embedding_model == model, Embedding.chunk_index == 0
            )
        ).one()
        return int(row[0] or 0), int(row[1] or 0)

    @staticmethod
    def completed_items(session: Session, item_ids: list[str]) -> list[KnowledgeItem]:
        """The completed items among `item_ids` (any order)."""
        if not item_ids:
            return []
        return list(
            session.scalars(
                select(KnowledgeItem).where(
                    KnowledgeItem.id.in_(item_ids),
                    KnowledgeItem.status == "completed",
                )
            )
        )
