"""
IngestCheckpointRepository — saved steps of ingests that haven't completed.
"""

from datetime import UTC, datetime
import json
from typing import Any

from sqlalchemy.orm import Session

from merlin.db.models import IngestCheckpoint


class IngestCheckpointRepository:
    @staticmethod
    def get(
        session: Session, source_type: str, source_id: str, step: str, since: datetime
    ) -> Any | None:
        """The step's data, or None when there is none saved after `since`."""
        row = (
            session.query(IngestCheckpoint)
            .filter_by(source_type=source_type, source_id=source_id, step=step)
            .filter(IngestCheckpoint.created_at >= since)
            .first()
        )
        return json.loads(row.data) if row else None

    @staticmethod
    def put(
        session: Session, source_type: str, source_id: str, step: str, data: Any
    ) -> None:
        session.merge(
            IngestCheckpoint(
                source_type=source_type,
                source_id=source_id,
                step=step,
                data=json.dumps(data),
                created_at=datetime.now(UTC),
            )
        )

    @staticmethod
    def delete(session: Session, source_type: str, source_id: str) -> None:
        session.query(IngestCheckpoint).filter_by(
            source_type=source_type, source_id=source_id
        ).delete(synchronize_session=False)

    @staticmethod
    def delete_before(session: Session, cutoff: datetime) -> int:
        return (
            session.query(IngestCheckpoint)
            .filter(IngestCheckpoint.created_at < cutoff)
            .delete(synchronize_session=False)
        )
