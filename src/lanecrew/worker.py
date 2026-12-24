"""A worker session: waiting for a lane, taking it, and knowing what to do next."""

from __future__ import annotations

import json
import time

from . import config, inbox, jobs, lanes, ports, qa, scheduler
from . import plan as plans
from .app import App
from .errors import NOTHING_YET, REFUSED, LaneError
from .lanes import Held
from .words import count, read, span

POLL_SECONDS = 2


def wait(app: App, lane: str = "", model: str = "", effort: str = "", minutes: float = 0) -> tuple[int, str]:
    """Wait until this session has something to do. Returns the exit code and what to tell the session.

    It runs as a background command: it costs no tokens while it waits, and wakes the session by ending.
    """
    store, session = app.store, app.session
    if not session:
        raise LaneError("`lane work` waits on behalf of a Claude Code session, so it has to run inside one.")
    if lanes.held(store, session):
        return 0, next_step(app)
    model, effort = _remember(app, model, effort, minutes)
    lane = lane or own_lane(app)
    if lane and scheduler.started(store):
        lanes.get(store, lane)  # refuses a name that does not exist
    ran = scheduler.started(store)
    token = lanes.register(store, session, lane, model, effort)
    deadline = store.now() + minutes * 60 if minutes else float("inf")
    try:
        app.advance()
        while True:
            row = lanes.still_waiting(store, session, token)
            if row and row["wait"] != token:
                return 0, "A newer `lane work` of this session waits now, so this one ends. The newer one wakes you: nothing to do here."
            if row and row["run"]:
                return 0, offer(app, row["run"])
            running = scheduler.started(store)
            if ran and not running:
                lanes.stop_waiting(store, session, token)
                return 0, "The batch is closed, and your work is finished. Stop here."
            ran = running
            if not row:  # a lane was offered and taken back unseen, for example while the computer slept
                token = lanes.register(store, session, lane, model, effort)
                continue
            news = _news(app, lane) if lane and running else ""
            if not news and store.now() < deadline:
                time.sleep(POLL_SECONDS)
            elif lanes.stop_waiting(store, session, token) or news:
                return (0, news) if news else (NOTHING_YET, f"Nothing yet. {_standing(app, lane)} {how_to_wait(app)} again.")
    except BaseException:  # interrupted: do not leave a place in the pool that nobody fills
        lanes.stop_waiting(store, session, token)
        raise


def _remember(app: App, model: str, effort: str, minutes: float) -> tuple[str, str]:
    """Keep what a session says about itself. The next `lane work` without a model means the same one."""
    with app.store.tx():
        known = app.store.get("sessions", {})
        before = known.get(app.session, {})
        now = {"model": model or before.get("model", ""), "effort": effort or before.get("effort", ""), "minutes": minutes}
        app.store.set("sessions", {**known, app.session: now})
    return now["model"], now["effort"]


def how_to_wait(app: App) -> str:
    """In the background, or the way this session did it the last time: with a limit, when nothing would wake it."""
    minutes = app.store.get("sessions", {}).get(app.session, {}).get("minutes")
    return f"Run `lane work --for {minutes:g}`" if minutes else "Start `lane work` in the background"


def own_lane(app: App) -> str:
    """The lane this session handed to the queue, or stopped for an answer on. It waits for that one, not for another."""
    run = lanes.last_run(app.store, app.session)
    if not run or run["outcome"] not in (lanes.QUEUED, lanes.PAUSED):
        return ""
    return run["lane"] if lanes.get(app.store, run["lane"])["run"] == run["id"] else ""


def _standing(app: App, lane: str) -> str:
    """How the batch stands, for a session that waited for nothing and has to know whether going on makes sense."""
    if not scheduler.started(app.store):
        return "No batch is running."
    if lane:
        row = lanes.get(app.store, lane)
        reason = f" ({row['reason']})" if row["reason"] else ""
        return f"{lane} is {row['state']}{reason}."
    states = [row["state"] for row in app.store.all("SELECT state FROM lanes")]
    waits = [f"{name}: {why}." for name, why in app.advance().waits.items()]
    more = [f"{count(len(waits) - 5, 'more lane')} cannot start yet."] if len(waits) > 5 else []
    return " ".join([f"{states.count(lanes.DONE)} of {count(len(states), 'lane')} landed.", *waits[:5], *more])


def _news(app: App, lane: str) -> str:
    """What happened to the lane this session waits for, if it should know now."""
    row = lanes.get(app.store, lane)
    if row["state"] == lanes.DONE:
        app.store.run("UPDATE runs SET outcome = 'landed' WHERE id = ? AND session = ?", row["run"], app.session)
        return (
            f"{lane} landed as {row['landed'][:10]}. Your work on it is finished.\n"
            f"If you were started for {lane} only, or most of your context is used, stop here. Otherwise: "
            f"{how_to_wait(app)} again to take another lane."
        )
    if messages := inbox.take_messages(app.store, lane):
        return f"Message for {lane}:\n" + "\n".join(messages) + f"\nThen: {how_to_wait(app)} again."
    return ""


def offer(app: App, run_id: int) -> str:
    run = app.store.one("SELECT * FROM runs WHERE id = ?", run_id)
    minutes, reason = app.cfg.conductor.unclaimed_minutes, lanes.get(app.store, run["lane"])["reason"]
    text = f"{run['lane']} is offered to this session. Run `lane claim` now. After {minutes} minutes it goes to someone else."
    return f"{text}\nWhy it needs a session: {reason}" if reason else text


# ---- taking a lane -----------------------------------------------------------------------------------------------------


def claim(app: App) -> str:
    """Take the offered lane, make its worktree, and say everything the session needs to begin."""
    mine = lanes.claim(app.store, app.session)
    # one at a time: several `git worktree add` at once can trip over each other's lock files
    with jobs.ticket(app.cfg, app.store, mine.lane, app.session, "making a worktree", "worktree"):
        new = app.repo.add_worktree(mine.lane)
    return briefing(app, mine, new)


def briefing(app: App, mine: Held, new_worktree: bool) -> str:
    cfg, row, plan = app.cfg, lanes.get(app.store, mine.lane), app.plan()
    planned = plan.lane(mine.lane)
    kinds = {"new": "new work", "handover": "another session began it", "resume": "it came back for a change"}
    lines = [
        f"You hold {mine.lane} now ({kinds[mine.kind]}){f': {planned.title}' if planned and planned.title else ''}.",
        f"Worktree: {app.repo.worktree(mine.lane).as_posix()}  (branch {cfg.branch(mine.lane)}). Work only there.",
    ]
    if plan.goal:
        lines.append(f"The goal of the whole batch: {plan.goal}{f' (measured by: {plan.measure})' if plan.measure else ''}")
    if new_worktree and cfg.project.setup:
        lines.append("Run `lane setup` first, in the background: it prepares the new worktree.")
    if planned and planned.owns:
        lines.append(f"Files of this lane: {', '.join(planned.owns)}. Other lanes may be changing anything else.")
    if numbers := ports.text(cfg, app.store, mine.lane):
        lines.append(f"Its own port numbers: {numbers}. Commands that go through `lane` have them as environment variables.")
    if planned and planned.qa:
        if tests := qa.last(app.store, qa.TESTS, mine.lane):
            own = f", and its tests: {', '.join(tests['files'])}. Only a tester changes those" if tests["files"] else ""
            lines.append(f"The plan of its tester: {tests['report']}{own}.")
        else:
            lines.append("This lane has an independent tester: run `lane qa design` before you change anything.")
    if row["pr"]:
        lines.append(f"Its pull request: #{row['pr']}")
    if row["reason"]:
        lines.append(f"Why it needs a session: {row['reason']}")
    if _nothing_new(app, mine.lane, app.repo.rev("HEAD", cwd=app.repo.worktree(mine.lane))):
        lines.append(f"Merge the main branch into yours before you look for the cause: git merge {app.repo.main_name}")
    if app.notes_path(mine.lane).is_file():
        lines.append(f"Read the notes of the session before you first: {app.notes_path(mine.lane).as_posix()}")
    if messages := inbox.take_messages(app.store, mine.lane):
        lines += ["Messages:", *messages]
    lines.append("How to work: `lane guide worker`, if you have not read it in this session.")
    for path in (cfg.root / config.RULES, cfg.path("briefs", "COMMON.md"), plans.brief_path(cfg, mine.lane)):
        if path.is_file():
            lines += ["", f"--- {path.as_posix()} ---", read(path).strip()]
    return "\n".join(lines)


def set_up(app: App, mine: Held) -> tuple[int, str]:
    folder = app.repo.worktree(mine.lane)
    with jobs.ticket(app.cfg, app.store, mine.lane, app.session, "setup"):
        env = jobs.lane_env(app.cfg, app.store, mine.lane)
        result = jobs.set_up(app.cfg, folder, mine.lane, env, lambda: lanes.holds(app.store, mine))
    lanes.confirm(app.store, mine)
    if result is None:
        return 0, "There is no setup command in lanecrew.toml, so there is nothing to prepare."
    return result.code, jobs.report(result, "The setup command")


# ---- what now ----------------------------------------------------------------------------------------------------------


def next_step(app: App) -> str:
    """Where this session stands and the one thing to do next. It works offline, so it can be asked at any time."""
    store, session = app.store, app.session
    if mine := lanes.held(store, session):
        return _next_for_lane(app, mine)
    waiting = store.one("SELECT * FROM workers WHERE session = ?", session)
    if waiting and waiting["run"]:
        return offer(app, waiting["run"])
    if waiting:
        what = waiting["lane"] or "a lane"
        return f"This session waits for {what}. Nothing to do until `lane work` ends. If it no longer runs: {how_to_wait(app)}."
    if session and store.get("orchestrator") == session:
        return "You are the orchestrator. Run `lane inbox`, handle what it shows, then start `lane inbox --wait` in the background."
    run = lanes.last_run(store, session)
    if not scheduler.started(store):
        text = "No batch is running. If you worked on the last one, you are finished: stop here."
        return f"{text} To wait for the next: {how_to_wait(app)}, with --model <your model>."
    if not run:
        return f"This session has no lane. To take one, read `lane guide worker`, then: {how_to_wait(app)}, with --model <your model>."
    if run["outcome"] in ("abandoned", "replaced"):
        return f"This session lost {run['lane']} ({run['note']}); another one continues it. Do not work on it any more."
    if own_lane(app):
        until = f"it ends when {run['lane']} needs you or has landed"
        return f"{run['lane']} is {run['outcome']} ({run['note']}). {how_to_wait(app)}: {until}."
    return f"This session's work on {run['lane']} has ended. {how_to_wait(app)} to take another lane."


def _next_for_lane(app: App, mine: Held) -> str:
    lane, repo = mine.lane, app.repo
    folder = repo.worktree(lane)
    if not (folder / ".git").exists():
        return f"You hold {lane}, but it has no worktree yet. Run `lane claim` again."
    where = f"You hold {lane}. Worktree: {folder.as_posix()}, brief: {plans.brief_path(app.cfg, lane).as_posix()}.\n"
    if numbers := ports.text(app.cfg, app.store, lane):
        where += f"Port numbers: {numbers}.\n"
    where += "Next: "
    head, dirty = repo.rev("HEAD", cwd=folder), repo.dirty(folder)
    started, row = not repo.is_ancestor(head, repo.main_ref), lanes.get(app.store, lane)
    if row["landed"]:
        return where + (
            f"pull request #{row['pr']} is on {app.cfg.project.main} already. If nothing is left to do, `lane queue` finishes the "
            "lane. Otherwise commit the rest, test it with `lane gate`, and open another pull request with `lane pr`."
        )
    tester = _has_tester(app, lane)
    tests = qa.last(app.store, qa.TESTS, lane) if tester else {}
    if tester and (busy := qa.waits(app.store, lane, head)):
        return where + busy
    if tester and not tests:
        return where + "read the brief. Then have the lane's tester write tests, before you write code: `lane qa design`."
    if dirty:
        return where + f"{count(len(dirty), 'file')} not committed yet. Go on with the brief, and commit what is finished."
    if not started:
        return where + "nothing is committed yet. Work through the brief."
    if tests and tests["head"] == head and qa.last(app.store, qa.ASKED, lane)["mode"] == "design":
        if tests["command"]:
            return where + f"write the code. The tester's tests have to pass then: {tests['command']}"
        return where + f"write the code. How it is tested then: {tests['report']}"
    if _nothing_new(app, lane, head):
        return where + (
            f"merge the main branch into yours (git merge {repo.main_name}), and repair what brought the lane back: {row['reason']}\n"
            "Write the test that fails first, then commit the repair. If your change has nothing to do with it, `lane queue` puts the "
            "same commit in again."
        )
    receipt = jobs.latest_receipt(app.store, "gate", head)
    if app.cfg.gate.command and not receipt:
        return where + "your last commit is not tested. When the brief is done, run `lane gate` in the background."
    if receipt and not receipt["ok"]:
        return where + f"the gate failed on your last commit. Read {json.loads(receipt['data'])['log']}, fix it, and commit."
    if missing := tester and qa.problem(app.cfg, app.store, repo, lane, head):
        return where + f"the gate passed, but {missing}"
    if not row["pr"]:
        return where + "the gate passed. Open the pull request with `lane pr`."
    return where + "the gate passed. Run `lane pr` if you committed since the last time, then `lane queue`."


def _nothing_new(app: App, lane: str, head: str) -> bool:
    """Whether this commit was in the queue before, so nobody has done anything yet about what brought the lane back."""
    return any(receipt["head"] == head for receipt, _ in jobs.lane_receipts(app.store, "queued", lane))


def _has_tester(app: App, lane: str) -> bool:
    try:
        return qa.wanted(app.cfg, lane)
    except LaneError:  # somebody is just editing the plan; `lane queue` looks again
        return False


# ---- stopping ----------------------------------------------------------------------------------------------------------


def hand_over(app: App, mine: Held, why: str) -> str:
    """Leave the lane to a fresh session, with notes that were written during this one."""
    notes = app.notes_path(mine.lane)
    if not notes.is_file() or notes.stat().st_mtime < mine.claimed:
        raise LaneError(
            f"Write your notes first, for a session that knows nothing: {notes.as_posix()}\n"
            "What is done, what is next, what you tried that did not work, and what surprised you.",
            REFUSED,
        )
    lanes.end(app.store, mine, lanes.HANDOVER, why)
    app.advance()
    return f"{mine.lane} goes to a fresh session. This one is finished: commit nothing more, and stop here."


def pause(app: App, mine: Held, why: str) -> str:
    """Stop a lane. With an open question it goes on by itself at the answer, otherwise when the orchestrator says so."""
    store = app.store
    with store.tx():
        asked = [row["id"] for row in inbox.open_questions(store) if row["lane"] == mine.lane]
        if asked:
            store.note(f"stops: {why}", mine.lane)
            lanes.end(store, mine, lanes.PAUSED, inbox.paused_for(asked[-1]))
        else:
            lanes.end(store, mine, lanes.PAUSED, why)
            text = f'{mine.lane} is paused: {why}. To go on: lane resume {mine.lane} "<how>"'
            inbox.raise_event(store, f"paused-{mine.run}", text)
    app.advance()
    until = f"question {asked[-1]} is answered" if asked else f"{mine.lane} goes on"
    return f"{mine.lane} is paused, and its place is free for another lane. {how_to_wait(app)}: it ends when {until}."


def ask(app: App, lane: str, text: str, options: list[str], recommend: str, blocks: str, pause: bool) -> str:
    """Send a question to the person in charge, through the orchestrator."""
    if pause:
        mine = lanes.require(app.store, app.session, lane)
        with app.store.tx():
            number = inbox.ask(app.store, mine.lane, text, options, recommend, blocks)
            lanes.end(app.store, mine, lanes.PAUSED, inbox.paused_for(number))
        app.advance()
        return f"Question {number} is sent, and {mine.lane} is paused. {how_to_wait(app)}: it ends when the answer is there."
    number = inbox.ask(app.store, lane, text, options, recommend, blocks)
    if not lane:
        return f'Question {number} is recorded. Put it to the person in charge, then: lane answer {number} "<what they said>"'
    return (
        f"Question {number} is sent. Go on with what does not depend on it. The answer comes with one of your next `lane` "
        "commands: `lane next` shows it when it is there."
    )


def silence(app: App, session: str) -> float:
    """Seconds since a session's last sign of life: it claimed its lane, used a tool, or ran a `lane` command."""
    run = lanes.last_run(app.store, session)
    signs = [run["claimed"] or 0 if run else 0]
    try:
        signs.append(jobs.beat_file(app.cfg, session).stat().st_mtime)
    except OSError:
        pass  # neither the hooks nor a second `lane` command have run in it yet
    return max(0.0, app.store.now() - max(signs))


def last_sign(app: App, session: str) -> str:
    return f"last sign of life {span(silence(app, session))} ago"
