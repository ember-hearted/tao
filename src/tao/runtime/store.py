import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import uuid4

from ..ai.types import Message
from .projection import Event, Replace, SurfaceItem, project


@runtime_checkable
class SessionStore(Protocol):
    def close(self) -> None: ...
    def leaf(self, s: str) -> str | None: ...
    def append(self, s: str, kind: str, data: dict) -> str: ...
    def branch(self, s: str, key: str) -> None: ...
    def history(self, s: str) -> list[Event]: ...
    def surface(self, s: str) -> list[SurfaceItem]: ...
    def messages(self, s: str) -> list[tuple[str, Message]]: ...
    def fork(self, s: str, target: str) -> None: ...
    def replace(self, s: str, span: Replace, message: Message) -> str: ...
    def set_session_info(self, s: str, name: str | None) -> str: ...
    def session_info(self, s: str) -> dict: ...


class _SqlStore:
    def close(self):
        self.db.close()

    def leaf(self, s):
        row = self._execute("SELECT leaf FROM leaves WHERE session=?", (s,)).fetchone()
        return row[0] if row else None

    def _insert(self, s, kind, data):
        key = uuid4().hex
        if kind in {"replace", "summary"}:
            project([*self.history(s), (key, kind, data)])
        self._execute(
            "INSERT INTO events(id,parent,session,kind,data,at) VALUES(?,?,?,?,?,?)",
            (
                key,
                self.leaf(s),
                s,
                kind,
                json.dumps(data, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
            ),
        )
        self._execute("UPDATE leaves SET leaf=? WHERE session=?", (key, s))
        return key

    def append(self, s, kind, data):
        with self._write(s):
            return self._insert(s, kind, data)

    def branch(self, s, key):
        with self._write(s):
            if not self._execute(
                "SELECT 1 FROM events WHERE session=? AND id=?", (s, key)
            ).fetchone():
                raise KeyError(key)
            self._execute("UPDATE leaves SET leaf=? WHERE session=?", (key, s))

    def history(self, s):
        rows = self._execute(
            """WITH RECURSIVE branch(id,parent,kind,data,seq) AS (
                   SELECT e.id,e.parent,e.kind,e.data,e.seq FROM events e
                   JOIN leaves l ON e.id=l.leaf AND e.session=l.session
                   WHERE l.session=?
                   UNION ALL
                   SELECT e.id,e.parent,e.kind,e.data,e.seq FROM events e
                   JOIN branch b ON e.id=b.parent WHERE e.session=?
               )
               SELECT id,kind,data FROM branch ORDER BY seq""",
            (s, s),
        )
        return [(key, kind, json.loads(data)) for key, kind, data in rows]

    def surface(self, s):
        return project(self.history(s))

    def messages(self, s):
        return [(item.id, item.message) for item in self.surface(s)]

    def fork(self, s, target):
        with self._write(target):
            if self.leaf(target):
                raise ValueError("session exists")
            for _, m in self.messages(s):
                self._insert(target, "message", asdict(m))

    def replace(self, s, span: Replace, message: Message):
        return self.append(
            s, "replace", {"span": asdict(span), "message": asdict(message)}
        )

    def set_session_info(self, s, name):
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("use None to clear a title")
            name = name.strip()
        return self.append(s, "session_info", {"name": name})

    def session_info(self, s):
        name = first = None
        for _, kind, data in self.history(s):
            if kind == "session_info":
                name = data["name"]
            elif (
                not first
                and kind == "message"
                and data.get("role") == "user"
                and data.get("source") != "schedule"
            ):
                first = " ".join(data["content"].split())[:60]
        return dict(
            id=s,
            name=name,
            title=name or first or s,
            title_source="manual" if name else "first_user" if first else "session_id",
        )


class Store(_SqlStore):
    """SQLite session log. Existing file schemas and :memory: remain supported."""

    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,parent TEXT,session TEXT,kind TEXT,data TEXT,at TEXT);
        CREATE INDEX IF NOT EXISTS by_session ON events(session,seq);
        CREATE TABLE IF NOT EXISTS leaves(session TEXT PRIMARY KEY,leaf TEXT);
        """)

    def _execute(self, sql, params):
        return self.db.execute(sql, params)

    @contextmanager
    def _write(self, s):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("INSERT OR IGNORE INTO leaves(session) VALUES(?)", (s,))
            yield


class PostgresStore(_SqlStore):
    """Use a dedicated PostgreSQL schema or database owned by this service."""

    def __init__(self, dsn: str):
        import psycopg

        self.db = psycopg.connect(dsn, autocommit=True)
        try:
            with self.db.transaction():
                self.db.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('tao.session.schema'))"
                )
                self.db.execute("""CREATE TABLE IF NOT EXISTS events(
                    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, id TEXT UNIQUE,
                    parent TEXT, session TEXT, kind TEXT, data TEXT, at TEXT)""")
                self.db.execute(
                    "CREATE INDEX IF NOT EXISTS by_session ON events(session,seq)"
                )
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS leaves(session TEXT PRIMARY KEY,leaf TEXT)"
                )
        except Exception:
            self.close()
            raise

    def _execute(self, sql, params):
        return self.db.execute(sql.replace("?", "%s"), params)

    @contextmanager
    def _write(self, s):
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO leaves(session) VALUES(%s) ON CONFLICT DO NOTHING", (s,)
            )
            self.db.execute("SELECT leaf FROM leaves WHERE session=%s FOR UPDATE", (s,))
            yield
