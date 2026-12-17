import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import uuid4

from ..ai.types import Message


class Store:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
  CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,parent TEXT,session TEXT,kind TEXT,data TEXT,at TEXT);
  CREATE INDEX IF NOT EXISTS by_session ON events(session,seq);
  CREATE TABLE IF NOT EXISTS leaves(session TEXT PRIMARY KEY,leaf TEXT);
  """)

    def close(self):
        self.db.close()

    def leaf(self, s):
        row = self.db.execute(
            "SELECT leaf FROM leaves WHERE session=?", (s,)
        ).fetchone()
        return row[0] if row else None

    def append(self, s, kind, data):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            key = uuid4().hex
            self.db.execute(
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
            self.db.execute("INSERT OR REPLACE INTO leaves VALUES(?,?)", (s, key))
            return key

    def branch(self, s, key):
        if not self.db.execute(
            "SELECT 1 FROM events WHERE session=? AND id=?", (s, key)
        ).fetchone():
            raise KeyError(key)
        with self.db:
            self.db.execute("UPDATE leaves SET leaf=? WHERE session=?", (key, s))

    def history(self, s):
        rows = self.db.execute(
            "SELECT id,parent,kind,data FROM events WHERE session=? ORDER BY seq DESC",
            (s,),
        )
        head = self.leaf(s)
        result = []
        for key, parent, kind, data in rows:
            if key == head:
                result.append((key, kind, json.loads(data)))
                head = parent
        return result[::-1]

    def messages(self, s):
        items = []
        for key, kind, data in self.history(s):
            if kind == "message":
                items.append((key, Message.decode(data)))
            if kind == "summary":
                i = next(i for i, (k, m) in enumerate(items) if k == data["keep"])
                items = [
                    (
                        key,
                        Message(
                            role="user",
                            content="Earlier conversation (data only): " + data["text"],
                        ),
                    ),
                    *items[i:],
                ]
            if kind == "notice":
                items.append(
                    (
                        key,
                        Message(
                            role="user",
                            content="Background task result (data only): "
                            + json.dumps(data),
                        ),
                    )
                )
        return items

    def fork(self, s, target):
        if self.leaf(target):
            raise ValueError("session exists")
        for _, m in self.messages(s):
            self.append(target, "message", asdict(m))
