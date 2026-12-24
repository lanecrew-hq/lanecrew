"""The life of a lane, and which session may act for it.

    waiting -> released -> working -> queued -> done
                              |          |
                              |          +-> resume      the queue sent it back
                              +-> handover               a new session continues from a note
                              +-> paused -> resume       an answer, or the orchestrator, lets it go on

Every release makes a new run. A session acts for a lane only while its own run is the lane's latest one, so a session that
was given up on and wakes up later is refused instead of overwriting its successor's work.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from .errors import NOT_YOURS, LaneError
from .plan import Plan
from .store import Store

WAITING, HANDOVER, RESUME = "waiting", "handover", "resume"  # ready for a session
RELEASED, WORKING = "released", "working"  # takes a place under the cap
QUEUED, PAUSED, DONE = "queued", "paused", "done"

KIND = {WAITING: "new", HANDOVER: "handover", RESUME: "resume"}
READY = {kind: state for state, kind in KIND.items()}
ACTIVE = (RELEASED, WORKING)
SENT_BACK = "the queue sent pull request"  # how the reason of a lane begins that came back from the queue
EARLIER = "; before that: "

WAIT_BEAT_SECONDS = 15  # how often a waiting session shows it is alive


@dataclass(frozen=True)
class Held:
    """A lane a session is working on now."""

    lane: str
    run: int
    session: str
    kind: str
    claimed: float


def sync(store: Store, plan: Plan) -> None:
    """Give every lane of the plan a row. Lanes added while the batch runs join here; dropped ones leave if they never ran."""
    ids = {lane.id for lane in plan.lanes}
    for lane in plan.lanes:
        sql = "INSERT OR IGNORE INTO lanes (id, state, since) VALUES (?, ?, ?)"
        store.run(sql, lane.id, WAITING, store.now())
    for row in store.all("SELECT id FROM lanes WHERE run IS NULL"):
        if row["id"] not in ids:
            store.run("DELETE FROM lanes WHERE id = ?", row["id"])


def get(store: Store, lane: str):
    row = store.one("SELECT * FROM lanes WHERE id = ?", lane)
    if not row:
        raise LaneError(f"There is no lane {lane}. `lane status` lists them.")
    return row


def move(store: Store, lane: str, state: str, why: str, reason: str | None = None) -> None:
    """Put a lane in a state. `why` goes to the history; `reason`, when given, is what the next session is told."""
    store.run("UPDATE lanes SET state = ?, since = ? WHERE id = ?", state, store.now(), lane)
    if reason is not None:
        store.run("UPDATE lanes SET reason = ? WHERE id = ?", reason, lane)
    store.note(f"{state}: {why}" if why else state, lane)


# ---- which session holds what ------------------------------------------------------------------------------------------


def held(store: Store, session: str) -> Held | None:
    """The lane this session is working on."""
    sql = """SELECT lanes.id AS lane, runs.* FROM lanes JOIN runs ON runs.id = lanes.run
             WHERE lanes.state = ? AND runs.session = ? AND runs.ended IS NULL"""
    row = store.one(sql, WORKING, session)
    return Held(row["lane"], row["id"], session, row["kind"], row["claimed"]) if row and session else None


def last_run(store: Store, session: str):
    return store.one("SELECT * FROM runs WHERE session = ? ORDER BY id DESC LIMIT 1", session) if session else None


def require(store: Store, session: str, lane: str = "") -> Held:
    """The lane the caller may act for, or a refusal that says why not.

    A person in a plain terminal has no session id and may act for any lane by naming it.
    """
    if not session:
        if not lane:
            raise LaneError("Which lane? Name it with --lane.")
        row = get(store, lane)
        run = store.one("SELECT * FROM runs WHERE id = ?", row["run"]) if row["run"] else None
        if row["state"] != WORKING:
            raise LaneError(f"{lane} is {row['state']}: no session is working on it.")
        return Held(lane, run["id"], run["session"], run["kind"], run["claimed"])
    mine = held(store, session)
    if mine and lane in ("", mine.lane):
        return mine
    if mine:
        raise LaneError(f"This session holds {mine.lane}, not {lane}.", NOT_YOURS)
    run = last_run(store, session)
    if run and run["outcome"] in ("abandoned", "replaced"):
        raise LaneError(
            f"This session no longer holds {run['lane']}: {run['note']}. Another session continues it. Stop here, and do "
            "not commit, push or queue anything more.",
            NOT_YOURS,
        )
    if run and run["ended"]:
        raise LaneError(f"This session's work on {run['lane']} has ended ({run['outcome']}). `lane next` says what to do.", NOT_YOURS)
    raise LaneError("This session holds no lane. `lane next` says what to do.", NOT_YOURS)


def holds(store: Store, mine: Held) -> bool:
    """Whether the lane is still in the same hands. Long commands ask again, because it may be given to another session meanwhile."""
    return store.one("SELECT 1 FROM lanes WHERE id = ? AND run = ? AND state = ?", mine.lane, mine.run, WORKING) is not None


def confirm(store: Store, mine: Held) -> None:
    """Refuse to go on for a session that has lost its lane."""
    if not holds(store, mine):
        raise LaneError(f"This session no longer holds {mine.lane}. Stop here, and do not commit, push or queue anything more.", NOT_YOURS)


# ---- releasing and claiming --------------------------------------------------------------------------------------------


def release(store: Store, lane: str, session: str) -> int:
    """Offer a ready lane to a waiting session."""
    kind = KIND[get(store, lane)["state"]]
    sql = "INSERT INTO runs (lane, kind, session, released) VALUES (?, ?, ?, ?)"
    run = store.run(sql, lane, kind, session, store.now()).lastrowid
    store.run("UPDATE lanes SET run = ? WHERE id = ?", run, lane)
    store.run("UPDATE workers SET run = ? WHERE session = ?", run, session)
    move(store, lane, RELEASED, f"run {run} ({kind}) for session {session}")
    return run


def claim(store: Store, session: str) -> Held:
    """Take the lane that was offered to this session. Doing it twice is harmless."""
    with store.tx():
        if mine := held(store, session):
            return mine
        worker = store.one("SELECT * FROM workers WHERE session = ?", session)
        run = store.one("SELECT * FROM runs WHERE id = ?", worker["run"]) if worker and worker["run"] else None
        lane = get(store, run["lane"]) if run else None
        if not lane or lane["run"] != run["id"] or lane["state"] != RELEASED:
            raise LaneError("No lane is offered to this session now. Start `lane work` in the background and wait.")
        store.run("UPDATE runs SET claimed = ? WHERE id = ?", store.now(), run["id"])
        store.run("DELETE FROM workers WHERE session = ?", session)
        move(store, lane["id"], WORKING, f"claimed by session {session}")
        return held(store, session)


def withdraw(store: Store, lane: str, why: str) -> None:
    """Take back an offer nobody claimed. The lane is ready again, as the kind of work it was."""
    row = get(store, lane)
    run = store.one("SELECT * FROM runs WHERE id = ?", row["run"])
    store.run("DELETE FROM workers WHERE session = ?", run["session"])
    _close_run(store, run["id"], "withdrawn", why)
    move(store, lane, READY[run["kind"]], why)


def takeover(store: Store, lane: str, session: str, why: str) -> Held:
    """Give a working lane to another session, which carries on at once."""
    with store.tx():
        row = get(store, lane)
        if row["state"] != WORKING:
            raise LaneError(f"{lane} is {row['state']}, not working. `lane work --lane {lane}` waits for it.")
        if mine := held(store, session):
            raise LaneError(f"This session already holds {mine.lane}.")
        _close_run(store, row["run"], "replaced", why)
        store.run("DELETE FROM workers WHERE session = ?", session)
        sql = "INSERT INTO runs (lane, kind, session, released, claimed) VALUES (?, 'handover', ?, ?, ?)"
        run = store.run(sql, lane, session, store.now(), store.now()).lastrowid
        store.run("UPDATE lanes SET run = ? WHERE id = ?", run, lane)
        move(store, lane, WORKING, f"taken over by session {session}: {why}", _and_before(why, row["reason"]))
        return held(store, session)


# ---- ending ------------------------------------------------------------------------------------------------------------


def _close_run(store: Store, run: int, outcome: str, note: str) -> None:
    store.run("UPDATE runs SET ended = ?, outcome = ?, note = ? WHERE id = ?", store.now(), outcome, note, run)


def end(store: Store, mine: Held, state: str, note: str = "") -> None:
    """End a session's work on a lane and put the lane in the state that follows."""
    with store.tx():
        confirm(store, mine)
        _close_run(store, mine.run, state, note)
        move(store, mine.lane, state, note, note)


def _and_before(why: str, before: str) -> str:
    """A new reason, with the one before it: a session that is gone may not have done anything about that."""
    return f"{why}{EARLIER}{before.rpartition(EARLIER)[2]}" if before else why


def abandon(store: Store, lane: str, why: str) -> None:
    """Give up on a lane's session. The next one starts from the branch and any note that is there."""
    with store.tx():
        row = get(store, lane)
        if row["state"] not in ACTIVE:
            raise LaneError(f"{lane} is {row['state']}: no session holds it.")
        run = store.one("SELECT * FROM runs WHERE id = ?", row["run"])
        store.run("DELETE FROM workers WHERE session = ?", run["session"])
        _close_run(store, run["id"], "abandoned", why)
        reason = _and_before(f"the last session was given up on: {why}", row["reason"])
        move(store, lane, HANDOVER, f"given up: {why}", reason)


def landed(store: Store, lane: str, commit: str, how: str) -> None:
    with store.tx():
        store.run("UPDATE lanes SET landed = ? WHERE id = ?", commit, lane)
        move(store, lane, DONE, f"landed as {commit[:10]} ({how})", "")


def resume(store: Store, lane: str, reason: str) -> None:
    """Make a paused or queued lane ready again, with the reason its next session is told."""
    with store.tx():
        state = get(store, lane)["state"]
        if state not in (PAUSED, QUEUED):
            raise LaneError(f"{lane} is {state}; only a paused or queued lane can be resumed.")
        move(store, lane, RESUME, reason, reason)


# ---- sessions that wait ------------------------------------------------------------------------------------------------


def register(store: Store, session: str, lane: str = "", model: str = "", effort: str = "") -> str:
    """Put a session in the pool of waiting workers. Returns the token of this wait; a newer wait replaces an older one."""
    token = uuid.uuid4().hex
    with store.tx():
        before = store.one("SELECT run FROM workers WHERE session = ?", session)
        sql = "INSERT OR REPLACE INTO workers (session, wait, lane, model, effort, run, since, seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        now = store.now()
        store.run(sql, session, token, lane, model, effort, before["run"] if before else None, now, now)
    return token


def still_waiting(store: Store, session: str, token: str):
    """The session's place in the pool, or None when it has lost it. With another token it belongs to a newer wait.

    Also shows that the session is alive.
    """
    row = store.one("SELECT * FROM workers WHERE session = ?", session)
    if row and row["wait"] == token and store.now() - row["seen"] >= WAIT_BEAT_SECONDS:
        store.run("UPDATE workers SET seen = ? WHERE session = ? AND wait = ?", store.now(), session, token)
    return row


def stop_waiting(store: Store, session: str, token: str) -> bool:
    """Leave the pool. False when it is too late: a lane has just been offered, and the next `lane work` shows it."""
    return store.run("DELETE FROM workers WHERE session = ? AND wait = ? AND run IS NULL", session, token).rowcount > 0
