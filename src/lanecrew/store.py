"""The batch's state: one SQLite file that every session, the conductor and the hooks share.

SQLite gives what a set of state files needs a lot of code for: a change is applied whole or not at all, two processes
cannot take the same lane, and a process that dies releases its lock. The file must be on a local disk.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import LaneError

VERSION = 1

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE lanes (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    since REAL NOT NULL,
    run INTEGER,
    pr INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    hold TEXT NOT NULL DEFAULT '',
    noticed TEXT NOT NULL DEFAULT '',
    landed TEXT NOT NULL DEFAULT ''
);

CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    kind TEXT NOT NULL,
    session TEXT NOT NULL,
    released REAL NOT NULL,
    claimed REAL,
    ended REAL,
    outcome TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE workers (
    session TEXT PRIMARY KEY,
    wait TEXT NOT NULL,
    lane TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    run INTEGER,
    since REAL NOT NULL,
    seen REAL NOT NULL
);

CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    text TEXT NOT NULL,
    urgent INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    leased_until REAL NOT NULL DEFAULT 0,
    notified INTEGER NOT NULL DEFAULT 0,
    done REAL
);

CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    text TEXT NOT NULL,
    created REAL NOT NULL,
    delivered REAL
);

CREATE TABLE questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    text TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]',
    recommend TEXT NOT NULL DEFAULT '',
    blocks TEXT NOT NULL DEFAULT '',
    asked REAL NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    answered REAL
);

CREATE TABLE checkpoints (name TEXT PRIMARY KEY, note TEXT NOT NULL, passed REAL NOT NULL);

CREATE TABLE receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    head TEXT NOT NULL,
    tree TEXT NOT NULL,
    ok INTEGER NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL
);

CREATE TABLE tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lock TEXT NOT NULL,
    lane TEXT NOT NULL,
    session TEXT NOT NULL,
    what TEXT NOT NULL,
    queued REAL NOT NULL,
    granted REAL,
    beat REAL NOT NULL
);

CREATE TABLE changes (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    branch TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL,
    labels TEXT NOT NULL DEFAULT '[]',
    head TEXT NOT NULL DEFAULT ''
);

CREATE TABLE queued (number INTEGER PRIMARY KEY, head TEXT NOT NULL, since REAL NOT NULL);

CREATE TABLE batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    branch TEXT NOT NULL,
    mode TEXT NOT NULL,
    base TEXT NOT NULL,
    head TEXT NOT NULL,
    members TEXT NOT NULL,
    state TEXT NOT NULL,
    created REAL NOT NULL,
    failure TEXT NOT NULL DEFAULT 'null',
    probe TEXT NOT NULL DEFAULT '',
    probed REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    lane TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE INDEX history_lane ON history (lane);
CREATE INDEX events_open ON events (done, key);
"""


class Store:
    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.now = clock
        self._depth = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=NORMAL")
        version = self._version()
        if version == 0:
            self._create()
        elif version != VERSION:
            raise LaneError(
                f"{self.path.as_posix()} was written by another lanecrew version (format {version}, this one reads "
                f"{VERSION}). Finish that batch with the version that started it."
            )

    def _version(self) -> int:
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def _create(self) -> None:
        try:
            self.db.execute("PRAGMA journal_mode=WAL")  # readers never block writers
        except sqlite3.OperationalError:
            pass  # another process is creating it, or the disk can't do WAL: the default mode works too
        with self.tx():
            if self._version() == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version={VERSION}")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self):
        """One write transaction. Nested calls join the outer one, so functions that change state can call each other."""
        if self._depth:
            yield self
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield self
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:  # after some errors, such as a full disk, SQLite has rolled it back itself
                self.db.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    def run(self, sql: str, *values) -> sqlite3.Cursor:
        return self.db.execute(sql, values)

    def one(self, sql: str, *values) -> sqlite3.Row | None:
        return self.db.execute(sql, values).fetchone()

    def all(self, sql: str, *values) -> list[sqlite3.Row]:
        return self.db.execute(sql, values).fetchall()

    def get(self, key: str, default=None):
        row = self.one("SELECT value FROM meta WHERE key = ?", key)
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        """Store any JSON value under a key; None removes it."""
        if value is None:
            self.run("DELETE FROM meta WHERE key = ?", key)
        else:
            self.run("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", key, json.dumps(value))

    def note(self, text: str, lane: str = "") -> None:
        """Add a line to the history, which `lane log` prints."""
        self.run("INSERT INTO history (at, lane, text) VALUES (?, ?, ?)", self.now(), lane, text)
