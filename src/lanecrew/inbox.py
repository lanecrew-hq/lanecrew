"""What sessions tell each other: events for the orchestrator, messages for lanes, and questions with their answers.

Reading an event only leases it. An orchestrator that dies between reading and acting loses nothing: the event is offered
again when the lease runs out. `lane ack` is what says it was handled.
"""

from __future__ import annotations

import json

from . import lanes
from .errors import LaneError
from .store import Store

LEASE_SECONDS = 30 * 60
HOUR = 3600


def raise_event(store: Store, key: str, text: str, urgent: bool = False, every: float | None = None) -> bool:
    """Tell the orchestrator something once. With `every`, a handled event comes back when it still holds that much later."""
    with store.tx():
        last = store.one("SELECT * FROM events WHERE key = ? ORDER BY id DESC LIMIT 1", key)
        if last and (last["done"] is None or every is None or store.now() - last["created"] < every):
            return False
        sql = "INSERT INTO events (key, text, urgent, created) VALUES (?, ?, ?, ?)"
        store.run(sql, key, text, int(urgent), store.now())
        store.note(f"event {key}: {text}")
    return True


def pending(store: Store) -> list:
    return store.all("SELECT * FROM events WHERE done IS NULL ORDER BY id")


def unread(store: Store) -> list:
    """Pending events that nobody is handling now."""
    return [event for event in pending(store) if event["leased_until"] < store.now()]


def lease(store: Store, events: list) -> None:
    for event in events:
        store.run("UPDATE events SET leased_until = ? WHERE id = ?", store.now() + LEASE_SECONDS, event["id"])


def close(store: Store, key: str) -> str:
    """Mark an event as handled because a command has just done what it asked for. Returns what to add to the answer."""
    row = store.one("SELECT id FROM events WHERE key = ? AND done IS NULL", key)
    if not row:
        return ""
    store.run("UPDATE events SET done = ? WHERE id = ?", store.now(), row["id"])
    return f" Event {row['id']} is handled with that."


def forget(store: Store, key: str) -> None:
    """The cause of an event is gone. If it comes back, that is news again."""
    store.run("UPDATE events SET key = '', done = coalesce(done, ?) WHERE key = ?", store.now(), key)


def acknowledge(store: Store, ids: list[int]) -> int:
    """Mark events as handled, and return how many were not yet. Without ids: every event that was shown and is still leased."""
    handled = 0
    with store.tx():
        if not ids:
            ids = [event["id"] for event in pending(store) if event["leased_until"] >= store.now()]
        for event_id in ids:
            if not store.one("SELECT 1 FROM events WHERE id = ?", event_id):
                raise LaneError(f"There is no event {event_id}.")
            handled += store.run("UPDATE events SET done = ? WHERE id = ? AND done IS NULL", store.now(), event_id).rowcount
    return handled


# ---- messages to a lane ------------------------------------------------------------------------------------------------


def tell(store: Store, lane: str, text: str) -> None:
    """Leave a message for a lane. Its session sees it at its next command, or when it next starts."""
    lanes.get(store, lane)
    store.run("INSERT INTO messages (lane, text, created) VALUES (?, ?, ?)", lane, text, store.now())
    store.note(f"message: {text}", lane)


def take_messages(store: Store, lane: str) -> list[str]:
    """The lane's unread messages, marked as delivered."""
    if not store.one("SELECT 1 FROM messages WHERE lane = ? AND delivered IS NULL", lane):
        return []
    with store.tx():
        rows = store.all("SELECT * FROM messages WHERE lane = ? AND delivered IS NULL ORDER BY id", lane)
        store.run("UPDATE messages SET delivered = ? WHERE lane = ? AND delivered IS NULL", store.now(), lane)
    return [row["text"] for row in rows]


# ---- questions ---------------------------------------------------------------------------------------------------------


def ask(store: Store, lane: str, text: str, options: list[str], recommend: str, blocks: str) -> int:
    """Record a question for a person and wake the orchestrator, which relays it. Without a lane it is the orchestrator's own."""
    text = text.strip()
    if not text:
        raise LaneError("The question is empty.")
    with store.tx():
        sql = "INSERT INTO questions (lane, text, options, recommend, blocks, asked) VALUES (?, ?, ?, ?, ?, ?)"
        number = store.run(sql, lane, text, json.dumps(options), recommend, blocks, store.now()).lastrowid
        raise_event(store, f"question-{number}", question_text(store, number), urgent=True)
        if not lane:  # it knows its own question; the event is there for [notify], and as a reminder later
            lease(store, [event for event in pending(store) if event["key"] == f"question-{number}"])
    return number


def question_text(store: Store, number: int) -> str:
    row = question(store, number)
    lines = [f"Question {number} from {row['lane'] or 'the orchestrator'}: {row['text']}"]
    lines += [f"  option {index}: {option}" for index, option in enumerate(json.loads(row["options"]), 1)]
    if row["recommend"]:
        lines.append(f"  recommended: {row['recommend']}")
    if row["blocks"]:
        lines.append(f"  waits on it: {row['blocks']}")
    lines.append(f'  answer with: lane answer {number} "..."')
    return "\n".join(lines)


def question(store: Store, number: int):
    row = store.one("SELECT * FROM questions WHERE id = ?", number)
    if not row:
        raise LaneError(f"There is no question {number}.")
    return row


def open_questions(store: Store) -> list:
    return store.all("SELECT * FROM questions WHERE answered IS NULL ORDER BY id")


def paused_for(number: int) -> str:
    """The reason a lane that stopped for a question carries; `answer` looks for it."""
    return f"waits for the answer to question {number}"


def answer(store: Store, number: int, text: str) -> str:
    """Record the answer, pass it to the lane, and let the lane go on if it stopped for this question."""
    with store.tx():
        row = question(store, number)
        if row["answered"]:
            raise LaneError(f"Question {number} was already answered: {row['answer']}")
        options = json.loads(row["options"])
        if text.strip().isdecimal() and 0 < int(text) <= len(options):
            text = f"option {int(text)}: {options[int(text) - 1]}"
        store.run("UPDATE questions SET answer = ?, answered = ? WHERE id = ?", text, store.now(), number)
        closed = close(store, f"question-{number}")
        store.note(f"question {number} answered: {text}", row["lane"])
        if not row["lane"]:
            return "Recorded." + closed
        reply = f"Your question {number} ({row['text'].splitlines()[0]}) is answered: {text}"
        lane = lanes.get(store, row["lane"])
        if lane["state"] == lanes.PAUSED and lane["reason"] == paused_for(number):
            lanes.resume(store, row["lane"], reply)
            return f"Recorded. {row['lane']} stopped for this and goes on now.{closed}"
        tell(store, row["lane"], reply)
        return f"Recorded. {row['lane']} is told at its next command.{closed}"
