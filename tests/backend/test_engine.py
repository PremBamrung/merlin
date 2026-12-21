"""A write whose commit failed must stay failed."""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from merlin.db import engine as db_engine


def test_checkin_hook_is_on_the_app_engine():
    assert event.contains(
        db_engine.engine, "checkin", db_engine.rollback_unfinished_transaction
    )


def test_failed_commit_is_not_saved_by_the_next_session(tmp_path):
    path = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def pragmas(conn, _record):
        # DELETE: an open read blocks a commit, as in the Docker setup.
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA busy_timeout=50")

    event.listen(engine, "checkin", db_engine.rollback_unfinished_transaction)
    Session = sessionmaker(bind=engine)

    def insert(value):
        with Session() as s:
            s.execute(text("INSERT INTO t VALUES (:v)"), {"v": value})
            s.commit()

    with Session() as s:
        s.execute(text("CREATE TABLE t (v TEXT)"))
        s.commit()
    insert("a")
    insert("b")

    reader = sqlite3.connect(path)
    cursor = reader.execute("SELECT v FROM t")
    cursor.fetchone()  # one row left unread keeps the read lock
    with pytest.raises(OperationalError, match="locked"):
        insert("failed")
    cursor.close()
    reader.close()

    insert("later")
    with Session() as s:
        assert s.scalars(text("SELECT v FROM t")).all() == ["a", "b", "later"]
    engine.dispose()
