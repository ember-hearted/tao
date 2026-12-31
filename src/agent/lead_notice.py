"""按领队任期和用户目标汇总后台答复。和收件箱共用一次事务。"""

import sqlite3
import time
from dataclasses import dataclass
from hashlib import sha256

from ai.message import JsonValue

from .lead_mail import run_id

_PROGRESS_INTERVAL = 300
_URGENT = {"decision", "blocked", "final"}


@dataclass
class Notice:
    kind: str = "silent"
    goal: str = ""
    key: str = ""


def migrate(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM pragma_table_info('role') WHERE name='im_mode'").fetchone():
        return
    db.execute("ALTER TABLE role ADD COLUMN im_mode TEXT NOT NULL DEFAULT 'quiet'")
    db.execute(
        """CREATE TABLE notice(
            turn_id TEXT PRIMARY KEY, entry_id TEXT, leader TEXT, run INTEGER,
            goal TEXT, kind TEXT, notice_key TEXT, digest BLOB, at REAL,
            visible INTEGER, verbose INTEGER, card_id TEXT, sent REAL, UNIQUE(run,entry_id)
        )"""
    )
    db.execute("CREATE INDEX notice_goal ON notice(run,goal,kind)")
    db.execute("CREATE INDEX notice_leader ON notice(leader)")


def reset(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM im_reply")
    db.execute("UPDATE role SET im_mode='quiet'")


def mode(db: sqlite3.Connection) -> str:
    return db.execute("SELECT im_mode FROM role").fetchone()[0]


def set_mode(db: sqlite3.Connection, mode: str) -> None:
    if mode not in ("quiet", "standard", "verbose"):
        raise ValueError("领队通知模式须为 quiet、standard 或 verbose")
    db.execute("UPDATE role SET im_mode=?", (mode,))
    if mode != "verbose":
        db.execute(
            "DELETE FROM im_reply WHERE entry_id IN (SELECT entry_id FROM notice "
            "WHERE run=? AND ((verbose AND NOT visible) OR (?='quiet' AND kind='progress')))",
            (run_id(db), mode),
        )


def record(
    db: sqlite3.Connection,
    *,
    leader: str,
    path: str,
    turn_id: str,
    entry_id: str,
    text: str,
    notice: Notice | None,
) -> None:
    role = db.execute(
        "SELECT im_mode,im_origin FROM role WHERE leader=? AND path=?", (leader, path)
    ).fetchone()
    if not role:
        return
    level, origin = role
    if notice is None:
        if origin:
            db.execute("INSERT OR IGNORE INTO im_reply(entry_id) VALUES(?)", (entry_id,))
        return
    verbose = level == "verbose"
    kind, goal, key = notice.kind, notice.goal, notice.key
    run = run_id(db)
    now = time.time()
    digest = duplicate = posted = last_sent = None
    if kind != "silent":
        digest = sha256(" ".join(text.split()).encode()).digest()
        duplicate, posted = db.execute(
            "SELECT max(visible),max(sent) FROM notice WHERE run=? AND goal=? AND kind=? "
            "AND (digest=? OR (notice_key!='' AND notice_key=?))",
            (run, goal, kind, digest, key),
        ).fetchone()
    visible = not duplicate and (kind in _URGENT or kind == "progress")
    if kind == "progress":
        last_visible, last_sent = db.execute(
            "SELECT max(CASE WHEN visible THEN at END),max(sent) FROM notice "
            "WHERE run=? AND goal=? AND kind='progress'",
            (run, goal),
        ).fetchone()
        if last_visible is not None and now - last_visible < _PROGRESS_INTERVAL:
            visible = False
    inserted = db.execute(
        "INSERT OR IGNORE INTO notice(turn_id,entry_id,leader,run,goal,kind,notice_key,"
        "digest,at,visible,verbose) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (turn_id, entry_id, leader, run, goal, kind, key, digest, now, visible, verbose),
    ).rowcount
    if not inserted or not origin:
        return
    if not verbose:
        if kind == "progress":
            if level != "standard" or posted is not None:
                return
            if last_sent is not None and now - last_sent < _PROGRESS_INTERVAL:
                return
        elif kind not in _URGENT or duplicate:
            return
        db.execute(
            "DELETE FROM im_reply WHERE entry_id IN (SELECT entry_id FROM notice "
            "WHERE run=? AND goal=? AND (kind='progress' OR "
            "(?='final' AND kind IN ('decision','blocked'))))",
            (run, goal, kind),
        )
    db.execute("INSERT OR IGNORE INTO im_reply(entry_id) VALUES(?)", (entry_id,))


def web_notices(db: sqlite3.Connection, leader: str) -> dict[str, JsonValue]:
    return {
        turn: {"kind": kind, "goal": goal, "show": bool(visible)}
        for turn, kind, goal, visible in db.execute(
            "SELECT turn_id,kind,goal,visible FROM notice WHERE leader=?", (leader,)
        )
    }


def info(db: sqlite3.Connection, entry_id: str) -> tuple[str, str] | None:
    run = run_id(db)
    row = db.execute(
        "SELECT kind,goal,verbose FROM im_reply LEFT JOIN notice "
        "ON notice.entry_id=im_reply.entry_id AND run=? WHERE im_reply.entry_id=?",
        (run, entry_id),
    ).fetchone()
    if not row:
        return None
    kind, goal, verbose = row
    if not kind or (verbose and kind in ("silent", "progress")):
        return "", ""
    if kind not in ("progress", "final"):
        return kind, ""
    return kind, current_card(db, goal)


def current_card(db: sqlite3.Connection, goal: str) -> str:
    card = db.execute(
        "SELECT card_id FROM notice WHERE run=? AND goal=? AND card_id IS NOT NULL "
        "ORDER BY rowid DESC LIMIT 1",
        (run_id(db), goal),
    ).fetchone()
    return card[0] if card else ""


def card_owner(db: sqlite3.Connection, card_id: str) -> tuple[str, str] | None:
    row = db.execute(
        "SELECT role.leader,im_origin,goal FROM role JOIN notice USING(leader) "
        "WHERE run=? AND card_id=? AND im_origin IS NOT NULL LIMIT 1",
        (run_id(db), card_id),
    ).fetchone()
    if not row or not card_id or current_card(db, row[2]) != card_id:
        return None
    return row[0], row[1]


def ack(db: sqlite3.Connection, entry_id: str, card_id: str) -> None:
    db.execute("DELETE FROM im_reply WHERE entry_id=?", (entry_id,))
    db.execute(
        "UPDATE notice SET sent=?,card_id=CASE WHEN kind='final' THEN '' ELSE nullif(?,'') END "
        "WHERE entry_id=? AND run=? AND sent IS NULL "
        "AND (kind='final' OR (kind='progress' AND NOT verbose))",
        (time.time(), card_id, entry_id, run_id(db)),
    )
