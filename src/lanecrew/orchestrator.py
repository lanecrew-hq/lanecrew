"""The orchestrator's side of a batch: starting it, seeing where it stands, handling what comes in, and closing it."""

from __future__ import annotations

import json
import shutil
import time
import uuid
from collections import Counter
from pathlib import Path

from . import inbox, jobs, lanes, ports, project, qa, scheduler, worker
from . import plan as plans
from .app import App
from .errors import NOT_YOURS, NOTHING_YET, REFUSED, LaneError
from .mergequeue import MergeQueue
from .plan import Lane, Plan
from .words import count, hang, history_line, span

POLL_SECONDS = 2
CONDUCTOR_SECONDS = 120  # how long the conductor may be gone before the orchestrator is told
LOG = "log.txt"  # the history of a closed batch, in its archive
PROMPTS = {
    "worker": "You are a lanecrew worker in this repository. Run `lane guide worker` and follow it.",
    "orchestrator": "You are the lanecrew orchestrator in this repository. Run `lane guide orchestrator` and follow it.",
}
# What belongs to one batch. Local pull requests, running jobs and the queue's own batches outlive it.
TABLES = ("lanes", "runs", "workers", "events", "messages", "questions", "checkpoints", "receipts", "history")
KEYS = ("batch", "orchestrator", "cap", "hold", "wanting", "inbox_wait", "landings_told", "sessions")


def worker_prompt(lane: str = "") -> str:
    """What to paste into a new session."""
    only = f" Your lane is {lane}: wait for it with `lane work --lane {lane}`. When it has landed, you are finished."
    return PROMPTS["worker"] + (only if lane else "")


def sessions_wanted(app: App, plan: Plan, wanting: list[str]) -> str:
    listed = ", ".join(lane + scheduler.kind_of_session(plan.lane(lane)) for lane in wanting)
    return (
        f"These lanes can start, but no session waits for them: {listed}.\n"
        f"Open one Claude Code session for each in {app.cfg.root.as_posix()} and paste this into it:\n  {worker_prompt()}"
    )


# ---- before and at the start -------------------------------------------------------------------------------------------


def check(app: App) -> tuple[int, str]:
    """Everything that is wrong or doubtful about the plan, and what each lane would wait for."""
    plan = app.plan()
    if plan.errors:
        return REFUSED, "The plan has errors:\n" + "\n".join(f"- {error}" for error in plan.errors)
    lines = [f"{plan.name}: {count(len(plan.lanes), 'lane')}, up to {scheduler.cap(app.store, plan)} at a time."]
    lines += [f"- {warning}" for warning in [*plans.warnings(app.cfg, plan), project.not_pushed(app.repo)] if warning]
    waits = scheduler.look(app.cfg, app.store, plan).waits
    states = {row["id"]: row["state"] for row in app.store.all("SELECT id, state FROM lanes")}
    width = max(len(lane.id) for lane in plan.lanes)
    for lane in plan.lanes:
        state = states.get(lane.id, lanes.WAITING)
        lines.append(f"  {lane.id:<{width}}  {waits.get(lane.id) or ('can start at once' if state in lanes.KIND else state)}")
    return 0, "\n".join(lines)


def start(app: App) -> str:
    """Start the batch that plan.toml describes. The session that does this is its orchestrator."""
    store, cfg, plan = app.store, app.cfg, app.plan()
    if plan.errors:
        raise LaneError("The plan has errors. `lane check` lists them.")
    if scheduler.started(store):
        name = store.get("batch")["name"]
        raise LaneError(f"Batch {name} is running already. Lanes that you add to the plan join it by themselves.")
    if cfg.queue.mode == "local":
        jobs.require_gate_command(cfg)
    app.repo.fetch()
    base = app.repo.rev(app.repo.main_ref)
    if not base:
        raise LaneError(f"The main branch {cfg.project.main} has no commit yet, or has another name: see [project] main.")
    with store.tx():
        store.set("batch", {"name": plan.name, "state": "running", "started": store.now(), "base": base})
        store.set("orchestrator", app.session)
        store.note(f"batch {plan.name} started with {count(len(plan.lanes), 'lane')} on {base[:10]}")
    found = app.advance()
    lines = [
        f"Batch {plan.name} is running: {count(len(plan.lanes), 'lane')}, up to {scheduler.cap(store, plan)} at a time. "
        f"When work has passed its tests, {app.repo.landing_place()}."
    ]
    if found.release:
        lines.append(f"Offered to waiting sessions: {', '.join(lane for lane, _ in found.release)}.")
    if found.wanting and cfg.launch.command:
        lines.append(f"The conductor starts sessions for: {', '.join(found.wanting)}.")
    elif found.wanting:
        lines.append(sessions_wanted(app, plan, found.wanting))
    if warning := project.not_pushed(app.repo):
        lines.append(f"Note: {warning}.")
    if not app.conductor_runs():
        lines.append("No conductor is running. Start `lane conductor` in a terminal of its own and leave it open: it lands the work.")
    if why := store.get("queue_paused"):
        lines.append(f"The merge queue is still paused: {why}. Nothing lands before `lane mq resume`.")
    lines.append("Then start `lane inbox --wait` in the background: it ends when something needs you.")
    return "\n".join(lines)


def take_role(app: App) -> str:
    """Make this session the orchestrator, for example because the one before it is full or gone."""
    if not app.session:
        raise LaneError("The orchestrator is a Claude Code session: run this inside one.")
    app.store.set("orchestrator", app.session)
    app.store.note(f"session {app.session} is the orchestrator now")
    return "This session is the orchestrator now. Read `lane guide orchestrator` and `lane status`, then run `lane inbox`."


# ---- what comes in -----------------------------------------------------------------------------------------------------


def show_inbox(app: App) -> str:
    """Every event that was not acknowledged yet, also those that were shown before."""
    events = inbox.pending(app.store)
    if app.session and app.session == app.store.get("orchestrator"):
        inbox.lease(app.store, events)
    return _events_text(app, events) if events else "\n".join([*_landed_since(app), "Nothing needs you now."])


def wait_inbox(app: App, minutes: float = 0) -> tuple[int, str]:
    """Wait for events that were not shown yet. Like `lane work`, it runs in the background and wakes the session by ending."""
    store = app.store
    if not scheduler.started(store):
        raise LaneError("No batch is running, so nothing will come in. `lane start` starts one.")
    if app.session and store.get("orchestrator") not in (None, "", app.session):
        raise LaneError("Another session is the orchestrator. To take its place, run `lane orchestrate`.", NOT_YOURS)
    if app.session:
        store.set("orchestrator", app.session)
    token = uuid.uuid4().hex
    store.set("inbox_wait", token)
    deadline = store.now() + minutes * 60 if minutes else float("inf")
    alone_since = 0.0
    while True:
        if not scheduler.started(store):
            return 0, "The batch is closed."
        if store.get("inbox_wait") != token:
            return 0, "Another `lane inbox --wait` took over from this one. Nothing to do here."
        alone_since = 0.0 if app.conductor_runs() else alone_since or store.now()
        if alone_since and store.now() - alone_since >= CONDUCTOR_SECONDS:
            text = (
                "The conductor is not running, so nothing lands and no other lane starts. Ask the person in charge to run "
                "`lane conductor` in a terminal and to leave that open."
            )
            inbox.raise_event(store, "conductor-gone", text, urgent=True, every=inbox.HOUR)
        events = inbox.unread(store)
        oldest = min((event["created"] for event in events), default=0)
        # a short pause, so that things that happen together wake the session once
        if events and (any(event["urgent"] for event in events) or store.now() - oldest >= app.cfg.conductor.group_seconds):
            inbox.lease(store, events)
            return 0, _events_text(app, events)
        if store.now() >= deadline:
            return NOTHING_YET, "Nothing yet. Start `lane inbox --wait` in the background again."
        time.sleep(POLL_SECONDS)


def _events_text(app: App, events: list) -> str:
    lines = []
    for event in events:
        urgent = ", urgent" if event["urgent"] else ""
        lines.append(f"Event {event['id']}, {span(app.store.now() - event['created'])} ago{urgent}\n{event['text']}\n")
    lines += _landed_since(app)
    lines.append(f"When you have handled them: lane ack {' '.join(str(event['id']) for event in events)}")
    lines.append("Then wait for the next: `lane inbox --wait` in the background.")
    return "\n".join(lines)


def _landed_since(app: App) -> list[str]:
    """What landed since the orchestrator was last told. No event says so, because nothing has to be done about it."""
    store = app.store
    sql = "SELECT * FROM lanes WHERE state = ? AND since > ? ORDER BY since"
    rows = store.all(sql, lanes.DONE, store.get("landings_told", 0))
    if app.session and app.session == store.get("orchestrator"):
        store.set("landings_told", store.now())
    lines = [f"  {row['id']} (#{row['pr']}), noticed:{_noticed(row, 4)}" for row in rows]
    return ["Landed since the last time:", *lines, ""] if lines else []


def _noticed(row, width: int) -> str:
    """What a lane noticed outside its task: on the same line, or as a block below it."""
    text = row["noticed"] or "nothing"
    return f"\n{' ' * width}{hang(text, width)}" if "\n" in text else f" {text}"


def show(app: App, name: str) -> str:
    """One lane as a reader needs it who judges the work: the brief, what changed, and the pull request with its evidence."""
    store, cfg, repo = app.store, app.cfg, app.repo
    row, lane = lanes.get(store, name), app.plan().lane(name) or Lane(name)
    run = store.one("SELECT * FROM runs WHERE id = ?", row["run"]) if row["run"] else None
    lines = [f"{name}: {lane.title}" if lane.title else name]
    lines.append(f"{row['state']}: {_what(app, row, run, '')}".rstrip(": "))
    lines.append(f"Brief: {plans.brief_path(cfg, name).as_posix()}")
    if numbers := row["state"] == lanes.WORKING and ports.text(cfg, store, name):
        lines.append(f"Port numbers: {numbers}")
    base, head = _own_change(app, row)
    if files := sorted(repo.changed(base, head)) if head else []:
        listed = ", ".join(files[:12]) + (f" and {len(files) - 12} more" if len(files) > 12 else "")
        lines.append(f"Changed: {listed}\nSee it: git diff {repo.rev(base)[:10]}...{head[:10]}")
    reviews = {}
    for receipt, review in jobs.lane_receipts(store, "review", name):
        reviews.setdefault(review["by"], (receipt["head"], review))  # the newest of each reviewer
    for by, (commit, review) in reviews.items():
        words = f"{count(review['findings'], 'finding')}, {review['fixed']} fixed" + (f" ({review['notes']})" * bool(review["notes"]))
        lines.append(f"Reviewed by {by} at {commit[:10]}: {words}")
    if checked := qa.last(store, qa.CHECKED, name):
        lines.append(f"Checked by its tester at {checked['head'][:10]}: {qa.verdict_text(checked)}\nIts report: {checked['report']}")
    change = app.forge.get(row["pr"]) if row["pr"] else None
    if change:
        lines += [f"Pull request #{change.number}: {change.title} {change.url}".rstrip(), "", change.body.strip()]
    return "\n".join(lines)


def _own_change(app: App, row) -> tuple[str, str]:
    """The main branch before a lane landed, and the lane's last commit. Between them is what the lane changed."""
    head = app.repo.rev(f"refs/heads/{app.cfg.branch(row['id'])}")
    if not row["landed"]:
        return app.repo.main_ref, head
    for batch in app.store.all("SELECT * FROM batches WHERE state = 'landed' ORDER BY id DESC"):
        for member in json.loads(batch["members"]):
            if member["n"] == row["pr"]:
                return batch["base"], member["head"]
    return f"{row['landed']}^", head  # a person merged it


# ---- where it stands ---------------------------------------------------------------------------------------------------


def status(app: App) -> dict:
    """What `lane status` shows, as plain data. `lane status --json` prints it for tools of your own."""
    store, now = app.store, app.store.now()
    batch = store.get("batch")
    try:
        plan = app.plan()
        problems = list(plan.errors)
    except LaneError as error:
        plan, problems = Plan("batch"), [str(error)] if batch else []
    waits = scheduler.look(app.cfg, store, plan).waits if plan.lanes and not problems else {}
    rows = {row["id"]: row for row in store.all("SELECT * FROM lanes")}
    listed = []
    for lane_id in [lane.id for lane in plan.lanes] + [lane_id for lane_id in rows if not plan.lane(lane_id)]:
        lane, row = plan.lane(lane_id) or Lane(lane_id), rows.get(lane_id)
        run = store.one("SELECT * FROM runs WHERE id = ?", row["run"]) if row and row["run"] else None
        listed.append(
            {
                "id": lane_id,
                "title": lane.title,
                "state": row["state"] if row else lanes.WAITING,
                "since": row["since"] if row else None,
                "session": run["session"] if run and row["state"] in lanes.ACTIVE else "",
                "pull_request": row["pr"] if row else None,
                "what": _what(app, row, run, waits.get(lane_id, "")),
            }
        )
    testing = store.one("SELECT * FROM batches WHERE state = 'testing' ORDER BY id DESC LIMIT 1")
    return {
        "batch": {**batch, "goal": plan.goal, "measure": plan.measure} if batch else None,
        "problems": problems,
        "cap": scheduler.cap(store, plan),
        "hold": store.get("hold", ""),
        "lanes": listed,
        "waiting_sessions": [{key: row[key] for key in ("session", "lane", "model", "effort")} for row in scheduler.live_waits(store)],
        "conductor_runs": app.conductor_runs(),
        "queue": {
            "mode": app.cfg.queue.mode,
            "paused": store.get("queue_paused", ""),
            "testing": [member["n"] for member in json.loads(testing["members"])] if testing else [],
            "testing_main": bool(testing and testing["probe"]),
            "since": testing["created"] if testing else None,
        },
        "jobs": [{"what": row["what"], "lane": row["lane"], "running": bool(row["granted"])} for row in jobs.live(store)],
        "questions": [{"id": row["id"], "lane": row["lane"], "text": row["text"]} for row in inbox.open_questions(store)],
        "events": len(inbox.pending(store)),
        "now": now,
    }


def _what(app: App, row, run, waits: str) -> str:
    if waits or not row:
        return waits
    if row["state"] == lanes.WORKING:
        return worker.last_sign(app, run["session"]) + (f", pull request #{row['pr']}" if row["pr"] else "")
    if row["state"] == lanes.RELEASED:
        return "offered to a session that has not taken it yet"
    if row["state"] == lanes.QUEUED:
        return f"pull request #{row['pr']}"
    if row["state"] == lanes.DONE:
        return f"pull request #{row['pr']} landed as {row['landed'][:10]}"
    return row["reason"]


def status_text(app: App) -> str:
    data = status(app)
    batch, table, queue = data["batch"], data["lanes"], data["queue"]
    lines = []
    if not batch:
        lines.append("No batch is running. `lane check` looks at the plan, `lane start` starts it.")
    else:
        done = sum(1 for lane in table if lane["state"] == lanes.DONE)
        active = sum(1 for lane in table if lane["state"] in lanes.ACTIVE)
        free = Counter(session["model"] for session in data["waiting_sessions"] if not session["lane"])
        kinds = ", ".join(f"{number} {model or 'any model'}" for model, number in sorted(free.items())) if any(free) else ""
        lines.append(
            f"Batch {batch['name']}, running for {span(data['now'] - batch['started'])}: {done} of {len(table)} lanes landed, "
            f"{active} of {data['cap']} places taken, {count(free.total(), 'session')} waiting for a lane{f' ({kinds})' if kinds else ''}."
        )
        if batch["goal"]:
            lines.append(f"Goal: {batch['goal']}")
    lines += [f"Problem in the plan: {problem}" for problem in data["problems"]]
    if data["hold"]:
        lines.append(f"The whole batch is held: {data['hold']}")
    if not data["conductor_runs"]:
        lines.append("The conductor is not running: start `lane conductor` in a terminal.")
    if queue["paused"]:
        lines.append(f"The queue is paused: {queue['paused']}")
    if queue["testing"]:
        numbers = " ".join(f"#{number}" for number in queue["testing"])
        main = f" It failed, so {app.cfg.project.main} is tested by itself now." if queue["testing_main"] else ""
        lines.append(f"The queue has been testing {numbers} for {span(data['now'] - queue['since'])}.{main}")
    if table:
        width = max(len(lane["id"]) for lane in table)
        lines.append("")
        for lane in table:
            since = span(data["now"] - lane["since"]) if lane["since"] and batch else ""
            what = (lane["what"] or "").splitlines()
            lines.append(f"  {lane['id']:<{width}}  {lane['state']:<9} {since:>10}  {what[0][:110] if what else ''}".rstrip())
    if data["jobs"]:
        lines += ["", *(f"  {'running' if job['running'] else 'in line'}: {job['what']} ({job['lane']})" for job in data["jobs"])]
    if data["questions"]:
        lines += ["", *(f"  Question {q['id']} ({q['lane'] or 'orchestrator'}): {q['text']}" for q in data["questions"])]
    if data["events"]:
        lines += ["", f"  {count(data['events'], 'event')} in `lane inbox`."]
    return "\n".join(lines)


# ---- the end -----------------------------------------------------------------------------------------------------------


def close(app: App, measured: str = "", force: bool = False) -> str:
    """End the batch: write what happened, keep a copy of its state, and clear the table for the next one."""
    store, cfg = app.store, app.cfg
    if not scheduler.started(store):
        raise LaneError("No batch is running.")
    plan = app.plan()
    rows = store.all("SELECT * FROM lanes")
    unfinished = [row["id"] for row in rows if row["state"] != lanes.DONE]
    if unfinished and not force:
        raise LaneError(f"These lanes have not landed: {', '.join(unfinished)}. To close without them: lane close --force")
    if plan.measure and not measured and not force:
        raise LaneError(f'First measure what the plan promised ({plan.measure}). Then: lane close --measured "<result>"')
    for row in rows:
        if row["state"] == lanes.QUEUED:
            MergeQueue(cfg, store, app.repo, app.forge).leave(row["pr"])
    folder = _new_archive_folder(app, plan.name)
    (folder / "summary.md").write_text(summary(app, plan, measured), encoding="utf-8", newline="\n")
    history = [history_line(row, full=True) for row in store.all("SELECT * FROM history ORDER BY id")]
    (folder / LOG).write_text("\n".join(history) + "\n", encoding="utf-8", newline="\n")
    store.run("VACUUM INTO ?", str(folder / "state.db"))
    lines = cleanup(app)
    if not store.one("SELECT 1 FROM batches WHERE state = 'testing'"):  # the worktree in which the queue tested
        app.repo.attempt("worktree", "remove", "--force", str(cfg.worktrees / ".queue"))
    with store.tx():
        for table in TABLES:
            store.run(f"DELETE FROM {table}")
        for key in KEYS:
            store.set(key, None)
    for name in (plans.FILE, "briefs", "notes", "qa"):
        try:
            if cfg.path(name).exists():
                shutil.move(cfg.path(name), folder / name)
        except OSError as error:
            lines.append(f"{name} stays where it is: {error}")
    if behind := app.repo.apart()[1]:  # the queue lands on the remote, and leaves the person's own checkout alone
        main, commits = cfg.project.main, count(behind, "commit")
        lines.append(f"{main} on this computer is {commits} behind {app.repo.remote}. To get what has landed, on {main}: git pull")
    if app.conductor_runs():
        lines.append("Nothing is left to do for the conductor and the other sessions: they can be stopped.")
    files = [f"Summary: {(folder / 'summary.md').as_posix()}", f"Everything that happened: {(folder / LOG).as_posix()}"]
    return "\n".join([f"Batch {plan.name} is closed.", *files, *lines])


def last_log(app: App) -> str:
    """Where the log of the batch is that was closed last, or ""."""
    found = sorted(app.cfg.path("archive").glob(f"*/{LOG}"), key=lambda path: path.stat().st_mtime)
    return found[-1].as_posix() if found else ""


def _new_archive_folder(app: App, name: str) -> Path:
    day = time.strftime("%Y-%m-%d", time.localtime(app.store.now()))
    for number in range(1, 1000):
        folder = app.cfg.path("archive", f"{day}-{name}" + (f"-{number}" if number > 1 else ""))
        if not folder.exists():
            folder.mkdir(parents=True)
            return folder
    raise LaneError(f"There are too many archived batches called {name} today.")


def summary(app: App, plan: Plan, measured: str) -> str:
    """What the batch did, in Markdown."""
    store = app.store
    batch, now = store.get("batch"), store.now()
    lines = [f"# Batch {plan.name}", ""]
    if plan.goal:
        lines.append(f"- Goal: {plan.goal}")
    if plan.measure:
        lines.append(f"- Measured by: {plan.measure}")
    lines.append(f"- Result: {measured or 'not measured'}")
    started = time.strftime("%Y-%m-%d %H:%M", time.localtime(batch["started"]))
    lines += [f"- Started {started}, ran for {span(now - batch['started'])}", "", "## Lanes", ""]
    lines += ["| Lane | Title | State | Pull request | Sessions | Sent back | Claim to landing |", "|---|---|---|---|---|---|---|"]
    sent_back = store.all("SELECT * FROM history WHERE text LIKE ? ORDER BY id", f"{lanes.RESUME}: {lanes.SENT_BACK}%")
    rows = store.all("SELECT * FROM lanes ORDER BY since")
    for row in rows:
        lane = plan.lane(row["id"]) or Lane(row["id"])
        runs = store.all("SELECT * FROM runs WHERE lane = ? AND claimed IS NOT NULL ORDER BY id", row["id"])
        took = span(row["since"] - runs[0]["claimed"]) if runs and row["state"] == lanes.DONE else ""
        back = sum(1 for entry in sent_back if entry["lane"] == row["id"])
        pull = f"#{row['pr']}" if row["pr"] else ""
        title = lane.title.replace("|", "\\|")
        lines.append(f"| {row['id']} | {title} | {row['state']} | {pull} | {len(runs)} | {back} | {took} |")
    told = [row for row in rows if row["noticed"].strip(" .").lower() not in ("", "nothing", "none")]
    noticed = [f"- {row['id']}:{_noticed(row, 2)}" for row in told]
    returned = [f"- {row['lane']}: {row['text'].splitlines()[0].partition(': ')[2]}" for row in sent_back]
    passed = [f"- {row['name']}: {hang(row['note'], 2)}" for row in store.all("SELECT * FROM checkpoints ORDER BY passed")]
    asked = [
        f"- {row['lane'] or 'Orchestrator'}: {hang(row['text'], 2)}\n  - {hang(row['answer'] or 'Not answered.', 4)}"
        for row in store.all("SELECT * FROM questions ORDER BY id")
    ]
    parts = {"Noticed on the way": noticed, "Sent back by the queue": returned, "Checkpoints": passed, "Questions": asked}
    for title, entries in parts.items():
        if entries:
            lines += ["", f"## {title}", "", *entries]
    return "\n".join(lines) + "\n"


def cleanup(app: App, names: list[str] | None = None) -> list[str]:
    """Remove the worktrees and branches of lanes that landed. Returns a line for each: removed, or why it was kept."""
    states = {row["id"]: row["state"] for row in app.store.all("SELECT id, state FROM lanes")}
    folder = app.cfg.worktrees
    found = sorted(path.name for path in folder.iterdir() if path.is_dir()) if folder.is_dir() else []
    lines = []
    for lane in names or [name for name in found if not name.startswith(".")]:
        state = states.get(lane, "")  # none: it is left from a batch that was closed
        if lane not in found:
            lines.append(f"{lane}: has no worktree")
        elif not state and app.repo.branch_in(app.repo.worktree(lane)) != app.cfg.branch(lane):
            if names:  # otherwise it is a folder of yours, and nobody has asked about that
                lines.append(f"{lane}: kept, because it is not the worktree of a lane")
        elif state not in ("", lanes.DONE):
            lines.append(f"{lane}: kept, because it is {state}")
        else:
            head = app.repo.rev("HEAD", cwd=app.repo.worktree(lane))
            landed = state == lanes.DONE and jobs.latest_receipt(app.store, "queued", head) is not None
            why = app.repo.remove_worktree(lane, landed)
            lines.append(f"{lane}: kept, because {why}" if why else f"{lane}: worktree and branch removed")
    return lines
