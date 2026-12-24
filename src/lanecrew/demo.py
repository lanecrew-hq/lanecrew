"""`lane demo`: a whole batch in a throwaway repository, with small scripts in the place of Claude.

Only the workers are played. The plan, the releases, the worktrees, the gate and the merge queue are the real ones. Two of
the lanes are green on their own and break each other: one renames a function, the other calls it by its old name. Git
sees no conflict in that. The queue finds it, sends one of them back, and the main branch stays green all the time.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from . import jobs, lanes, orchestrator, pulls, scheduler, worker
from .app import App
from .conductor import Conductor
from .config import Config, merge
from .errors import FAILED, LaneError
from .repo import Repo

GIVE_UP_SECONDS = 300

BASE = {
    ".gitignore": "__pycache__/\n",
    "greet.py": 'def greet(name):\n    return f"Hello, {name}!"\n',
    "app.py": 'from greet import greet\n\n\ndef page():\n    return greet("world")\n',
    "test_app.py": (
        "import unittest\n\nfrom app import page\n\n\nclass Page(unittest.TestCase):\n"
        '    def test_page(self):\n        self.assertEqual(page(), "Hello, world!")\n'
    ),
}

PLAN = """\
name = "demo"
goal = "Show a batch from start to end"
measure = "every lane lands, and the tests pass on main"
cap = 3

[[lane]]
id = "RENAME"
title = "Rename greet() to welcome()"
owns = ["greet.py", "app.py"]

[[lane]]
id = "BYE"
title = "Add a goodbye page that greets first"
owns = ["bye.py", "test_bye.py"]

[[lane]]
id = "README"
title = "Write a README"
owns = ["README.md"]

[[lane]]
id = "VERSION"
title = "Give the finished program a version"
deps = ["RENAME", "BYE"]
owns = ["version.py"]
"""

BYE = 'from greet import {name}\n\n\ndef bye():\n    return {name}("you") + " And goodbye."\n'
BYE_TEST = (
    "import unittest\n\nfrom bye import bye\n\n\nclass Bye(unittest.TestCase):\n"
    '    def test_bye(self):\n        self.assertEqual(bye(), "Hello, you! And goodbye.")\n'
)

# What the played workers write: lane -> files.
WORK = {
    "RENAME": {
        "greet.py": BASE["greet.py"].replace("greet(", "welcome("),
        "app.py": BASE["app.py"].replace("import greet", "import welcome").replace("greet(", "welcome("),
    },
    "BYE": {"bye.py": BYE.format(name="greet"), "test_bye.py": BYE_TEST},
    "README": {"README.md": "# Greetings\n\nSays hello, and goodbye.\n"},
    "VERSION": {"version.py": 'VERSION = "1.0"\n'},
}
# The repair, by whichever of the two the queue sends back: the goodbye page calls the function by its new name.
AGAIN = {"bye.py": BYE.format(name="welcome")}


class PatientConductor(Conductor):
    """Opens the queue when the first three lanes are in it. So they are tested together every time, however fast the computer is."""

    together = False

    def queue(self) -> None:
        self.together = self.together or self.store.one("SELECT count(*) AS n FROM queued")["n"] == 3
        if self.together:
            super().queue()


def run(keep: bool = False, say=print) -> int:
    """Play the batch. Returns the exit code."""
    folder = Path(tempfile.mkdtemp(prefix="lanecrew-demo-")).resolve()
    say(f"A small project in {folder.as_posix()}, four lanes, three played workers.\n")
    try:
        done = _play(folder / "project", say)
    finally:
        if not keep:
            remove_folder(folder)
    return 0 if done else FAILED


def make_project(root: Path) -> Repo:
    """A Git repository with a few files, a test, and lanecrew set up without GitHub."""
    root.mkdir(parents=True)
    _write(root, BASE)
    gate = json.dumps([sys.executable, "-m", "unittest", "-q"])
    (root / "lanecrew.toml").write_text(f'[gate]\ncommand = {gate}\n\n[queue]\nmode = "local"\n', encoding="utf-8")
    repo = Repo(Config(root, merge({})))
    repo.git("init", "--quiet", "--initial-branch", "main")
    settings = {"user.name": "Demo", "user.email": "demo@example.invalid", "commit.gpgsign": "false", "core.autocrlf": "false"}
    for name, value in settings.items():
        repo.git("config", name, value)
    repo.git("add", ".")
    repo.git("commit", "--quiet", "-m", "A program that says hello")
    return repo


def _play(root: Path, say) -> bool:
    repo = make_project(root)
    app = App(root, session="demo-orchestrator")
    app.cfg.path("plan.toml").write_text(PLAN, encoding="utf-8")
    app.cfg.path("briefs").mkdir()
    for lane in app.plan().lanes:
        brief = f"# {lane.title}\n\n## Acceptance criteria\n\n- The tests pass.\n"
        app.cfg.path("briefs", f"{lane.id}.md").write_text(brief, encoding="utf-8")

    stop = threading.Event()
    failures: list[str] = []
    speed = worker.POLL_SECONDS, jobs.POLL_SECONDS
    worker.POLL_SECONDS = jobs.POLL_SECONDS = 0.2
    crew = [threading.Thread(target=_worker, args=(root, f"demo-{n}", stop, failures), daemon=True) for n in (1, 2, 3)]
    try:
        for thread in crew:
            thread.start()
        conductor = PatientConductor(root, say=lambda line: say(f"  {line}"))
        orchestrator.start(app)
        finished = _wait_until_landed(app, conductor, failures)
        if finished:
            say("\n" + orchestrator.status_text(app))
            say("\nWhat landed on main, newest first. It was green at every step:")
            say(repo.git("log", "--first-parent", "--format=  %h %s", "main").rstrip())
            orchestrator.close(app, measured="4 of 4 landed, tests pass")
        conductor.store.close()
    finally:
        stop.set()
        for thread in crew:
            thread.join(10)
        worker.POLL_SECONDS, jobs.POLL_SECONDS = speed
        app.store.close()
    for failure in failures:
        say(failure)
    if finished:
        say("\nIn a real batch, Claude Code sessions do the work of these scripts. Next: `lane init` in your repository.")
    else:
        say("\nThe demo did not finish. Please report this, with the lines above.")
    return finished


def _wait_until_landed(app: App, conductor: Conductor, failures: list[str]) -> bool:
    deadline = time.monotonic() + GIVE_UP_SECONDS
    while time.monotonic() < deadline and not failures:
        conductor.one_pass()
        states = [row["state"] for row in app.store.all("SELECT state FROM lanes")]
        if states and all(state == lanes.DONE for state in states):
            return True
        if why := app.store.get("queue_paused"):  # nobody is here to look into it
            failures.append(f"The queue paused: {why}")
        time.sleep(0.5)
    return False


def _worker(root: Path, session: str, stop: threading.Event, failures: list[str]) -> None:
    """One played session: wait, claim, change files, commit, test, open a pull request, queue it, and wait again."""
    app = App(root, session=session)
    try:
        while not stop.is_set():
            worker.wait(app, minutes=0.05)
            try:
                mine = lanes.claim(app.store, session)
            except LaneError:
                if not scheduler.started(app.store) and stop.is_set():
                    return
                continue
            app.repo.add_worktree(mine.lane)
            again = mine.kind == "resume"
            folder = app.repo.worktree(mine.lane)
            if again:
                app.repo.git("merge", "--quiet", "--no-edit", "main", cwd=folder)
            _write(folder, AGAIN if again else WORK[mine.lane])
            app.repo.git("add", ".", cwd=folder)
            app.repo.git("commit", "--quiet", "-m", "Call it by its new name" if again else f"{mine.lane}: the work", cwd=folder)
            result = jobs.gate(app.cfg, app.store, app.repo, mine, session, say=lambda text: None)
            if result.code:
                raise LaneError(jobs.report(result, f"The gate of {mine.lane}"))
            title = app.plan().lane(mine.lane).title
            text = None if again else "Evidence: the tests pass.\nNoticed: nothing."
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, mine, title, text)
            pulls.queue(app.cfg, app.store, app.repo, app.forge, mine)
            app.advance()
    except Exception:
        failures.append(traceback.format_exc())
    finally:
        app.store.close()


def _write(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8", newline="\n")


def remove_folder(folder: Path) -> None:
    """Delete the demo's own folder. Git marks its objects read-only, which Windows does not delete without a word."""
    import shutil
    import stat

    def unlock(remove, path, _):
        try:
            Path(path).chmod(stat.S_IWRITE)
            remove(path)
        except OSError:
            pass  # a leftover in the temporary folder is no harm

    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=unlock)
    else:
        shutil.rmtree(folder, onerror=unlock)
