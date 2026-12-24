"""Which lane starts next, and for whom.

`decide` is a pure function of the plan and the state, so every rule can be tested without a batch. `advance` applies it
in one transaction. The conductor calls it on every pass, and each command that changes a lane calls it too, so a freed
place is filled at once and not a minute later.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import inbox, lanes
from . import plan as plans
from .config import Config
from .errors import LaneError
from .plan import Lane, Plan
from .store import Store

FIRST = {lanes.RESUME: 0, lanes.HANDOVER: 1, lanes.WAITING: 2}  # work that is nearly finished goes before new work
DEAD_WAIT_SECONDS = 90  # a waiting session that was silent for this long is not offered anything


@dataclass
class Decisions:
    release: list[tuple[str, str]] = field(default_factory=list)  # (lane, session)
    wanting: list[str] = field(default_factory=list)  # could start now, but no session waits that fits
    waits: dict[str, str] = field(default_factory=dict)  # lane -> why it is not running, in words
    checkpoints: dict[str, list[str]] = field(default_factory=dict)  # checkpoint -> lanes that need only that
    unbriefed: dict[str, str] = field(default_factory=dict)  # lane -> what is wrong with its brief


def decide(
    plan: Plan,
    rows: dict,
    workers: list,
    passed: set[str],
    cap: int,
    fixups: int = 0,
    held: str = "",
    brief_problem=lambda lane_id: "",
) -> Decisions:
    """Plan order is priority order. `rows` maps lane id to its state row; `workers` are the sessions that wait.

    Lanes that the queue sent back may use `fixups` places above the cap: their work is done but for a repair, and every lane
    behind them may need it.
    """
    found = Decisions()
    active = [lane for lane in plan.lanes if rows[lane.id]["state"] in lanes.ACTIVE]
    free = cap - sum(1 for row in rows.values() if row["state"] in lanes.ACTIVE)
    pool = [worker for worker in workers if not worker["run"]]
    ready = []
    for lane in sorted(plan.lanes, key=lambda lane: FIRST.get(rows[lane.id]["state"], 9)):
        row = rows[lane.id]
        if row["state"] not in lanes.KIND:
            continue
        if why := _blocked(lane, row, rows, passed, held, brief_problem, found):
            found.waits[lane.id] = why
        else:
            ready.append((lane, fixups if row["state"] == lanes.RESUME and row["reason"].startswith(lanes.SENT_BACK) else 0))

    without_session = []
    for lane, extra in ready:
        worker = _pick(pool, lane)
        why = _no_room(lane, active, free + extra)
        if why:
            found.waits[lane.id] = why
        elif worker is None:
            without_session.append((lane, extra))
        else:
            pool.remove(worker)
            found.release.append((lane.id, worker["session"]))
            active.append(lane)
            free -= 1
    for lane, extra in without_session:  # only for places that no waiting session could fill
        why = _no_room(lane, active, free + extra)
        if not why:
            found.wanting.append(lane.id)
            active.append(lane)
            free -= 1
            why = f"needs a session{kind_of_session(lane)}"
        found.waits[lane.id] = why
    return found


def _blocked(lane: Lane, row, rows: dict, passed: set[str], held: str, brief_problem, found: Decisions) -> str:
    if row["hold"]:
        return f"held: {row['hold']}"
    if held:
        return f"the whole batch is held: {held}"
    missing = [dep for dep in lane.deps if rows[dep]["state"] != lanes.DONE]
    if missing:
        then = f", then checkpoint {lane.checkpoint}" if lane.checkpoint and lane.checkpoint not in passed else ""
        return f"after {', '.join(missing)}{then}"
    if lane.checkpoint and lane.checkpoint not in passed:
        found.checkpoints.setdefault(lane.checkpoint, []).append(lane.id)
        return f"checkpoint {lane.checkpoint} has not been passed"
    if problem := brief_problem(lane.id):
        found.unbriefed[lane.id] = problem
        return f"its brief {problem}"
    return ""


def _no_room(lane: Lane, active: list[Lane], room: int) -> str:
    if clash := plans.clash(lane, active):
        return f"{clash[1]} works on {clash[0]} now"
    return "" if room > 0 else "every place is taken"


def _pick(pool: list, lane: Lane):
    """The session for a lane: one that waits for this lane by name, else the longest-waiting one that fits."""
    for worker in pool:
        if worker["lane"] == lane.id:
            return worker
    for worker in sorted(pool, key=lambda worker: worker["since"]):
        if not worker["lane"] and _fits(worker, lane):
            return worker
    return None


def _fits(worker, lane: Lane) -> bool:
    model = not lane.model or not worker["model"] or plans.family(lane.model) == plans.family(worker["model"])
    effort = not lane.effort or not worker["effort"] or lane.effort == worker["effort"]
    return model and effort


def kind_of_session(lane: Lane) -> str:
    """The model and effort a lane asks for, as " (sonnet, effort high)", or ""."""
    words = ", ".join(word for word in (lane.model, lane.effort and f"effort {lane.effort}") if word)
    return f" ({words})" if words else ""


# ---- on the real state -------------------------------------------------------------------------------------------------


def started(store: Store) -> bool:
    return store.get("batch", {}).get("state") == "running"


def cap(store: Store, plan: Plan) -> int:
    return store.get("cap") or plan.cap


def live_waits(store: Store) -> list:
    """The sessions that wait for a lane now."""
    return store.all("SELECT * FROM workers WHERE run IS NULL AND seen >= ?", store.now() - DEAD_WAIT_SECONDS)


def look(cfg: Config, store: Store, plan: Plan) -> Decisions:
    """What would be released now. `lane status` prints its reasons. The plan must be free of errors."""
    rows = {row["id"]: row for row in store.all("SELECT * FROM lanes")}
    for lane in plan.lanes:
        rows.setdefault(lane.id, {"id": lane.id, "state": lanes.WAITING, "hold": "", "reason": "", "run": None})
    passed = {row["name"] for row in store.all("SELECT name FROM checkpoints")}
    return decide(
        plan,
        rows,
        live_waits(store),
        passed,
        cap(store, plan),
        cfg.conductor.fixup_slots,
        store.get("hold", ""),
        lambda lane_id: plans.brief_problem(cfg, lane_id),
    )


def advance(cfg: Config, store: Store) -> Decisions:
    """Release every lane that can start, and tell the orchestrator what only it can unblock."""
    if not started(store):
        return Decisions()
    try:
        plan = plans.load(cfg)
        errors = plan.errors
    except LaneError as error:
        errors = (str(error),)
    if errors:
        text = "The plan has errors, so no lane is released until they are fixed: " + "; ".join(errors)
        inbox.raise_event(store, "plan-errors", text, urgent=True, every=inbox.HOUR)
        return Decisions()
    with store.tx():
        lanes.sync(store, plan)
        found = look(cfg, store, plan)
        for lane, session in found.release:
            lanes.release(store, lane, session)
        for lane in plan.lanes:
            if lane.checkpoint and lane.checkpoint not in found.checkpoints:  # passed, or it waits for a repair first
                inbox.forget(store, f"checkpoint-{lane.checkpoint}")
        for name, waiting in found.checkpoints.items():
            text = _checkpoint_text(store, plan, name, waiting)
            inbox.raise_event(store, f"checkpoint-{name}", text, every=6 * inbox.HOUR)
        for lane, problem in found.unbriefed.items():
            text = f"{lane} could start, but its brief {problem}: {plans.brief_path(cfg, lane).as_posix()}"
            inbox.raise_event(store, f"brief-{lane}", text, every=6 * inbox.HOUR)
        states = [row["state"] for row in store.all("SELECT state FROM lanes")]
        if states and all(state == lanes.DONE for state in states):
            text = "Every lane is done. Now: lane close"
            if plan.measure:
                text = f'Every lane is done. Measure what the plan promised: {plan.measure}\nThen: lane close --measured "<the result>"'
            inbox.raise_event(store, f"batch-done-{len(states)}", text, urgent=True)
    return found


def _checkpoint_text(store: Store, plan: Plan, name: str, waiting: list[str]) -> str:
    who = ", ".join(waiting)
    before = [lanes.get(store, dep) for dep in dict.fromkeys(dep for lane in waiting for dep in plan.lane(lane).deps)]
    lines = [f"Checkpoint {name}: {who} can start when you have looked at the work before it."]
    lines += [f"  lane show {row['id']}    (#{row['pr']}, landed as {row['landed'][:10]})" for row in before]
    lines.append(f'  Good: lane pass {name} "<what you checked>"')
    lines.append(f"  Not good: add a lane that repairs it, and put it into the deps of {who}. Then the checkpoint comes again after it.")
    return "\n".join(lines)
