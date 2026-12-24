"""The `lane` command: reads the words, calls the module that does the work, prints the answer.

Exit codes: 0 done, 1 something failed, 2 refused, 3 this session does not hold that lane, 75 nothing yet (a wait that
reached its limit).
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from contextlib import closing
from importlib import resources
from pathlib import Path

from . import __version__, inbox, jobs, lanes, orchestrator, project, pulls, qa, worker
from . import plan as plans
from .app import App
from .conductor import Conductor
from .errors import FAILED, NOT_YOURS, LaneError
from .mergequeue import MergeQueue
from .words import count, history_line, read

GUIDES = ("worker", "orchestrator", "tester", "questions", "setup")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not args.needs_app:
            return args.run(args) or 0
        with closing(App()) as app:
            if lanes.held(app.store, app.session):
                jobs.beat(app.cfg, app.session)
            code = args.run(app, args) or 0
            _pass_on_messages(app)
            return code
    except LaneError as error:
        print(f"lane: {error}", file=sys.stderr)
        return error.code
    except KeyboardInterrupt:
        return 130


def _pass_on_messages(app: App) -> None:
    """Messages normally arrive through the hook. Without the plugin, they arrive with the next `lane` command."""
    mine = lanes.held(app.store, app.session)
    if mine and not jobs.has_hooks(app.cfg, app.session):
        for message in inbox.take_messages(app.store, mine.lane):
            print(f"\nMessage for {mine.lane}: {message}")


def _only_orchestrator(app: App) -> None:
    """Some decisions belong to the orchestrator or to a person, never to a session that works on a lane."""
    if app.session and app.session != app.store.get("orchestrator"):
        if not app.store.get("batch"):
            raise LaneError("That is for the orchestrator to decide. No batch is running, so `lane orchestrate` makes this session one.")
        raise LaneError("That is for the orchestrator to decide. Ask it with `lane ask`.", NOT_YOURS)


def _held(app: App, args) -> lanes.Held:
    return lanes.require(app.store, app.session, args.lane)


# ---- setting up --------------------------------------------------------------------------------------------------------


def cmd_init(args) -> None:
    print(project.init())


def cmd_doctor(args) -> int:
    code, text = project.doctor()
    print(text)
    return code


def cmd_assess(args) -> int:
    from . import assess

    return assess.run(setup=args.setup, gate=args.gate)


def cmd_demo(args) -> int:
    from . import demo

    return demo.run(keep=args.keep)


def cmd_guide(args) -> None:
    print(guide(args.name))


def guide(name: str) -> str:
    return resources.files(__package__).joinpath("guides", f"{name}.md").read_text(encoding="utf-8").strip()


def cmd_prompt(args) -> None:
    print(orchestrator.PROMPTS["orchestrator"] if args.role == "orchestrator" else orchestrator.worker_prompt(args.lane))


# ---- the orchestrator --------------------------------------------------------------------------------------------------


def cmd_check(app: App, args) -> int:
    code, text = orchestrator.check(app)
    print(text)
    return code


def cmd_start(app: App, args) -> None:
    print(orchestrator.start(app))


def cmd_orchestrate(app: App, args) -> None:
    print(orchestrator.take_role(app))


def cmd_status(app: App, args) -> None:
    print(json.dumps(orchestrator.status(app), indent=2) if args.json else orchestrator.status_text(app))


def cmd_show(app: App, args) -> None:
    print(orchestrator.show(app, args.lane))


def cmd_inbox(app: App, args) -> int:
    if not args.wait:
        print(orchestrator.show_inbox(app))
        return 0
    code, text = orchestrator.wait_inbox(app, args.minutes)
    print(text)
    return code


def cmd_ack(app: App, args) -> None:
    _only_orchestrator(app)
    handled = inbox.acknowledge(app.store, args.id)
    before = len(set(args.id)) - handled if args.id else 0
    print(f"{count(handled, 'event')} handled." + (f" {count(before, 'event')} had been handled already." if before else ""))


def cmd_tell(app: App, args) -> None:
    inbox.tell(app.store, args.lane, args.text)
    print(f"{args.lane} sees it at its next command.")


def cmd_answer(app: App, args) -> None:
    _only_orchestrator(app)
    print(inbox.answer(app.store, args.id, args.text))
    app.advance()


def cmd_pass(app: App, args) -> None:
    _only_orchestrator(app)
    if not any(lane.checkpoint == args.name for lane in app.plan().lanes):
        raise LaneError(f"No lane in the plan has the checkpoint {args.name}.")
    app.store.run("INSERT OR REPLACE INTO checkpoints (name, note, passed) VALUES (?, ?, ?)", args.name, args.note, app.store.now())
    closed = inbox.close(app.store, f"checkpoint-{args.name}")
    app.store.note(f"checkpoint {args.name} passed: {args.note}")
    released = [lane for lane, _ in app.advance().release]
    print(f"Checkpoint {args.name} is passed." + (f" Released: {', '.join(released)}." if released else "") + closed)


def cmd_approve(app: App, args) -> None:
    _only_orchestrator(app)
    app.repo.fetch()
    print(pulls.approve(app.cfg, app.store, app.repo, args.lane, args.why))
    app.advance()


def cmd_hold(app: App, args) -> None:
    _only_orchestrator(app)
    if args.what == "all":
        app.store.set("hold", args.why)
        app.store.note(f"the whole batch is held: {args.why}")
        print("No lane starts until `lane unhold all`. Lanes that are being worked on go on.")
    else:
        lanes.get(app.store, args.what)
        app.store.run("UPDATE lanes SET hold = ? WHERE id = ?", args.why, args.what)
        app.store.note(f"held: {args.why}", args.what)
        print(f"{args.what} does not start until `lane unhold {args.what}`.")


def cmd_unhold(app: App, args) -> None:
    _only_orchestrator(app)
    if args.what == "all":
        app.store.set("hold", None)
    else:
        lanes.get(app.store, args.what)
        app.store.run("UPDATE lanes SET hold = '' WHERE id = ?", args.what)
    app.store.note("no longer held", "" if args.what == "all" else args.what)
    app.advance()
    print("Released from hold.")


def cmd_cap(app: App, args) -> None:
    _only_orchestrator(app)
    if args.lanes < 1:
        raise LaneError("The cap is at least 1. To stop new work, use `lane hold all`.")
    app.store.set("cap", args.lanes)
    app.store.note(f"up to {args.lanes} lanes at a time")
    app.advance()
    print(f"Up to {args.lanes} lanes work at a time now.")


def cmd_resume(app: App, args) -> None:
    _only_orchestrator(app)
    row = lanes.get(app.store, args.lane)
    if row["state"] == lanes.QUEUED:
        MergeQueue(app.cfg, app.store, app.repo, app.forge).leave(row["pr"])
    lanes.resume(app.store, args.lane, args.why)
    app.advance()
    print(f"{args.lane} goes on as soon as a session is free.")


def cmd_abandon(app: App, args) -> None:
    _only_orchestrator(app)
    lanes.abandon(app.store, args.lane, args.why)
    app.advance()
    print(f"{args.lane} goes to another session. If the old one wakes up, its commands are refused.")


def cmd_log(app: App, args) -> None:
    where, values = ("WHERE lane = ?", [args.lane]) if args.lane else ("", [])
    rows = app.store.all(f"SELECT * FROM history {where} ORDER BY id DESC LIMIT ?", *values, args.number)
    if rows:
        print("\n".join(history_line(row, full=bool(args.lane)) for row in reversed(rows)))
    elif path := orchestrator.last_log(app):
        print(f"Nothing has happened since the last batch was closed. Its log: {path}")
    else:
        print("Nothing has happened yet.")


def cmd_cleanup(app: App, args) -> None:
    app.repo.fetch()
    print("\n".join(orchestrator.cleanup(app, args.lane)) or "There are no worktrees to remove.")


def cmd_close(app: App, args) -> None:
    _only_orchestrator(app)
    app.repo.fetch()
    print(orchestrator.close(app, args.measured, args.force))


# ---- a worker ----------------------------------------------------------------------------------------------------------


def cmd_work(app: App, args) -> int:
    code, text = worker.wait(app, args.lane, args.model, args.effort, args.minutes)
    print(text)
    return code


def cmd_claim(app: App, args) -> None:
    print(worker.claim(app))


def cmd_next(app: App, args) -> None:
    print(worker.next_step(app))


def cmd_setup(app: App, args) -> int:
    code, text = worker.set_up(app, _held(app, args))
    print(text)
    return FAILED if code else 0


def _command(args, name: str) -> list[str]:
    words = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not words:
        raise LaneError(f"Say what to run: lane {name} -- <command>")
    return words


def _folder(app: App, lane: str) -> Path:
    """Where a command of a lane runs: in its worktree, or in the part of it where the session is. Never in your own checkout."""
    here, worktree = Path.cwd().resolve(), app.repo.worktree(lane).resolve()
    return here if here.is_relative_to(worktree) else worktree


def cmd_run(app: App, args) -> int:
    words = _command(args, "run")
    mine, what = lanes.held(app.store, app.session), shlex.join(words)
    lock, places = ("", 1) if args.no_lock else ("gate", app.cfg.gate.parallel)
    if mine:
        lane, folder, env = mine.lane, _folder(app, mine.lane), jobs.lane_env(app.cfg, app.store, mine.lane)
    else:
        lane, folder, env = "", Path.cwd(), {}
    with jobs.ticket(app.cfg, app.store, lane, app.session, what, lock, places):
        wanted = (lambda: lanes.holds(app.store, mine)) if mine else (lambda: True)
        result = jobs.run(app.cfg, words, folder, f"{lane or 'run'}-{words[0]}", args.timeout, env, wanted)
    if mine:
        lanes.confirm(app.store, mine)
    print(jobs.report(result, what))
    return result.code


def cmd_serve(app: App, args) -> int:
    words, mine = _command(args, "serve"), _held(app, args)
    result = jobs.serve(app.cfg, app.store, mine, words, _folder(app, mine.lane))
    if result.code == jobs.STOPPED:
        print(f"This session has let go of {mine.lane}, so its app was stopped: {shlex.join(words)}")
        return 0
    print(jobs.report(result, shlex.join(words)))
    return result.code


def cmd_gate(app: App, args) -> int:
    mine = _held(app, args)
    result = jobs.gate(app.cfg, app.store, app.repo, mine, app.session)
    command = app.cfg.gate.command
    print(jobs.report(result, f"The gate ({command if isinstance(command, str) else shlex.join(command)})"))
    return FAILED if result.code else 0


def cmd_reviewed(app: App, args) -> None:
    mine = _held(app, args)
    head = pulls.record_review(app.store, app.repo, mine, args.commit, args.by, args.findings, args.fixed, args.notes)
    print(f"The review of {head[:10]} is recorded.")


def cmd_qa(app: App, args) -> None:
    mine = _held(app, args)
    print(qa.done(app, mine, args.because) if args.step == "done" else qa.ask(app, mine, args.step, args.why, args.names))


def cmd_pr(app: App, args) -> None:
    body = None
    if args.body_file == "-":
        body = sys.stdin.read()
    elif args.body_file:
        body = read(Path(args.body_file))
    change = pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, _held(app, args), args.title, body)
    where = change.url or "It is kept in lanecrew's own list, because this project lands without GitHub."
    print(f"Pull request #{change.number} is open and has your last commit. {where}")


def cmd_queue(app: App, args) -> None:
    mine = _held(app, args)
    change = pulls.queue(app.cfg, app.store, app.repo, app.forge, mine)
    _report_other_files(app, mine.lane, change.head)
    app.advance()
    if change.state == "merged":
        again = worker.how_to_wait(app)
        print(f"Pull request #{change.number} was merged already, so {mine.lane} is finished. {again} to take another lane.")
        return
    print(
        f"{mine.lane} is in the queue as pull request #{change.number}. You no longer hold it: change nothing more on its branch.\n"
        f"{worker.how_to_wait(app)}: it ends when {mine.lane} has landed or comes back."
    )


def _report_other_files(app: App, lane: str, head: str) -> None:
    """Tell the orchestrator when a lane changed files that the plan gave to another lane that is still open."""
    plan = app.plan()
    outside = pulls.outside_its_files(app.repo, plan.lane(lane), head) if plan.lane(lane) else []
    states = {row["id"]: row["state"] for row in app.store.all("SELECT id, state FROM lanes")}
    for other in plan.lanes:
        theirs = [path for path in outside if any(plans.overlap(entry, path) for entry in other.owns)]
        if theirs and other.id != lane and states.get(other.id) != lanes.DONE:
            text = f"{lane} changed files that belong to {other.id}: {', '.join(theirs[:8])}. Tell {other.id} if that matters to it."
            inbox.raise_event(app.store, f"files-{lane}-{other.id}", text)


def cmd_ask(app: App, args) -> None:
    mine = lanes.held(app.store, app.session)
    lane = args.lane or (mine.lane if mine else "")
    if lane:
        lanes.get(app.store, lane)  # refuses a name that does not exist
    elif app.session and app.session != app.store.get("orchestrator"):
        raise LaneError("This session holds no lane. Say which one the question is about: --lane <lane>")
    print(worker.ask(app, lane, args.text, args.option, args.recommend, args.blocks, args.pause))


def cmd_pause(app: App, args) -> None:
    print(worker.pause(app, _held(app, args), args.why))


def cmd_handover(app: App, args) -> None:
    print(worker.hand_over(app, _held(app, args), args.why))


def cmd_takeover(app: App, args) -> None:
    if not app.session:
        raise LaneError("The session that takes over runs this itself.")
    row = lanes.get(app.store, args.lane)
    if row["state"] == lanes.WORKING and not args.force:
        holder = app.store.one("SELECT session FROM runs WHERE id = ?", row["run"])["session"]
        if worker.silence(app, holder) < 600 or jobs.running(app.store, holder):
            raise LaneError(
                f"Session {holder} still works on {args.lane}: {worker.last_sign(app, holder)}. If that was you, before a "
                "/clear or a restart gave you a new session id, add --force."
            )
    mine = lanes.takeover(app.store, args.lane, app.session, args.why)
    print(worker.briefing(app, mine, app.repo.add_worktree(mine.lane)))


# ---- landing -----------------------------------------------------------------------------------------------------------


def cmd_conductor(args) -> None:
    conductor = Conductor()
    if not args.once:
        print("The conductor is running. Leave this terminal open; Ctrl+C stops it, and a new one goes on where it was.")
    conductor.run(args.once, args.interval)


def cmd_mq(app: App, args) -> None:
    queue = MergeQueue(app.cfg, app.store, app.repo, app.forge)
    if args.action == "status":
        batch, paused = queue.current(), app.store.get("queue_paused")
        waiting = [f"#{change.number} {change.title}" for change in queue.listed()]
        print(f"Paused: {paused}" if paused else "The queue is open.")
        if batch and batch.probe:
            print(f"Testing {queue.main} by itself on {batch.probe_branch}, because {batch.numbers} failed.")
        else:
            print(f"Testing {batch.numbers} on {batch.branch}" if batch else "Nothing is being tested.")
        print("Queued:\n  " + "\n  ".join(waiting) if waiting else "Nothing is queued.")
        return
    _only_orchestrator(app)
    if args.action in ("pause", "resume"):
        if args.action == "pause":
            queue.pause(args.why or "by hand", by_hand=True)
            print("The queue is paused. What is being tested is not landed until `lane mq resume`.")
        else:
            queue.resume()
            print("The queue goes on.")
    elif not args.number:
        raise LaneError(f"Which pull request? lane mq {args.action} <number>")
    elif args.action == "add":
        print(f"#{args.number} is queued with {queue.add(args.number, args.commit)[:10]} as its last commit.")
    elif args.action == "first":
        queue.put_first(args.number)
        print(f"#{args.number} is tested next, by itself.")
    else:
        queue.bounce(args.number, args.why or "taken out by hand")
        app.advance()
        print(f"#{args.number} is out of the queue. If it has a lane, that goes back to work.")


# ---- the words ---------------------------------------------------------------------------------------------------------


class Commands:
    """argparse, with the commands listed by who uses them."""

    def __init__(self) -> None:
        self.parser = argparse.ArgumentParser(prog="lane", add_help=False)
        self.parser.add_argument("-h", "--help", action="store_true")
        self.parser.add_argument("--version", action="version", version=f"lanecrew {__version__}")
        self.subs = self.parser.add_subparsers(dest="name", metavar="<command>")
        self.text = ["usage: lane <command> [options]     lane <command> -h explains one command"]
        self.parser.set_defaults(run=self.show_help, needs_app=False)

    def show_help(self, args) -> None:
        print("\n".join(self.text))

    def group(self, title: str) -> None:
        self.text += ["", f"{title}:"]

    def add(self, name: str, run, help: str, *arguments, needs_app: bool = True) -> None:
        parser = self.subs.add_parser(name, help=help, description=help[0].upper() + help[1:] + ".")
        for flags, options in arguments:
            parser.add_argument(*flags, **options)
        parser.set_defaults(run=run, needs_app=needs_app)
        self.text.append(f"  {name:<12} {help}")


def arg(*flags: str, **options) -> tuple[tuple[str, ...], dict]:
    return flags, options


def build_parser() -> argparse.ArgumentParser:
    commands = Commands()
    add = commands.add
    lane = arg("--lane", default="", help="act for this lane; only a person in a plain terminal needs it")
    which = arg("lane", help="the lane")
    why = arg("why", help="the reason, in a sentence")
    minutes = arg("--for", dest="minutes", type=float, default=0, metavar="MINUTES", help="give up after this long, with exit code 75")

    commands.group("Setting up")
    add("init", cmd_init, "prepare this repository: lanecrew.toml, state folder, pre-push hook", needs_app=False)
    others = [
        arg("--setup", metavar="COMMAND", help="try this setup command instead of the one in lanecrew.toml"),
        arg("--gate", metavar="COMMAND", help="try this gate command instead of the one in lanecrew.toml"),
    ]
    add("assess", cmd_assess, "try whether several lanes could work here, in throwaway copies", *others, needs_app=False)
    add("doctor", cmd_doctor, "check everything a batch needs", needs_app=False)
    keep = arg("--keep", action="store_true", help="keep the demo's folder")
    add("demo", cmd_demo, "watch a small batch run in a throwaway repository, without Claude or GitHub", keep, needs_app=False)
    topic = arg("name", nargs="?", choices=GUIDES, default="worker")
    add(
        "guide",
        cmd_guide,
        "print how a worker, the orchestrator or a tester works, how to ask a question, or how to set up a project",
        topic,
        needs_app=False,
    )
    role = arg("role", nargs="?", choices=("worker", "orchestrator"), default="worker")
    add("prompt", cmd_prompt, "print what to paste into a new session", role, lane, needs_app=False)

    commands.group("Orchestrator, or you")
    add("check", cmd_check, "find mistakes in the plan and the briefs")
    add("start", cmd_start, "start the batch in plan.toml")
    add("orchestrate", cmd_orchestrate, "make this session the orchestrator of the running batch")
    add("status", cmd_status, "show every lane and what it waits for", arg("--json", action="store_true", help="as data"))
    add("show", cmd_show, "show one lane: its brief, what it changed, its pull request with the evidence", which)
    wait = arg("--wait", action="store_true", help="wait for something new; run it in the background")
    add("inbox", cmd_inbox, "show what needs the orchestrator", wait, minutes)
    add("ack", cmd_ack, "mark events as handled", arg("id", nargs="*", type=int, help="none: all that were shown"))
    add("tell", cmd_tell, "send a message to a lane", which, arg("text"))
    add("answer", cmd_answer, "answer a question of a lane", arg("id", type=int), arg("text"))
    add("pass", cmd_pass, "let the lanes behind a checkpoint start", arg("name"), arg("note", help="what you checked"))
    add("approve", cmd_approve, "allow a lane's changes to protected files", which, why)
    what = arg("what", help="a lane, or all")
    add("hold", cmd_hold, "keep a lane, or all of them, from starting", what, why)
    add("unhold", cmd_unhold, "end a hold", what)
    add("cap", cmd_cap, "change how many lanes work at a time", arg("lanes", type=int))
    add("resume", cmd_resume, "send a paused or queued lane back to work", which, why)
    add("abandon", cmd_abandon, "give a lane whose session is gone to another one", which, why)
    number = arg("-n", dest="number", type=int, default=40, help="how many lines")
    add("log", cmd_log, "show what happened, or everything about one lane in full", arg("lane", nargs="?", default=""), number)
    add("cleanup", cmd_cleanup, "remove the worktrees and branches of landed lanes", arg("lane", nargs="*"))
    measured = arg("--measured", default="", help="the result of the plan's measure")
    force = arg("--force", action="store_true", help="close although lanes are open")
    add("close", cmd_close, "end the batch: summary, archive, cleanup", measured, force)

    commands.group("Worker")
    model = arg("--model", default="", help="the model of this session, so that it gets a lane that asks for it")
    effort = arg("--effort", default="", help="the effort level of this session")
    mine = arg("--lane", default="", help="wait for this lane only")
    add("work", cmd_work, "wait for a lane, or for news of yours; run it in the background", mine, model, effort, minutes)
    add("claim", cmd_claim, "take the lane that was offered: worktree, brief, messages")
    add("next", cmd_next, "say where this session stands and what to do now")
    add("setup", cmd_setup, "run the project's setup command in the lane's worktree", lane)
    words = arg("command", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    no_lock = arg("--no-lock", action="store_true", help="for light commands: do not wait for other lanes' builds")
    limit = arg("--timeout", type=float, default=0, metavar="MINUTES", help="stop it after this long")
    add("run", cmd_run, "run a long command: one at a time, output to a log, short answer", no_lock, limit, words)
    add("serve", cmd_serve, "run the lane's app until this session lets go of the lane; run it in the background", lane, words)
    add("gate", cmd_gate, "test the last commit with the project's gate command", lane)
    by = arg("--by", required=True, help="who read it, for example fresh-reviewer")
    read_one = arg("--commit", required=True, help="the commit that they have read, which is the one before you repaired anything")
    counts = [arg(f"--{name}", required=True, type=int, metavar="N") for name in ("findings", "fixed")]
    add("reviewed", cmd_reviewed, "record a review of the lane's work", by, read_one, *counts, arg("--notes", default=""), lane)
    step = arg("step", choices=("design", "verify", "amend", "done"), help="done is the tester's own last step")
    wrong = arg("why", nargs="?", default="", help="amend: what is wrong with the test")
    names = arg("--names", default="", help="design: what new functions or commands will be called, so that tests can use them")
    because = arg("--because", default="", help="done: the reason why new tests fail, after you have seen how they do")
    add("qa", cmd_qa, "print what to give the lane's independent tester, or take its report", step, wrong, names, because, lane)
    title, body = arg("--title"), arg("--body-file", metavar="FILE", help="the description; - reads it from standard input")
    add("pr", cmd_pr, "push the branch and open or update its pull request", title, body, lane)
    add("queue", cmd_queue, "check that everything is ready and hand the pull request to the queue", lane)
    options = [
        arg("--option", action="append", default=[], help="a possible answer and what it means; repeat it"),
        arg("--recommend", default="", help="the option you would take, and why"),
        arg("--blocks", default="", help="what waits for the answer"),
        arg("--pause", action="store_true", help="nothing can go on without it: free the place until it is answered"),
    ]
    add("ask", cmd_ask, "ask the person in charge, through the orchestrator", arg("text"), *options, lane)
    add("pause", cmd_pause, "stop until the orchestrator resumes the lane", why, lane)
    add("handover", cmd_handover, "give the lane to a fresh session, with your notes", why, lane)
    anyway = arg("--force", action="store_true", help="although the other session seems to be alive")
    add("takeover", cmd_takeover, "continue a lane whose session is gone, in this session", which, why, anyway)

    commands.group("Landing")
    once = arg("--once", action="store_true", help="make a single pass, for a scheduler")
    seconds = arg("--interval", type=float, default=0, metavar="SECONDS")
    add("conductor", cmd_conductor, "keep the batch moving and land its work; run it in a terminal", once, seconds, needs_app=False)
    action = arg("action", nargs="?", choices=("status", "pause", "resume", "add", "first", "drop"), default="status")
    commit = arg("--commit", default="", help="add: only if this is its last commit, because that is the one you have read")
    optional = [arg("number", nargs="?", type=int, help="a pull request"), commit, arg("--why", default="")]
    add("mq", cmd_mq, "look at the merge queue, pause it, or change what is in it", action, *optional)
    return commands.parser
