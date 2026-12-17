"""Durable work queue shared by scheduled prompts and incoming/outgoing IM."""

import sqlite3
from dataclasses import asdict, dataclass, replace
from typing import Literal, Protocol
from uuid import uuid4

from .schedule import Schedule


@dataclass(frozen=True, slots=True, kw_only=True)
class Delivery:
    id: str
    session: str
    due: float
    text: str
    kind: Literal["schedule", "incoming", "outgoing"]
    channel: str = ""
    peer: str = ""
    attempt: int = 0
    token: str = ""
    schedule_id: str | None = None


class DeliveryStore(Protocol):
    def put(self, item: Delivery) -> bool: ...
    def add_schedule(self, item: Schedule) -> None: ...
    def jobs(self) -> list[dict]: ...
    def cancel(self, key: str) -> bool: ...
    def dispatch_due(self, now: float) -> int: ...
    def receipts(self) -> list[dict]: ...
    def bind(self, channel: str, peer: str, session: str) -> None: ...
    def routes(self, session: str) -> list[dict]: ...
    def target(self, channel: str, peer: str) -> str: ...
    def history(self, session: str) -> list[dict]: ...
    def claim(self, now: float) -> Delivery | None: ...
    def settle(
        self, item: Delivery, now: float, *, failed: bool = False, reply: str = ""
    ) -> None: ...
    def close(self) -> None: ...


class SQLiteDeliveryStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
   CREATE TABLE IF NOT EXISTS schedule_results(
    message_id TEXT PRIMARY KEY,answer TEXT
   );
   CREATE TABLE IF NOT EXISTS schedules(
    id TEXT PRIMARY KEY,title TEXT,text TEXT,due REAL,period INTEGER,target TEXT,destination TEXT,state TEXT
   );
   CREATE INDEX IF NOT EXISTS schedule_due ON schedules(state,due);
   CREATE TABLE IF NOT EXISTS im_routes(
    channel TEXT,peer TEXT,session TEXT,PRIMARY KEY(channel,peer)
   );
   CREATE TABLE IF NOT EXISTS deliveries(
    id TEXT PRIMARY KEY,session TEXT,due REAL,text TEXT,kind TEXT,schedule_id TEXT,channel TEXT,peer TEXT,attempt INTEGER,
    token TEXT,ready REAL,state TEXT DEFAULT 'pending'
   );
   CREATE INDEX IF NOT EXISTS pending_deliveries ON deliveries(state,ready);
   CREATE INDEX IF NOT EXISTS session_deliveries ON deliveries(session,kind,due);
  """)

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if "schedule_id" not in {
                r[1] for r in self.db.execute("PRAGMA table_info(deliveries)")
            }:
                self.db.execute("ALTER TABLE deliveries ADD COLUMN schedule_id TEXT")
                self.db.execute("""INSERT INTO schedules
                SELECT id,title,text,due,period,'this_session',session,state FROM deliveries WHERE kind='timer'""")
                self.db.execute(
                    "UPDATE deliveries SET state='migrated' WHERE kind='timer'"
                )

        self.db.execute(
            "CREATE INDEX IF NOT EXISTS queue_schedule ON deliveries(schedule_id,state)"
        )

    def close(self):
        self.db.close()

    def _insert(self, item):
        return (
            self.db.execute(
                """INSERT INTO deliveries
  (id,session,due,text,kind,schedule_id,channel,peer,attempt,token,ready)
  VALUES(:id,:session,:due,:text,:kind,:schedule_id,:channel,:peer,:attempt,:token,:due)
  ON CONFLICT(id) DO NOTHING""",
                asdict(item),
            ).rowcount
            == 1
        )

    def put(self, item):
        with self.db:
            return self._insert(item)

    def add_schedule(self, item):
        with self.db:
            self.db.execute(
                """INSERT INTO schedules(id,title,text,due,period,target,destination,state)
             VALUES(:id,:title,:text,:due,:period,:target,:destination,:state)""",
                asdict(item),
            )

    def jobs(self):
        return [
            Schedule(**dict(row)).summary()
            for row in self.db.execute(
                "SELECT * FROM schedules WHERE state IN ('pending','failed') ORDER BY due,id"
            )
        ]

    def cancel(self, key):
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE schedules SET state='cancelled' WHERE id=? AND state IN ('pending','failed')",
                    (key,),
                ).rowcount
            )

    def dispatch_due(self, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                """SELECT * FROM schedules s WHERE state='pending' AND due<=?
                AND (target='new' OR NOT EXISTS (
                    SELECT 1 FROM deliveries d WHERE d.schedule_id=s.id AND d.state='pending'
                )) ORDER BY due,id LIMIT 64""",
                (now,),
            ).fetchall()
            for row in rows:
                job = Schedule(**dict(row))
                next_due = job.next_due(now)
                self._insert(
                    Delivery(
                        id=f"{job.id}:{job.due}",
                        session=job.route(),
                        due=job.due,
                        text=job.text,
                        kind="schedule",
                        schedule_id=job.id,
                    )
                )
                self.db.execute(
                    "UPDATE schedules SET due=?,state=? WHERE id=?",
                    (
                        next_due or job.due,
                        "done" if next_due is None else "pending",
                        job.id,
                    ),
                )
            return len(rows)

    def receipts(self):
        return [
            dict(r)
            for r in self.db.execute("""SELECT d.id AS message_id,d.schedule_id,d.session AS destination,
                s.title,d.due,d.state,r.answer FROM deliveries d JOIN schedules s ON s.id=d.schedule_id LEFT JOIN schedule_results r ON r.message_id=d.id
                WHERE d.kind='schedule' ORDER BY d.rowid DESC LIMIT 50""")
        ]

    def bind(self, channel, peer, session):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO im_routes VALUES(?,?,?)",
                (channel, peer, session),
            )
            if self.target(channel, peer) != session:
                raise ValueError("IM route already assigned")

    def routes(self, session):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT channel,peer FROM im_routes WHERE session=?", (session,)
            )
        ]

    def target(self, channel, peer):
        row = self.db.execute(
            "SELECT session FROM im_routes WHERE channel=? AND peer=?", (channel, peer)
        ).fetchone()
        if row is None:
            raise PermissionError("unbound IM route")
        return row[0]

    def history(self, session):
        rows = self.db.execute(
            """SELECT kind,channel,peer,text,due,state FROM deliveries
    WHERE session=? AND kind IN ('incoming','outgoing') ORDER BY due DESC,rowid DESC LIMIT 20""",
            (session,),
        )
        return [dict(row) for row in rows][::-1]

    def claim(self, now):
        with self.db:
            row = self.db.execute(
                """UPDATE deliveries SET token=?,ready=?,attempt=attempt+1
      WHERE id=(SELECT id FROM deliveries WHERE state='pending' AND ready<=?
       ORDER BY ready,rowid LIMIT 1)
      RETURNING id,session,due,text,kind,schedule_id,channel,peer,attempt,token""",
                (uuid4().hex, now + 300, now),
            ).fetchone()
            return Delivery(**row) if row else None

    def settle(self, item, now, *, failed=False, reply=""):
        state = "done"
        due = ready = item.due
        attempt = 0
        if failed:
            attempt = item.attempt
            state = "failed" if item.kind == "schedule" or attempt >= 5 else "pending"
            ready = now + 2 ** min(attempt, 5)
        with self.db:
            changed = self.db.execute(
                """UPDATE deliveries SET state=?,due=?,ready=?,attempt=?,token=''
     WHERE id=? AND token=? AND token!=''""",
                (state, due, ready, attempt, item.id, item.token),
            ).rowcount
            if changed and not failed and item.kind == "schedule":
                self.db.execute(
                    "INSERT INTO schedule_results VALUES (?,?)", (item.id, reply)
                )
            if changed and not failed and item.kind == "incoming" and reply:
                self._insert(
                    replace(
                        item,
                        id="reply-" + item.id,
                        kind="outgoing",
                        text=reply,
                        due=now,
                        token="",
                        attempt=0,
                    )
                )
