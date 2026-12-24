"""Long commands: one at a time on this machine, output in a log file, and a two-line answer for the session.

A session that waits for a build pays nothing while it waits, and reads the log only when something failed. The line for a
lock is a table of tickets; a ticket whose process stopped beating is removed, so a crash never blocks the others for long.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import lanes, ports
from .config import Config
from .errors import FAILED, LaneError
from .lanes import Held
from .repo import NO_WINDOW, Repo
from .store import Store

BEAT_SECONDS = 10
DEAD_SECONDS = 60
POLL_SECONDS = 2
DEAD_LOOKS = 15  # after a computer has slept, every beat is old at first: look this often before a ticket counts as dead
TIMED_OUT = 124
NOT_STARTED = 127
STOPPED = 130  # its result is no longer wanted
QUEUE_FOLDER = "queue folder"  # the lock of the worktree in which the queue tests
TAIL_LINES = 30
TAIL_CHARS = 4000


@dataclass(frozen=True)
class Result:
    code: int
    seconds: float
    log: Path
    tail: str = ""


def beat_file(cfg: Config, session: str) -> Path:
    """Its modification time is the session's last sign of life; the hook touches it after every tool call."""
    return cfg.path("beats", re.sub(r"[^A-Za-z0-9._-]", "_", session))


def beat(cfg: Config, session: str, from_hook: bool = False) -> None:
    if session:
        path = beat_file(cfg, session)
        path.parent.mkdir(parents=True, exist_ok=True)
        if from_hook and not has_hooks(cfg, session):
            path.write_text("hooks", encoding="utf-8")
        else:
            path.touch()


def has_hooks(cfg: Config, session: str) -> bool:
    """Whether the Claude Code hooks run in this session, so that messages reach it that way."""
    path = beat_file(cfg, session)
    return path.exists() and path.stat().st_size > 0


# ---- the line for a lock ---------------------------------------------------------------------------------------------


@contextmanager
def ticket(cfg: Config, store: Store, lane: str, session: str, what: str, lock: str = "", limit: int = 1, say=print):
    """Hold one of a lock's `limit` places while the block runs. Without a lock it only shows that the job is running."""
    now = store.now()
    sql = "INSERT INTO tickets (lock, lane, session, what, queued, beat) VALUES (?, ?, ?, ?, ?, ?)"
    mine = store.run(sql, lock, lane, session, what, now, now).lastrowid
    stop = threading.Event()
    beater = threading.Thread(target=_keep_beating, args=(cfg, store, mine, session, stop), daemon=True)
    beater.start()
    try:
        told, looks = False, Counter()
        while not _granted(store, mine, lock, limit, looks):
            if not told:
                ahead = store.one("SELECT * FROM tickets WHERE lock = ? AND id < ? ORDER BY id DESC", lock, mine)
                if ahead:
                    who = ahead["lane"] or "another session"
                    say(f"Waiting in line behind {who}, which is busy with: {ahead['what']}. This goes on by itself.")
                told = True
            time.sleep(POLL_SECONDS)
        yield
    finally:
        stop.set()
        beater.join()
        store.run("DELETE FROM tickets WHERE id = ?", mine)


def _granted(store: Store, mine: int, lock: str, limit: int, looks: Counter) -> bool:
    """Whether it is this ticket's turn. `looks` counts how often a silent ticket ahead of it was seen without a new beat."""
    with store.tx():
        silent = store.all("SELECT * FROM tickets WHERE lock = ? AND id < ? AND beat < ?", lock, mine, store.now() - DEAD_SECONDS)
        for row in silent:
            looks[row["id"], row["beat"]] += 1
            if looks[row["id"], row["beat"]] >= DEAD_LOOKS:
                store.run("DELETE FROM tickets WHERE id = ?", row["id"])
        ahead = store.one("SELECT count(*) AS n FROM tickets WHERE lock = ? AND id < ?", lock, mine)["n"]
        if lock and ahead >= limit:
            return False
        store.run("UPDATE tickets SET granted = ? WHERE id = ?", store.now(), mine)
        return True


def _keep_beating(cfg: Config, store: Store, mine: int, session: str, stop: threading.Event) -> None:
    own = Store(store.path, store.now)  # a SQLite connection belongs to one thread
    try:
        while not stop.wait(BEAT_SECONDS):
            own.run("UPDATE tickets SET beat = ? WHERE id = ?", own.now(), mine)
            beat(cfg, session)
    finally:
        own.close()


def live(store: Store) -> list:
    """The jobs that run or wait in line now."""
    sql = "SELECT * FROM tickets WHERE beat >= ? AND lock != ? ORDER BY id"
    return store.all(sql, store.now() - DEAD_SECONDS, QUEUE_FOLDER)  # a check that holds the folder has another ticket too


def running(store: Store, session: str) -> bool:
    """Whether a job of this session is alive."""
    return any(row["session"] == session for row in live(store))


# ---- running a command -----------------------------------------------------------------------------------------------


def lane_env(cfg: Config, store: Store, lane: str) -> dict[str, str]:
    """The environment variables that every command of a lane gets."""
    return {"LANECREW_LANE": lane, **ports.of(cfg, store, lane)}


def run(
    cfg: Config,
    command: str | list[str],
    cwd: Path,
    name: str,
    minutes: float = 0,
    env: dict | None = None,
    wanted=lambda: True,
    begins=lambda log: None,
) -> Result:
    """Run a command with its output in a log file. A string goes through the shell, a list does not.

    It is stopped at its time limit, and when `wanted` says that nobody needs the result any more. One that cannot even be
    started has failed like any other, so that the queue can find out why. `begins` hears first where the log is.
    """
    from .leash import leash  # slow to load, and this module is loaded after every tool call

    log = _new_log(cfg, name)
    begins(log)
    if isinstance(command, list):
        command = [_program(command[0], cwd), *command[1:]]
    group = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    begun = time.monotonic()
    with open(log, "wb") as out:
        try:
            process = subprocess.Popen(
                command,
                shell=isinstance(command, str),
                cwd=cwd,
                env={**os.environ, **(env or {})},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                **group,
            )
        except OSError as error:  # for example because this commit has removed the script
            text = f"Could not start {command!r}: {error}"
            out.write(text.encode())
            return Result(NOT_STARTED, 0, log, text)
        with leash(process) as end_all:
            try:
                code = _wait(process, begun + minutes * 60 if minutes else float("inf"), wanted, end_all)
            except BaseException:  # Ctrl+C, or this process is being ended: leave nothing running
                stop_tree(process, end_all)
                raise
    return Result(code, time.monotonic() - begun, log, tail(log))


def _program(name: str, folder: Path) -> str:
    """The file to start, also for npm.cmd and the like on Windows.

    A program that belongs to the project is the one in this folder. Windows would take the one in the folder where `lane` runs.
    """
    import shutil

    found = name if os.path.dirname(name) else shutil.which(name)
    if not found:
        return name
    there = str(folder / found)  # an absolute one stays what it is
    return shutil.which(there) or there


def _wait(process: subprocess.Popen, deadline: float, wanted, end_all) -> int:
    while True:
        try:
            return process.wait(max(0, min(POLL_SECONDS, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            late = time.monotonic() >= deadline
            if late or not wanted():
                stop_tree(process, end_all)
                return TIMED_OUT if late else STOPPED


def _new_log(cfg: Config, name: str) -> Path:
    """An empty log file that no other command writes to, also when two of them start in the same second."""
    stem = f"{re.sub(r'[^A-Za-z0-9._-]+', '-', name)}-{time.strftime('%Y%m%d-%H%M%S')}"
    cfg.path("logs").mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        log = cfg.path("logs", f"{stem}{f'-{number}' if number > 1 else ''}.log")
        try:
            log.open("xb").close()
            return log
        except FileExistsError:
            continue


def stop_tree(process: subprocess.Popen, end_all=lambda: None) -> None:
    """End a command and everything it started. `end_all` is for what this cannot find: see `leash`."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, creationflags=NO_WINDOW)
        end_all()
    else:
        for how in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, how)
                process.wait(5)
            except (ProcessLookupError, PermissionError):
                break
            except subprocess.TimeoutExpired:
                continue
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:  # nothing more can be done about it, and whoever waits has to go on
        process.kill()


def tail(log: Path) -> str:
    """The end of a log, however large it is."""
    with open(log, "rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - 4 * TAIL_CHARS))
        lines = file.read().decode("utf-8", errors="replace").splitlines()
    return "\n".join(lines[-TAIL_LINES:])[-TAIL_CHARS:]


def report(result: Result, what: str) -> str:
    """The answer a session reads: one line when it worked, the end of the log when it did not."""
    took = f"{result.seconds:.0f} s"
    if result.code == 0:
        last = result.tail.rstrip().rpartition("\n")[2].strip()  # often says how many tests ran
        ended = f', and ended with "{last[:120]}"' if last else ""
        return f"{what}: passed in {took}{ended}. Log: {result.log.as_posix()}"
    verdict = "stopped at its time limit" if result.code == TIMED_OUT else f"failed with exit code {result.code}"
    return f"{what}: {verdict} after {took}. Log: {result.log.as_posix()}\n--- last lines ---\n{result.tail}"


def set_up(cfg: Config, folder: Path, name: str, env: dict, wanted=lambda: True) -> Result | None:
    """Run the project's setup command (installing dependencies, for example) in a worktree, if there is one."""
    if not cfg.project.setup:
        return None
    return run(cfg, cfg.project.setup, folder, f"{name}-setup", cfg.gate.timeout_minutes, env, wanted)


def serve(cfg: Config, store: Store, mine: Held, command: list[str], folder: Path, say=print) -> Result:
    """Run the app of a lane for as long as the lane stays in these hands. STOPPED when it did not.

    An app does not end by itself. So it has no ticket: a session that has died would look alive for as long as its app runs.
    """
    numbers = ports.text(cfg, store, mine.lane)

    def begins(log: Path) -> None:
        say(f"The app runs in {folder.as_posix()}, and ends by itself when this session lets go of {mine.lane}.")
        say(f"What it prints: {log.as_posix()}" + (f"\nPort numbers: {numbers}" if numbers else ""))

    env = lane_env(cfg, store, mine.lane)
    return run(cfg, command, folder, f"{mine.lane}-app", env=env, wanted=lambda: lanes.holds(store, mine), begins=begins)


# ---- the gate --------------------------------------------------------------------------------------------------------


def require_gate_command(cfg: Config) -> None:
    if not cfg.gate.command:
        raise LaneError("No gate command is set. Put the command that tests your project in lanecrew.toml, [gate] command.")


def gate(cfg: Config, store: Store, repo: Repo, mine: Held, session: str, say=print) -> Result:
    """Run the gate command on the lane's last commit and keep a receipt for exactly that commit.

    The lane may be given to somebody else meanwhile. Then this one stops: the files are theirs now, and so are the results.
    """
    require_gate_command(cfg)
    lane, folder = mine.lane, repo.worktree(mine.lane)
    if not (folder / ".git").exists():
        raise LaneError(f"{lane} has no worktree yet: run `lane claim` again, it makes one.")
    if dirty := repo.dirty(folder):
        listed = "\n".join(dirty[:15])
        raise LaneError(f"Commit first: the gate tests the last commit, and these files are not in it:\n{listed}")
    head = repo.rev("HEAD", cwd=folder)
    with ticket(cfg, store, lane, session, f"gate {head[:10]}", "gate", cfg.gate.parallel, say):
        lanes.confirm(store, mine)
        env, limit = lane_env(cfg, store, lane), cfg.gate.timeout_minutes
        result = run(cfg, cfg.gate.command, folder, f"{lane}-gate", limit, env, lambda: lanes.holds(store, mine))
    lanes.confirm(store, mine)
    changed = _changed(repo, folder)
    if repo.rev("HEAD", cwd=folder) != head or changed:
        listed = "\n".join(changed[:15]) or "the commit itself moved"
        raise LaneError(f"No receipt: tracked files changed while the gate ran, so it did not test the commit:\n{listed}", FAILED)
    keep_receipt(store, "gate", head, repo.tree(head), result.code == 0, {"log": result.log.as_posix(), "lane": lane})
    return result


def _changed(repo: Repo, folder: Path) -> list[str]:
    """The files in a worktree that Git tracks and that are not as in its commit."""
    return [line[3:] for line in repo.dirty(folder) if not line.startswith("??")]


def keep_receipt(store: Store, kind: str, head: str, tree: str, ok: bool, data: dict) -> None:
    sql = "INSERT INTO receipts (kind, head, tree, ok, data, created) VALUES (?, ?, ?, ?, ?, ?)"
    store.run(sql, kind, head, tree, int(ok), json.dumps(data), store.now())


def latest_receipt(store: Store, kind: str, head: str):
    return store.one("SELECT * FROM receipts WHERE kind = ? AND head = ? ORDER BY id DESC LIMIT 1", kind, head)


def lane_receipts(store: Store, kind: str, lane: str):
    """(receipt, its data) for each receipt of one kind that a lane has, the newest first."""
    for row in store.all("SELECT * FROM receipts WHERE kind = ? ORDER BY id DESC", kind):
        data = json.loads(row["data"])
        if data["lane"] == lane:
            yield row, data


# ---- the queue's own check, without GitHub ---------------------------------------------------------------------------


def _queue_check_name(commit: str) -> str:
    return f"queue check {commit[:10]}"


def queue_check_running(store: Store, commit: str) -> bool:
    started = store.get("queue_check", {})
    if started.get("commit") == commit and store.now() - started["at"] < DEAD_SECONDS:
        return True  # just started: it may not have its ticket yet
    return any(row["what"] == _queue_check_name(commit) for row in live(store))


def start_queue_check(cfg: Config, store: Store, commit: str) -> None:
    """Run `queue_check` in a process of its own, so that the conductor never waits for a build."""
    store.set("queue_check", {"commit": commit, "at": store.now()})
    log = cfg.path("logs", "queue-check-process.log")
    log.parent.mkdir(parents=True, exist_ok=True)
    group = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    with open(log, "ab") as out:
        subprocess.Popen(
            # -P: the project's own files must never be imported in place of Python's or lanecrew's modules
            [sys.executable, "-P", "-m", "lanecrew", "hook", "queue-check", commit],
            cwd=cfg.root,
            env={**os.environ, "LANECREW_ROOT": str(cfg.root)},
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            **group,
        )


def queue_check(cfg: Config, store: Store, repo: Repo, commit: str) -> Result | None:
    """Test a queue commit in the queue's own worktree: the setup command, then the gate command. None when it was not needed.

    As in a lane, a command that changes files which Git tracks has failed: what runs after it does not test the commit.
    """
    require_gate_command(cfg)
    folder, name = cfg.worktrees / ".queue", _queue_check_name(commit)

    def wanted() -> bool:
        return store.get("queue_check", {}).get("commit") == commit

    def say(text: str) -> None:
        pass

    # The first lock is for the folder: the check of a batch that was dropped may need a moment to stop.
    with (
        ticket(cfg, store, "the queue", "", name, QUEUE_FOLDER, 1, say),
        ticket(cfg, store, "the queue", "", name, "gate", cfg.gate.parallel, say),
    ):
        if not wanted():
            return None
        if (folder / ".git").exists():
            repo.git("checkout", "--quiet", "--force", "--detach", commit, cwd=folder)
            repo.git("clean", "--quiet", "-fd", cwd=folder)  # leftovers of the last run; ignored build output stays
        else:
            repo.git("worktree", "prune")
            folder.parent.mkdir(parents=True, exist_ok=True)
            repo.git("worktree", "add", "--quiet", "--detach", str(folder), commit)
        env = ports.of(cfg, store, ports.QUEUE)
        what, result = "the setup command", set_up(cfg, folder, "queue", env, wanted)  # every time: the dependencies may be new
        if result is None or (result.code == 0 and not _changed(repo, folder)):
            what = "the gate command"
            result = run(cfg, cfg.gate.command, folder, "queue-check", cfg.gate.timeout_minutes, env, wanted)
        if result.code == STOPPED or repo.rev("HEAD", cwd=folder) != commit:
            return None  # it says nothing about this commit
        changed = _changed(repo, folder) if result.code == 0 else []
        if changed:
            what += f", because it changed files that Git tracks: {', '.join(changed[:5])}"
        passed = result.code == 0 and not changed
        keep_receipt(store, "queue", commit, repo.tree(commit), passed, {"log": result.log.as_posix(), "what": what})
    return result
