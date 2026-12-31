"""SQLite 与 PostgreSQL 共用的事件日志. 每个写事务只更新一份会话."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from typing import Any

from .entry import Event, SessionHeader
from .lead import LeadStore
from .session import SessionFile, sessions_dir
from .task_store import Project, Rebuild, TaskConflict, TaskSnapshot


def task_channel_key(path: Path) -> str:
    return sha256(str(path.resolve()).encode()).hexdigest()


class _Database:
    _task_filter = """instr(payload, '"team/task"') > 0"""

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
            execute("""CREATE TABLE IF NOT EXISTS tao_task_snapshots (
                path TEXT PRIMARY KEY REFERENCES tao_sessions(path)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                revision BIGINT NOT NULL, snapshot TEXT NOT NULL)""")
            execute(f"""CREATE INDEX IF NOT EXISTS tao_task_events
                ON tao_events(path, seq) WHERE {self._task_filter}""")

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
            if isinstance(error, TaskConflict):
                raise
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

    def discard(self, path: Path, *, protect_tasks: bool = False) -> None:
        """删除一个空会话; 只用于自动关闭空会话, 正式会话仍只归档."""
        key = str(path.resolve())
        with LeadStore(self.directory).discard_guard(path), self._transaction() as execute:
            if protect_tasks:
                execute("UPDATE tao_sessions SET seq=seq WHERE path=?", (key,))
                if not self._current(execute, key, 0):
                    raise OSError("会话已有任务, 无法清理")
            execute("DELETE FROM tao_session_archive WHERE path=?", (key,))
            if execute("DELETE FROM tao_sessions WHERE path=?", (key,)).rowcount:
                self._notify_tasks(execute, path)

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
        return self._append(path, event, None)

    def append_task(
        self, path: Path, event: Event, expected_revision: int, project: Project
    ) -> Event:
        return self._append(path, event, (expected_revision, project))

    def _append(self, path: Path, event: Event, task: tuple[int, Project] | None) -> Event:
        key = str(path.resolve())
        with self._transaction() as execute:
            row = execute(
                """UPDATE tao_sessions SET seq=seq+1,updated=?
                WHERE path=? AND header IS NOT NULL RETURNING seq,header""",
                (time.time(), key),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(path)
            stored = replace(event, seq=int(row[0]))
            if task is not None:
                expected_revision, project = task
                # 分配序号的 UPDATE 已锁定会话, 版本检查和提交之间不会插入另一次领取。
                if not self._current(execute, key, expected_revision):
                    raise TaskConflict
                snapshot = project(stored)
                snapshot.validate_commit(json.loads(row[1])["id"], stored)
                self._save_tasks(execute, key, snapshot)
            data = json.dumps(stored.to_dict(), ensure_ascii=False)
            execute("INSERT INTO tao_events VALUES (?,?,?)", (key, stored.seq, data))
            execute("UPDATE tao_sessions SET size=size+? WHERE path=?", (len(data.encode()), key))
            if stored.type == "team/task":
                self._notify_tasks(execute, path)
            return stored

    def _notify_tasks(self, execute: Any, path: Path) -> None:
        pass

    def _task_events(self, execute: Any, key: str, since: int = 0) -> Iterator[Event]:
        # 文字索引兼容旧库。消息里也可能出现同名字符串, 仍须核对事件类型。
        rows = execute(
            f"""SELECT payload FROM tao_events WHERE path=? AND seq>=?
                AND {self._task_filter} ORDER BY seq DESC""",
            (key, since),
        )
        for (payload,) in rows:
            data = json.loads(payload)
            if data["type"] == "team/task":
                yield Event.from_dict(data)

    def _current(self, execute: Any, key: str, revision: int) -> bool:
        latest = next(self._task_events(execute, key, revision), None)
        return (latest.seq if latest else 0) == revision

    @staticmethod
    def _save_tasks(execute: Any, key: str, snapshot: TaskSnapshot) -> None:
        execute(
            """INSERT INTO tao_task_snapshots(path, revision, snapshot) VALUES (?,?,?)
            ON CONFLICT(path) DO UPDATE SET
                revision=excluded.revision, snapshot=excluded.snapshot
            WHERE tao_task_snapshots.revision<=excluded.revision""",
            (key, snapshot.revision, snapshot.encode()),
        )

    def load_tasks(self, path: Path, rebuild: Rebuild) -> TaskSnapshot | None:
        key = str(path.resolve())
        with self._transaction() as execute:
            row = execute(
                """SELECT header,revision,snapshot FROM tao_sessions
                LEFT JOIN tao_task_snapshots USING(path) WHERE path=?""",
                (key,),
            ).fetchone()
            if not row or not row[0]:
                return None
            header, revision, raw = row
            session_id = json.loads(header)["id"]
            if raw and self._current(execute, key, revision):
                try:
                    snapshot = TaskSnapshot.decode(raw)
                except ValueError:
                    pass
                else:
                    if snapshot.session_id == session_id and snapshot.revision == revision:
                        return snapshot
            events = list(self._task_events(execute, key))
            if not events:
                return None
            events.reverse()
            snapshot = rebuild(session_id, events)
            self._save_tasks(execute, key, snapshot)
            return snapshot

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
            if any(event.type == "team/task" for event in events):
                self._notify_tasks(execute, path)

    def is_archived(self, path: Path) -> bool:
        with self._transaction() as execute:
            row = execute(
                "SELECT archived FROM tao_session_archive WHERE path=?", (str(path.resolve()),)
            ).fetchone()
            return bool(row and row[0])

    def set_archived(self, path: Path, archived: bool) -> None:
        with LeadStore(self.directory).archive_guard(path), self._transaction() as execute:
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
    _task_filter = """strpos(payload, '"team/task"') > 0"""

    def __init__(self, dsn: str, *, directory: Path | None = None) -> None:
        self._dsn = dsn
        super().__init__(directory)

    def _connect(self) -> Any:
        return import_module("psycopg").connect(self._dsn)

    def _notify_tasks(self, execute: Any, path: Path) -> None:
        execute("SELECT pg_notify('tao_tasks', ?)", (task_channel_key(path),))

    def listen_tasks(self) -> Any:
        return import_module("psycopg").connect(self._dsn, autocommit=True, connect_timeout=3)
