"""The conductor: a small process that uses no tokens and keeps the batch moving.

Each pass looks after the sessions, moves the merge queue one step, releases lanes, starts sessions and tells people what
needs them. It is the only thing that writes to the main branch, and only you start it. It keeps nothing in memory that
matters: stop it at any time, and the next one goes on where it was.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import traceback
import uuid
from pathlib import Path

from . import inbox, jobs, lanes, orchestrator, scheduler, worker
from .app import App
from .errors import LaneError
from .mergequeue import MergeQueue
from .plan import Lane
from .repo import NO_WINDOW
from .words import history_line, span

RELAUNCH_SECONDS = 600  # how long a started session may take to show up before another one is started
LAUNCHES = 3
PATIENCE_SECONDS = 180  # how long a lane may lack a session before people are told
FAILING_SECONDS = 600  # how long a part may fail before people are told
SESSION_VARIABLES = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "LANECREW_SESSION")


class Replaced(Exception):
    """Another conductor has taken the place of this one, for example while the computer slept."""


class Conductor:
    def __init__(self, root: Path | None = None, say=print):
        self.root = root
        self.app = App(root, session="")
        self.say = say
        self.token = uuid.uuid4().hex
        self.awake_since = 0.0
        self.shown = self.store.one("SELECT max(id) AS id FROM history")["id"] or 0

    @property
    def store(self):
        return self.app.store

    def run(self, once: bool = False, interval: float = 0) -> None:
        """Keep going until interrupted. `once` makes a single pass, for a scheduler that starts it every minute."""
        self._take_place()
        try:
            while True:
                try:
                    self.one_pass()
                except Replaced:
                    self.say("Another conductor has taken over from this one, so this one ends.")
                    return
                except Exception:  # for example a full disk: say it and try again
                    self.say(traceback.format_exc())
                if once:
                    return
                time.sleep(interval or self.app.cfg.conductor.interval_seconds)
        finally:
            with self.store.tx():
                if not self._replaced():
                    self.store.set("conductor", {"token": "", "pid": 0, "beat": self.store.now() if once else 0})

    def one_pass(self) -> None:
        self._beat()
        for part in (self.settings, self.health, self.queue, self.lanes, self.notify):
            self._guarded(part)
        self._show_history()

    # ---- one conductor at a time

    def _take_place(self) -> None:
        with self.store.tx():
            now = self.store.get("conductor", {})
            if now.get("token") and self.app.conductor_runs():
                raise LaneError(f"A conductor is running already (process {now['pid']}). One is enough.")
            self.store.set("conductor", {"token": self.token, "pid": os.getpid(), "beat": now.get("beat", 0)})
        inbox.forget(self.store, "conductor-gone")

    def _replaced(self) -> bool:
        return self.store.get("conductor", {}).get("token", "") not in ("", self.token)

    def _beat(self) -> None:
        with self.store.tx():
            if self._replaced():
                raise Replaced
            limit = max(300, 3 * self.app.cfg.conductor.interval_seconds)
            if self.store.now() - self.store.get("conductor", {}).get("beat", 0) > limit:
                self.awake_since = self.store.now()  # after a pause or a sleeping computer, everyone looks silent at first
            self.store.set("conductor", {"token": self.token, "pid": os.getpid(), "beat": self.store.now()})

    def _guarded(self, part) -> None:
        """Run one part. A failure never stops the others, and one that lasts is told to the orchestrator."""
        name, now = part.__name__, self.store.now()
        failing = self.store.get("conductor_failing", {})
        try:
            part()
        except Replaced:
            raise
        except Exception as error:
            words = str(error) if isinstance(error, LaneError) else traceback.format_exc()
            self._log(f"{name}: {words}")
            since = failing.setdefault(name, now)
            if now - since >= FAILING_SECONDS:
                text = f"The conductor has not managed its {name} step for {span(now - since)}: {words.strip().splitlines()[-1]}"
                inbox.raise_event(self.store, f"conductor-{name}", text, urgent=True, every=inbox.HOUR)
        else:
            failing.pop(name, None)
        self.store.set("conductor_failing", failing or None)
        self._beat()

    # ---- the parts

    def settings(self) -> None:
        """Pick up changes to lanecrew.toml. A file with errors is reported, and the last good settings stay."""
        fresh = App(self.root, session="")
        self.app.store.close()
        self.app = fresh

    def health(self) -> None:
        """Take back offers that nobody took, and report sessions that fell silent."""
        store, settings = self.store, self.app.cfg.conductor
        if not scheduler.started(store):
            return
        for row in store.all("SELECT * FROM lanes WHERE state = ?", lanes.RELEASED):
            run = store.one("SELECT * FROM runs WHERE id = ?", row["run"])
            if store.now() - max(run["released"], self.awake_since) > settings.unclaimed_minutes * 60:
                with store.tx():
                    now = lanes.get(store, row["id"])
                    if (now["state"], now["run"]) != (row["state"], row["run"]):
                        continue  # it was taken in this very moment
                    lanes.withdraw(store, row["id"], f"not taken within {settings.unclaimed_minutes} minutes")
                    text = f"{row['id']} was offered to session {run['session']}, which did not take it. That session is probably gone."
                    inbox.raise_event(store, f"unclaimed-{run['id']}", text)
        for row in store.all("SELECT * FROM lanes WHERE state = ?", lanes.WORKING):
            run = store.one("SELECT * FROM runs WHERE id = ?", row["run"])
            if jobs.running(store, run["session"]):
                continue
            silent = min(worker.silence(self.app, run["session"]), store.now() - self.awake_since)
            if silent > settings.stale_minutes * 60:
                text = (
                    f"{row['id']}: its session {run['session']} has shown no sign of life for {span(silent)}. It may wait for a "
                    f'permission or a usage limit. If it is gone: lane abandon {row["id"]} "<why>" gives the lane to another one.'
                )
                inbox.raise_event(store, f"silent-{run['id']}", text, urgent=True, every=inbox.HOUR)

    def queue(self) -> None:
        for _ in range(10):  # a landing makes room for the next batch at once; the limit is only a safety net
            if not MergeQueue(self.app.cfg, self.store, self.app.repo, self.app.forge).step():
                break
            self._beat()  # a step can take minutes, and nobody else may land anything meanwhile

    def lanes(self) -> None:
        """Release what can start, and find sessions for lanes that lack one."""
        wanting = self.app.advance().wanting
        now, before = self.store.now(), self.store.get("wanting", {})
        known = {lane: before.get(lane, {"since": now, "launched": 0, "tries": 0}) for lane in wanting}
        self.store.set("wanting", known or None)
        if not wanting:
            return
        plan, launches = self.app.plan(), bool(self.app.cfg.launch.command)
        for lane in wanting if launches else ():
            entry = known[lane]
            if entry["tries"] < LAUNCHES and now - entry["launched"] >= RELAUNCH_SECONDS:
                entry.update(launched=now, tries=entry["tries"] + 1)
                self.store.set("wanting", known)
                self.launch(plan.lane(lane))
        patience = PATIENCE_SECONDS + (LAUNCHES * RELAUNCH_SECONDS if launches else 0)
        late = [lane for lane in wanting if now - known[lane]["since"] >= patience]
        if late:
            text = orchestrator.sessions_wanted(self.app, plan, late)
            inbox.raise_event(self.store, f"no-session-{'-'.join(sorted(late))}", text, urgent=True, every=2 * inbox.HOUR)

    def launch(self, lane: Lane) -> None:
        """Start a session for a lane with your own command, and leave it alone."""
        words = fill(
            self.app.cfg.launch.command,
            prompt=orchestrator.worker_prompt(lane.id),
            lane=lane.id,
            model=lane.model,
            effort=lane.effort,
        )
        log = self.app.cfg.path("logs", "launch.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        group = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        with open(log, "ab") as out:
            subprocess.Popen(
                words,
                cwd=self.app.cfg.root,
                env={key: value for key, value in os.environ.items() if key not in SESSION_VARIABLES},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                **group,
            )
        self.store.note("started a session for it", lane.id)

    def notify(self) -> None:
        """Pass urgent events on to a person, once each."""
        if not self.app.cfg.notify.command:
            return
        for event in inbox.pending(self.store):
            if event["urgent"] and not event["notified"]:
                words = fill(self.app.cfg.notify.command, text=event["text"])
                subprocess.run(words, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True, creationflags=NO_WINDOW)
                self.store.run("UPDATE events SET notified = 1 WHERE id = ?", event["id"])

    # ---- what a person sees

    def _show_history(self) -> None:
        for row in self.store.all("SELECT * FROM history WHERE id > ? ORDER BY id", self.shown):
            self.say(history_line(row))
            self.shown = row["id"]

    def _log(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text.rstrip()}"
        self.say(line)
        path = self.app.cfg.path("logs", "conductor.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as file:
            file.write(line + "\n")


def fill(command: list[str], **values: str) -> list[str]:
    """Put values in the {placeholders} of a command. An option whose value is empty is left out, name and all."""
    words: list[str] = []
    for word in command:
        name = word[1:-1] if word.startswith("{") and word.endswith("}") else ""
        if name in values and not values[name]:
            if words and words[-1].startswith("-"):
                words.pop()
            continue
        for key, value in values.items():
            word = word.replace("{" + key + "}", value)
        words.append(word)
    return [shutil.which(words[0]) or words[0], *words[1:]]
