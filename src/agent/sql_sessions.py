"""SQLite 与 PostgreSQL 共用的事件日志. 每个写事务只更新一份会话."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any

from .entry import Event, SessionHeader
from .session import SessionFile, sessions_dir


class _Database:
    def __init__(self, directory: Path | None) -> None:
        self.directory = (directory or sessions_dir()).expanduser().resolve()
        with self._transaction() as execute:
            execute("""CREATE TABLE IF NOT EXISTS tao_sessions (
                path TEXT PRIMARY KEY, header TEXT, seq BIGINT NOT NULL DEFAULT 0,
                updated DOUBLE PRECISION NOT NULL, size BIGINT NOT NULL DEFAULT 0)""")
            execute("""CREATE TABLE IF NOT EXISTS tao_events (
                path TEXT NOT NULL REFERENCES tao_sessions(path)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                seq BIGINT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(path,seq))""")

            execute("""CREATE TABLE IF NOT EXISTS tao_session_archive (
                path TEXT PRIMARY KEY REFERENCES tao_sessions(path) ON UPDATE CASCADE,
                archived BOOLEAN NOT NULL)""")

    def _connect(self) -> Any:
        raise NotImplementedError

    @contextmanager
    def _transaction(self) -> Generator[Any]:
        db = self._connect()

        def execute(sql: str, args: tuple[object, ...] = ()) -> Any:
            return db.execute(
                sql if isinstance(db, sqlite3.Connection) else sql.replace("?", "%s"), args
            )

        try:
            yield execute
            db.commit()
        except Exception as error:
            db.rollback()
            raise OSError(f"会话数据库操作失败: {error}") from error
        finally:
            db.close()

    def lines(self, path: Path) -> list[str]:
        key = str(path.resolve())
        with self._transaction() as execute:
            rows = execute(
                """SELECT header AS payload, 0 AS seq FROM tao_sessions WHERE path=?
                UNION ALL SELECT payload,seq FROM tao_events WHERE path=? ORDER BY seq""",
                (key, key),
            )
            return [row[0] for row in rows if row[0] is not None]

    def files(self, *, archived: bool | None = False) -> list[SessionFile]:
        with self._transaction() as execute:
            rows = execute(
                """SELECT path,updated,size FROM tao_sessions
                LEFT JOIN tao_session_archive USING (path)
                WHERE COALESCE(archived,FALSE)=? OR ?""",
                (archived, archived is None),
            )
            return [
                (updated, Path(key).name, Path(key), size)
                for key, updated, size in rows
                if Path(key).parent == self.directory
            ]

    def exists(self, path: Path) -> bool:
        with self._transaction() as execute:
            return (
                execute(
                    "SELECT 1 FROM tao_sessions WHERE path=?", (str(path.resolve()),)
                ).fetchone()
                is not None
            )

    def touch(self, path: Path) -> None:
        with self._transaction() as execute:
            execute(
                "INSERT INTO tao_sessions(path,updated) VALUES (?,?) ON CONFLICT DO NOTHING",
                (str(path.resolve()), time.time()),
            )

    def discard(self, path: Path) -> None:
        """删除一个空会话; 只用于自动关闭空会话, 正式会话仍只归档."""
        key = str(path.resolve())
        with self._transaction() as execute:
            execute("DELETE FROM tao_session_archive WHERE path=?", (key,))
            execute("DELETE FROM tao_sessions WHERE path=?", (key,))

    def ensure_header(self, path: Path, header: SessionHeader) -> SessionHeader:
        data = json.dumps(header.to_dict(), ensure_ascii=False)
        with self._transaction() as execute:
            row = execute(
                """INSERT INTO tao_sessions(path,updated,header,size) VALUES (?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                header=COALESCE(tao_sessions.header,excluded.header),
                size=CASE WHEN tao_sessions.header IS NULL THEN excluded.size
                          ELSE tao_sessions.size END
                RETURNING header""",
                (str(path.resolve()), time.time(), data, len(data.encode())),
            ).fetchone()
            return SessionHeader.from_dict(json.loads(row[0]))

    def append(self, path: Path, event: Event) -> Event:
        key = str(path.resolve())
        with self._transaction() as execute:
            row = execute(
                """UPDATE tao_sessions SET seq=seq+1,updated=?
                WHERE path=? AND header IS NOT NULL RETURNING seq""",
                (time.time(), key),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(path)
            stored = replace(event, seq=int(row[0]))
            data = json.dumps(stored.to_dict(), ensure_ascii=False)
            execute("INSERT INTO tao_events VALUES (?,?,?)", (key, stored.seq, data))
            execute("UPDATE tao_sessions SET size=size+? WHERE path=?", (len(data.encode()), key))
            return stored

    def install(self, path: Path, header: SessionHeader, events: list[Event]) -> None:
        key = str(path.resolve())
        head = json.dumps(header.to_dict(), ensure_ascii=False)
        lines = [json.dumps(e.to_dict(), ensure_ascii=False) for e in events]
        size = len(head.encode()) + sum(len(line.encode()) for line in lines)
        with self._transaction() as execute:
            execute(
                "INSERT INTO tao_sessions(path,header,seq,updated,size) VALUES (?,?,?,?,?)",
                (key, head, len(lines), time.time(), size),
            )
            for index, line in enumerate(lines, 1):
                execute("INSERT INTO tao_events VALUES (?,?,?)", (key, index, line))

    def rename(self, source: Path, target: Path) -> None:
        with self._transaction() as execute:
            if not execute(
                """UPDATE tao_sessions SET path=? WHERE path=? AND NOT EXISTS (
                    SELECT 1 FROM tao_session_archive a
                    WHERE a.path=tao_sessions.path AND a.archived)""",
                (str(target.resolve()), str(source.resolve())),
            ).rowcount:
                raise OSError(f"会话不存在或已归档: {source.name}")

    def is_archived(self, path: Path) -> bool:
        with self._transaction() as execute:
            row = execute(
                "SELECT archived FROM tao_session_archive WHERE path=?", (str(path.resolve()),)
            ).fetchone()
            return bool(row and row[0])

    def set_archived(self, path: Path, archived: bool) -> None:
        with self._transaction() as execute:
            execute(
                """INSERT INTO tao_session_archive(path,archived) VALUES (?,?)
                    ON CONFLICT(path) DO UPDATE SET archived=excluded.archived""",
                (str(path.resolve()), archived),
            )


class SQLiteBackend(_Database):
    def __init__(self, database: str | Path, *, directory: Path | None = None) -> None:
        self.database = Path(database).expanduser().resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        super().__init__(directory)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=15)
        db.execute("PRAGMA foreign_keys=ON")
        return db


class PostgresBackend(_Database):
    def __init__(self, dsn: str, *, directory: Path | None = None) -> None:
        self._dsn = dsn
        super().__init__(directory)

    def _connect(self) -> Any:
        return import_module("psycopg").connect(self._dsn)
