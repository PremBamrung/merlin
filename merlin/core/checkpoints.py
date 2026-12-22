"""
Saved steps of an ingest, so a retry resumes where the last attempt failed.

A step's data (JSON) lives in the `ingest_checkpoints` table; the re-encoded
audio of a video still waiting for its transcript is a file next to the
database. Both go when the item is stored, or after `ingest_checkpoint_days`.

Strictly an optimisation: every error here is logged and swallowed, so the
worst case is doing a step again.
"""

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import time
from typing import Any

from sqlalchemy.engine import make_url

from merlin.config import settings
from merlin.core.logging import logger
from merlin.db.engine import get_db
from merlin.db.repositories.checkpoints import IngestCheckpointRepository


def _max_age() -> timedelta:
    return timedelta(days=settings.ingest_checkpoint_days)


def audio_dir() -> Path:
    """Next to the database, so it sits on the same mounted volume."""
    if settings.ingest_audio_dir:
        return Path(settings.ingest_audio_dir)
    database = make_url(settings.database_url).database or "merlin.db"
    return Path(database).parent / "ingest_audio"


def _audio_path(source_type: str, source_id: str) -> Path:
    # Hashed: video ids differ by case alone, file names may not (macOS).
    digest = hashlib.sha256(f"{source_type}:{source_id}".encode()).hexdigest()
    return audio_dir() / f"{digest[:32]}.ogg"


class Checkpoints:
    """The saved steps of one source type — `IngestRequest.checkpoints`."""

    def __init__(self, source_type: str):
        self.source_type = source_type

    def load(self, source_id: str, step: str) -> Any | None:
        try:
            with get_db() as session:
                return IngestCheckpointRepository.get(
                    session,
                    self.source_type,
                    source_id,
                    step,
                    since=datetime.now(UTC) - _max_age(),
                )
        except Exception:
            logger.warning(f"Loading saved {step} of {source_id} failed", exc_info=True)
            return None

    def save(self, source_id: str, step: str, data: Any) -> bool:
        try:
            with get_db() as session:
                IngestCheckpointRepository.put(
                    session, self.source_type, source_id, step, data
                )
            return True
        except Exception:
            logger.warning(f"Saving {step} of {source_id} failed", exc_info=True)
            return False

    def clear(self, source_id: str) -> None:
        try:
            with get_db() as session:
                IngestCheckpointRepository.delete(session, self.source_type, source_id)
        except Exception:
            logger.warning(f"Clearing steps of {source_id} failed", exc_info=True)
        self.drop_audio(source_id)

    def audio_path(self, source_id: str) -> Path | None:
        """Where to keep this source's audio (it may not exist yet)."""
        path = _audio_path(self.source_type, source_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and _expired(path):
                path.unlink(missing_ok=True)
            return path
        except OSError:
            logger.warning(f"Can't keep audio in {path.parent}", exc_info=True)
            return None

    def drop_audio(self, source_id: str) -> None:
        try:
            _audio_path(self.source_type, source_id).unlink(missing_ok=True)
        except OSError:
            logger.warning(f"Deleting audio of {source_id} failed", exc_info=True)


def _expired(path: Path) -> bool:
    return path.stat().st_mtime < time.time() - _max_age().total_seconds()


def prune_expired() -> int:
    """Delete saved steps and audio past their age. Run at startup."""
    with get_db() as session:
        removed = IngestCheckpointRepository.delete_before(
            session, datetime.now(UTC) - _max_age()
        )
    folder = audio_dir()
    if folder.is_dir():
        # Includes ".part" files left by a process that died mid-copy.
        for path in folder.iterdir():
            if path.suffix in (".ogg", ".part") and _expired(path):
                path.unlink(missing_ok=True)
                removed += 1
    return removed
